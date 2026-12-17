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
    def __init__(self, objects=None, head=None, pages=None):
        self.objects = objects or []
        self.head = head or {}
        self.pages = pages
        self.calls: list = []

    def list_objects_v2(self, **kwargs):
        self.calls.append(kwargs)
        if self.pages is not None:
            token = kwargs.get("ContinuationToken")
            return self.pages.get(token, {"Contents": [], "IsTruncated": False})
        return {"Contents": self.objects, "IsTruncated": False}

    def head_object(self, **kwargs):
        self.calls.append(("head", kwargs.get("Key")))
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
            objects=[
                {
                    "Key": f"{ROOT}/Orbit Notes/feature.mov",
                    "Size": 100,
                    "ETag": '"m1"',
                    "LastModified": datetime(2026, 12, 16, tzinfo=timezone.utc),
                },
                {
                    "Key": f"{ROOT}/Orbit Notes/",
                    "Size": 0,
                    "ETag": '"dir"',
                },
                {
                    "Key": f"{ROOT}/loose.txt",
                    "Size": 4,
                    "ETag": '"l"',
                },
            ]
        )
        from app.services import ingestion_service

        original = ingestion_service.s3_client
        ingestion_service.s3_client = lambda: client
        try:
            first = scan_inbound(self.db)
            second = scan_inbound(self.db)
            versioned = register_arrival(
                self.db,
                Arrival(
                    BUCKET,
                    f"{ROOT}/Orbit Notes/feature.mov",
                    100,
                    None,
                    "ver-1",
                    "m1",
                    "seq-feature",
                    "notification",
                ),
            )
            self.db.commit()
        finally:
            ingestion_service.s3_client = original
        self.assertEqual(first.registered, 2)
        self.assertEqual(first.skipped, 1)
        self.assertFalse(first.truncated)
        self.assertEqual(second.registered, 0)
        self.assertEqual(second.already_recorded, 2)
        self.assertFalse(versioned.created)
        rows = self.db.query(IngestionEvent).all()
        self.assertEqual(len(rows), 2)
        feature = next(row for row in rows if row.filename == "feature.mov")
        self.assertEqual(feature.version_id, "ver-1")
        self.assertIsNotNone(feature.package_id)
        loose = next(row for row in rows if row.filename == "loose.txt")
        self.assertIsNone(loose.package_id)
        self.assertIsNone(loose.version_id)
        self.assertTrue(all(isinstance(call, dict) for call in client.calls))

    def test_scan_continues_from_the_previous_page(self):
        first_key = f"{ROOT}/Pkg/a.txt"
        second_key = f"{ROOT}/Pkg/b.txt"
        client = RecordingS3(
            pages={
                None: {
                    "Contents": [{"Key": first_key, "Size": 1, "ETag": '"a"'}],
                    "IsTruncated": True,
                    "NextContinuationToken": "page-2",
                },
                "page-2": {
                    "Contents": [{"Key": second_key, "Size": 2, "ETag": '"b"'}],
                    "IsTruncated": False,
                },
            }
        )
        from app.services import ingestion_service

        original = ingestion_service.s3_client
        ingestion_service.s3_client = lambda: client
        try:
            first = scan_inbound(self.db)
            second = scan_inbound(self.db, continuation_token=first.continuation_token)
        finally:
            ingestion_service.s3_client = original
        self.assertTrue(first.truncated)
        self.assertEqual(first.continuation_token, "page-2")
        self.assertEqual(first.registered, 1)
        self.assertEqual(second.registered, 1)
        self.assertFalse(second.truncated)
        names = {row.filename for row in self.db.query(IngestionEvent).all()}
        self.assertEqual(names, {"a.txt", "b.txt"})
        self.assertEqual(client.calls[1]["ContinuationToken"], "page-2")

    def test_same_sequencer_on_different_keys_registers_both(self):
        register_arrival(
            self.db,
            Arrival(BUCKET, f"{ROOT}/Pkg/a.txt", 1, None, None, "e1", "same-seq", "notification"),
        )
        second = register_arrival(
            self.db,
            Arrival(BUCKET, f"{ROOT}/Pkg/b.txt", 1, None, None, "e2", "same-seq", "notification"),
        )
        self.db.commit()
        self.assertTrue(second.created)
        self.assertEqual(self.db.query(IngestionEvent).count(), 2)

    def test_reprocess_keeps_a_registered_row_when_the_head_fails(self):
        registered = register_arrival(
            self.db,
            Arrival(BUCKET, f"{ROOT}/Pkg/a.txt", 1, None, "v1", "old", "seq", "notification"),
        )
        self.db.commit()
        client = RecordingS3(head={"error": "NotFound"})
        from app.services import ingestion_service

        original = ingestion_service.s3_client
        ingestion_service.s3_client = lambda: client
        try:
            with self.assertRaises(RuntimeError):
                reprocess_event(self.db, registered.row.id)
        finally:
            ingestion_service.s3_client = original
        self.db.expire_all()
        row = self.db.get(IngestionEvent, registered.row.id)
        self.assertEqual(row.status, ArrivalStatus.REGISTERED)
        self.assertEqual(row.etag, "old")

    def test_reprocess_refreshes_a_failed_row_without_removing_the_object(self):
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
        self.assertTrue(any(isinstance(call, tuple) and call[0] == "head" for call in client.calls))

    def test_scan_of_a_failed_arrival_keeps_its_version(self):
        registered = register_arrival(
            self.db,
            Arrival(BUCKET, f"{ROOT}/Pkg/a.txt", 1, None, "v1", "etag-1", "seq", "notification"),
        )
        registered.row.status = ArrivalStatus.FAILED
        self.db.commit()
        again = register_arrival(
            self.db,
            Arrival(BUCKET, f"{ROOT}/Pkg/a.txt", 1, None, None, "etag-1", None, "scan"),
        )
        self.db.commit()
        self.assertFalse(again.created)
        self.assertTrue(again.updated)
        self.assertEqual(again.row.version_id, "v1")
        self.assertEqual(again.row.status, ArrivalStatus.REGISTERED)
        self.assertEqual(self.db.query(IngestionEvent).count(), 1)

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
            self.assertEqual(row.package.folder_name, "Pkg")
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
