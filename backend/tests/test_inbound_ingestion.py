"""Inbound registration: folder association, idempotent events, scan, and queue drain."""

import json
import unittest
from datetime import datetime, timezone

from botocore.exceptions import ClientError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.database import Base
from app.models.inbound_ingestion import ArrivalStatus, InboundPackage, IngestionEvent
from app.services.ingestion_service import (
    Arrival,
    IngestionConfigError,
    placement_for_key,
    register_arrival,
    reprocess_event,
    scan_inbound,
)


BUCKET = "stream-catalog-ingest"
ROOT = "deliveries/inbound"


def _client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, "ListObjectVersions")


class RecordingS3:
    def __init__(self, versions=None, objects=None, head=None, deny_versions=False):
        self.versions = versions or []
        self.objects = objects or []
        self.head = head or {}
        self.deny_versions = deny_versions
        self.calls: list[str] = []

    def get_paginator(self, name):
        self.calls.append(name)
        owner = self

        class Paginator:
            def paginate(self, **_kwargs):
                if name == "list_object_versions":
                    if owner.deny_versions:
                        raise _client_error("AccessDenied")
                    yield {"Versions": owner.versions}
                    return
                yield {"Contents": owner.objects}

        return Paginator()

    def head_object(self, **kwargs):
        self.calls.append(f"head:{kwargs.get('Key')}")
        if self.head.get("error"):
            raise _client_error(self.head["error"])
        return dict(self.head)

    def delete_object(self, **_kwargs):
        raise AssertionError("inbound registration must not delete source objects")

    def copy_object(self, **_kwargs):
        raise AssertionError("inbound registration must not copy source objects")


class InboundIngestionTests(unittest.TestCase):
    def setUp(self):
        self._bucket = settings.ingest_s3_bucket
        self._prefix = settings.ingest_s3_prefix
        self._drop = settings.aspera_drop_prefix
        self._queue = settings.ingestion_sqs_queue_url
        settings.ingest_s3_bucket = BUCKET
        settings.ingest_s3_prefix = "deliveries"
        settings.aspera_drop_prefix = "inbound"
        engine = create_engine("sqlite://")
        Base.metadata.create_all(
            engine, tables=[InboundPackage.__table__, IngestionEvent.__table__]
        )
        self.Session = sessionmaker(bind=engine)
        self.db = self.Session()

    def tearDown(self):
        self.db.close()
        settings.ingest_s3_bucket = self._bucket
        settings.ingest_s3_prefix = self._prefix
        settings.aspera_drop_prefix = self._drop
        settings.ingestion_sqs_queue_url = self._queue

    def test_package_is_the_inbound_folder_and_loose_files_are_unresolved(self):
        self.assertEqual(
            placement_for_key(f"{ROOT}/Orbit Notes/feature.mov", ROOT),
            placement_for_key(f"{ROOT}/Orbit Notes/feature.mov", ROOT),
        )
        placed = placement_for_key(f"{ROOT}/Orbit Notes/subs/en.srt", ROOT)
        self.assertTrue(placed.inside)
        self.assertEqual(placed.folder, "Orbit Notes")
        loose = placement_for_key(f"{ROOT}/notes.txt", ROOT)
        self.assertTrue(loose.inside)
        self.assertIsNone(loose.folder)
        self.assertFalse(placement_for_key("other/file.txt", ROOT).inside)
        self.assertFalse(placement_for_key(f"{ROOT}/../secret.txt", ROOT).inside)
        self.assertFalse(placement_for_key(f"{ROOT}/Orbit Notes/", ROOT).inside)

    def test_register_links_folder_and_leaves_loose_files_unresolved(self):
        when = datetime(2026, 12, 16, 18, 0, tzinfo=timezone.utc)
        folder = register_arrival(
            self.db,
            Arrival(
                bucket=BUCKET,
                object_key=f"{ROOT}/Orbit Notes/feature.mov",
                size_bytes=42,
                event_time=when,
                version_id="v1",
                etag="etag-1",
                sequencer="seq-1",
                source="notification",
            ),
        )
        loose = register_arrival(
            self.db,
            Arrival(
                bucket=BUCKET,
                object_key=f"{ROOT}/notes.txt",
                size_bytes=3,
                event_time=when,
                version_id=None,
                etag="etag-2",
                sequencer="seq-2",
                source="notification",
            ),
        )
        self.db.commit()
        self.assertTrue(folder.created)
        self.assertEqual(folder.row.package.folder_name, "Orbit Notes")
        self.assertEqual(folder.row.storage_uri, f"s3://{BUCKET}/{ROOT}/Orbit Notes/feature.mov")
        self.assertEqual(folder.row.version_id, "v1")
        self.assertEqual(folder.row.status, ArrivalStatus.REGISTERED)
        self.assertIsNone(loose.row.package_id)
        self.assertEqual(self.db.query(IngestionEvent).count(), 2)
        self.assertEqual(self.db.query(InboundPackage).count(), 1)

    def test_same_event_and_scan_do_not_create_a_second_row(self):
        item = Arrival(
            bucket=BUCKET,
            object_key=f"{ROOT}/Orbit Notes/a b.txt",
            size_bytes=8,
            event_time=datetime(2026, 12, 16, tzinfo=timezone.utc),
            version_id=None,
            etag='"abc"',
            sequencer="seq-same",
            source="notification",
        )
        first = register_arrival(self.db, item)
        retry = register_arrival(
            self.db,
            Arrival(
                bucket=BUCKET,
                object_key=item.object_key,
                size_bytes=8,
                event_time=item.event_time,
                version_id=None,
                etag="abc",
                sequencer="seq-same",
                source="notification",
            ),
        )
        scanned = register_arrival(
            self.db,
            Arrival(
                bucket=BUCKET,
                object_key=item.object_key,
                size_bytes=8,
                event_time=item.event_time,
                version_id=None,
                etag="abc",
                sequencer=None,
                source="scan",
            ),
        )
        self.db.commit()
        self.assertTrue(first.created)
        self.assertFalse(retry.created)
        self.assertFalse(scanned.created)
        self.assertEqual(self.db.query(IngestionEvent).count(), 1)
        self.assertEqual(retry.row.etag, "abc")

    def test_a_new_etag_is_a_new_arrival(self):
        key = f"{ROOT}/Orbit Notes/feature.mov"
        register_arrival(
            self.db,
            Arrival(BUCKET, key, 1, None, None, "one", "s1", "notification"),
        )
        register_arrival(
            self.db,
            Arrival(BUCKET, key, 2, None, None, "two", "s2", "notification"),
        )
        self.db.commit()
        self.assertEqual(self.db.query(IngestionEvent).count(), 2)

    def test_scan_registers_current_objects_and_is_safe_to_repeat(self):
        client = RecordingS3(
            versions=[
                {
                    "Key": f"{ROOT}/Orbit Notes/feature.mov",
                    "Size": 100,
                    "ETag": '"m1"',
                    "VersionId": "ver-1",
                    "IsLatest": True,
                    "LastModified": datetime(2026, 12, 16, tzinfo=timezone.utc),
                },
                {
                    "Key": f"{ROOT}/Orbit Notes/",
                    "Size": 0,
                    "ETag": '"dir"',
                    "IsLatest": True,
                },
                {
                    "Key": f"{ROOT}/Orbit Notes/old.mov",
                    "Size": 5,
                    "ETag": '"old"',
                    "VersionId": "ver-old",
                    "IsLatest": False,
                },
                {
                    "Key": f"{ROOT}/loose.txt",
                    "Size": 4,
                    "ETag": '"l"',
                    "VersionId": "null",
                    "IsLatest": True,
                },
            ]
        )
        from app.services import ingestion_service

        original = ingestion_service.s3_client
        ingestion_service.s3_client = lambda: client
        try:
            first = scan_inbound(self.db)
            second = scan_inbound(self.db)
        finally:
            ingestion_service.s3_client = original
        self.assertEqual(first.registered, 2)
        self.assertEqual(first.skipped, 1)
        self.assertEqual(second.registered, 0)
        self.assertEqual(second.already_recorded, 2)
        rows = self.db.query(IngestionEvent).all()
        self.assertEqual(len(rows), 2)
        feature = next(row for row in rows if row.filename == "feature.mov")
        self.assertEqual(feature.version_id, "ver-1")
        self.assertIsNotNone(feature.package_id)
        loose = next(row for row in rows if row.filename == "loose.txt")
        self.assertIsNone(loose.package_id)
        self.assertIsNone(loose.version_id)
        self.assertNotIn("delete_object", client.calls)

    def test_scan_falls_back_when_version_listing_is_denied(self):
        client = RecordingS3(
            deny_versions=True,
            objects=[
                {
                    "Key": f"{ROOT}/Pkg/a.txt",
                    "Size": 1,
                    "ETag": '"z"',
                    "LastModified": datetime(2026, 12, 16, tzinfo=timezone.utc),
                }
            ],
        )
        from app.services import ingestion_service

        original = ingestion_service.s3_client
        ingestion_service.s3_client = lambda: client
        try:
            result = scan_inbound(self.db)
        finally:
            ingestion_service.s3_client = original
        self.assertEqual(result.registered, 1)
        self.assertIn("list_object_versions", client.calls)
        self.assertIn("list_objects_v2", client.calls)

    def test_reprocess_refreshes_metadata_without_removing_the_object(self):
        registered = register_arrival(
            self.db,
            Arrival(BUCKET, f"{ROOT}/Pkg/a.txt", 1, None, "v1", "old", "seq", "notification"),
        )
        registered.row.status = ArrivalStatus.FAILED
        registered.row.error_message = "boom"
        self.db.commit()
        client = RecordingS3(
            head={
                "ContentLength": 50,
                "ETag": '"new"',
                "VersionId": "v1",
                "LastModified": datetime(2026, 12, 16, 2, tzinfo=timezone.utc),
            }
        )
        from app.services import ingestion_service

        original = ingestion_service.s3_client
        ingestion_service.s3_client = lambda: client
        try:
            row = reprocess_event(self.db, registered.row.id)
        finally:
            ingestion_service.s3_client = original
        self.assertEqual(row.status, ArrivalStatus.REGISTERED)
        self.assertEqual(row.size_bytes, 50)
        self.assertEqual(row.etag, "new")
        self.assertIsNone(row.error_message)
        self.assertEqual(self.db.query(IngestionEvent).count(), 1)
        self.assertTrue(any(call.startswith("head:") for call in client.calls))

    def test_missing_prefix_refuses_to_register(self):
        settings.ingest_s3_prefix = ""
        settings.aspera_drop_prefix = ""
        with self.assertRaises(IngestionConfigError):
            register_arrival(
                self.db,
                Arrival(BUCKET, "file.txt", 1, None, None, "e", "s", "notification"),
            )


class IngestionQueueTests(unittest.TestCase):
    def setUp(self):
        self._bucket = settings.ingest_s3_bucket
        self._prefix = settings.ingest_s3_prefix
        self._drop = settings.aspera_drop_prefix
        self._queue = settings.ingestion_sqs_queue_url
        settings.ingest_s3_bucket = BUCKET
        settings.ingest_s3_prefix = "deliveries"
        settings.aspera_drop_prefix = "inbound"
        settings.ingestion_sqs_queue_url = "https://sqs.us-east-1.amazonaws.com/1/inbound"
        engine = create_engine("sqlite://")
        Base.metadata.create_all(
            engine, tables=[InboundPackage.__table__, IngestionEvent.__table__]
        )
        self.Session = sessionmaker(bind=engine)

    def tearDown(self):
        settings.ingest_s3_bucket = self._bucket
        settings.ingest_s3_prefix = self._prefix
        settings.aspera_drop_prefix = self._drop
        settings.ingestion_sqs_queue_url = self._queue

    def _body(self, key: str, *, etag: str = "abc", sequencer: str = "seq-1", event: str = "ObjectCreated:Put") -> str:
        return json.dumps(
            {
                "Records": [
                    {
                        "eventName": event,
                        "eventTime": "2026-12-16T18:04:00.000Z",
                        "s3": {
                            "bucket": {"name": BUCKET},
                            "object": {
                                "key": key,
                                "size": 11,
                                "eTag": etag,
                                "sequencer": sequencer,
                            },
                        },
                    }
                ]
            }
        )

    def test_drain_is_idempotent_and_decodes_keys(self):
        from app.services import ingestion_consumer

        key = "deliveries/inbound/Orbit%20Notes/a%20b.txt"
        messages = [{"Body": self._body(key), "ReceiptHandle": "r1"}]
        sqs = _FakeSqs(messages)
        original_sqs = ingestion_consumer.sqs_client
        original_session = ingestion_consumer.SessionLocal
        ingestion_consumer.sqs_client = lambda: sqs
        ingestion_consumer.SessionLocal = self.Session
        try:
            first = ingestion_consumer.drain_ingestion_queue()
            sqs.messages = [{"Body": self._body(key, sequencer="seq-1"), "ReceiptHandle": "r2"}]
            second = ingestion_consumer.drain_ingestion_queue()
        finally:
            ingestion_consumer.sqs_client = original_sqs
            ingestion_consumer.SessionLocal = original_session
        db = self.Session()
        try:
            rows = db.query(IngestionEvent).all()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].filename, "a b.txt")
            self.assertEqual(rows[0].object_key, f"{ROOT}/Orbit Notes/a b.txt")
            self.assertEqual(rows[0].package.folder_name, "Orbit Notes")
        finally:
            db.close()
        self.assertEqual(first.deleted, 1)
        self.assertEqual(second.deleted, 1)
        self.assertEqual(len(sqs.deleted), 2)

    def test_failed_registration_stays_on_the_queue(self):
        from app.services import ingestion_consumer

        sqs = _FakeSqs(
            [
                {
                    "Body": self._body(f"{ROOT}/Pkg/a.txt"),
                    "ReceiptHandle": "keep",
                }
            ]
        )
        original_sqs = ingestion_consumer.sqs_client
        original_session = ingestion_consumer.SessionLocal
        original_register = ingestion_consumer.register_arrival

        def boom(*_args, **_kwargs):
            raise RuntimeError("database unavailable")

        ingestion_consumer.sqs_client = lambda: sqs
        ingestion_consumer.SessionLocal = self.Session
        ingestion_consumer.register_arrival = boom
        try:
            stats = ingestion_consumer.drain_ingestion_queue()
        finally:
            ingestion_consumer.sqs_client = original_sqs
            ingestion_consumer.SessionLocal = original_session
            ingestion_consumer.register_arrival = original_register
        self.assertEqual(stats.deleted, 0)
        self.assertEqual(sqs.deleted, [])
        db = self.Session()
        try:
            row = db.query(IngestionEvent).one()
            self.assertEqual(row.status, ArrivalStatus.FAILED)
            self.assertEqual(row.error_message, "Registration failed.")
        finally:
            db.close()

    def test_delete_events_and_outside_keys_do_not_create_rows(self):
        from app.services import ingestion_consumer

        body = json.dumps(
            {
                "Type": "Notification",
                "Message": json.dumps(
                    {
                        "Records": [
                            {
                                "eventName": "ObjectRemoved:Delete",
                                "s3": {
                                    "bucket": {"name": BUCKET},
                                    "object": {"key": f"{ROOT}/Pkg/a.txt", "sequencer": "del"},
                                },
                            },
                            {
                                "eventName": "ObjectCreated:Put",
                                "eventTime": "2026-12-16T18:04:00.000Z",
                                "s3": {
                                    "bucket": {"name": BUCKET},
                                    "object": {
                                        "key": "other-prefix/file.txt",
                                        "size": 1,
                                        "eTag": "e",
                                        "sequencer": "out",
                                    },
                                },
                            },
                        ]
                    }
                ),
            }
        )
        sqs = _FakeSqs([{"Body": body, "ReceiptHandle": "ack"}])
        original_sqs = ingestion_consumer.sqs_client
        original_session = ingestion_consumer.SessionLocal
        ingestion_consumer.sqs_client = lambda: sqs
        ingestion_consumer.SessionLocal = self.Session
        try:
            stats = ingestion_consumer.drain_ingestion_queue()
        finally:
            ingestion_consumer.sqs_client = original_sqs
            ingestion_consumer.SessionLocal = original_session
        self.assertEqual(stats.deleted, 1)
        db = self.Session()
        try:
            self.assertEqual(db.query(IngestionEvent).count(), 0)
        finally:
            db.close()

    def test_unreadable_message_is_left_on_the_queue(self):
        from app.services import ingestion_consumer

        sqs = _FakeSqs([{"Body": "not-json", "ReceiptHandle": "bad"}])
        original_sqs = ingestion_consumer.sqs_client
        original_session = ingestion_consumer.SessionLocal
        ingestion_consumer.sqs_client = lambda: sqs
        ingestion_consumer.SessionLocal = self.Session
        try:
            stats = ingestion_consumer.drain_ingestion_queue()
        finally:
            ingestion_consumer.sqs_client = original_sqs
            ingestion_consumer.SessionLocal = original_session
        self.assertEqual(stats.deleted, 0)
        self.assertEqual(stats.failed, 1)


class _FakeSqs:
    def __init__(self, messages):
        self.messages = messages
        self.deleted = []

    def receive_message(self, **_kwargs):
        return {"Messages": list(self.messages)}

    def delete_message(self, **kwargs):
        self.deleted.append(kwargs["ReceiptHandle"])
