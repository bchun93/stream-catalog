"""S3 event notifications arrive on a dedicated queue. The source object is left in place."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import unquote_plus

from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal
from app.services.aws_clients import sqs_client
from app.services.ingestion_service import (
    Arrival,
    IngestionConfigError,
    mark_failed,
    placement_for_key,
    register_arrival,
    require_inbound_root,
)
from app.services.s3_service import required_bucket

logger = logging.getLogger(__name__)


class IngestionQueueError(RuntimeError):
    """The inbound queue is not configured."""


@dataclass
class DrainStats:
    received: int = 0
    deleted: int = 0
    registered: int = 0
    failed: int = 0


def parse_event_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def parse_s3_records(body: str) -> list[dict]:
    """Return S3 records from a raw SQS body or an SNS envelope. Empty means nothing to register."""
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise ValueError("Ingestion message is not JSON.") from exc
    if isinstance(payload, dict) and isinstance(payload.get("Message"), str):
        try:
            payload = json.loads(payload["Message"])
        except json.JSONDecodeError as exc:
            raise ValueError("Ingestion message envelope is not JSON.") from exc
    if not isinstance(payload, dict):
        return []
    records = payload.get("Records")
    if records is None:
        return []
    if not isinstance(records, list):
        raise ValueError("Ingestion message Records field is not a list.")
    return [record for record in records if isinstance(record, dict)]


def arrival_from_record(record: dict) -> Arrival | None:
    """Build an arrival for ObjectCreated. Other events, including deletes, are ignored."""
    event_name = str(record.get("eventName") or "")
    if not event_name.startswith("ObjectCreated"):
        return None
    s3 = record.get("s3")
    if not isinstance(s3, dict):
        return None
    bucket_info = s3.get("bucket")
    obj = s3.get("object")
    if not isinstance(bucket_info, dict) or not isinstance(obj, dict):
        return None
    bucket = bucket_info.get("name")
    raw_key = obj.get("key")
    if not isinstance(bucket, str) or not isinstance(raw_key, str):
        return None
    size = obj.get("size")
    version = obj.get("versionId")
    etag = obj.get("eTag")
    sequencer = obj.get("sequencer")
    return Arrival(
        bucket=bucket,
        object_key=unquote_plus(raw_key),
        size_bytes=size if isinstance(size, int) else None,
        event_time=parse_event_time(record.get("eventTime")),
        version_id=version if isinstance(version, str) else None,
        etag=etag if isinstance(etag, str) else None,
        sequencer=sequencer if isinstance(sequencer, str) and sequencer else None,
        source="notification",
    )


def apply_record(db: Session, record: dict) -> str:
    """Return 'ack' when the message can be deleted, or 'retry' when it should stay on the queue."""
    arrival = arrival_from_record(record)
    if arrival is None:
        return "ack"
    try:
        root = require_inbound_root()
        bucket = required_bucket()
    except (IngestionConfigError, ValueError):
        logger.warning(
            "Inbound registration is not configured. The message stays on the queue."
        )
        return "retry"
    if arrival.bucket != bucket or not placement_for_key(arrival.object_key, root).inside:
        logger.info("Skipping ingestion event outside the inbound prefix: %s", arrival.object_key)
        return "ack"
    try:
        result = register_arrival(db, arrival)
        db.commit()
        return "registered" if result.created or result.updated else "ack"
    except Exception:
        db.rollback()
        logger.exception("Failed to register %s", arrival.object_key)
        try:
            mark_failed(db, arrival, "Registration failed.")
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("Failed to record an ingestion failure for %s", arrival.object_key)
        return "retry"


def consume_body(db: Session, body: str) -> str:
    """Return 'ack' or 'retry'. 'registered' is treated as ack by the drain loop."""
    records = parse_s3_records(body)
    if not records:
        return "ack"
    outcome = "ack"
    for record in records:
        result = apply_record(db, record)
        if result == "retry":
            outcome = "retry"
        elif result == "registered" and outcome != "retry":
            outcome = "registered"
    return outcome


def drain_ingestion_queue(*, max_messages: int = 10, wait_time_seconds: int = 0) -> DrainStats:
    queue_url = (settings.ingestion_sqs_queue_url or "").strip()
    if not queue_url:
        raise IngestionQueueError(
            "INGESTION_SQS_QUEUE_URL is not configured. "
            "Point an S3 ObjectCreated notification for the inbound prefix at that queue."
        )
    sqs = sqs_client()
    resp = sqs.receive_message(
        QueueUrl=queue_url,
        MaxNumberOfMessages=min(10, max(1, max_messages)),
        WaitTimeSeconds=max(0, min(wait_time_seconds, 20)),
        VisibilityTimeout=120,
    )
    stats = DrainStats()
    for message in resp.get("Messages") or []:
        stats.received += 1
        body = message.get("Body")
        receipt = message.get("ReceiptHandle")
        if not isinstance(body, str) or not isinstance(receipt, str):
            stats.failed += 1
            continue
        db = SessionLocal()
        try:
            outcome = consume_body(db, body)
        except ValueError:
            db.rollback()
            logger.exception("Unreadable ingestion message left on the queue")
            stats.failed += 1
            continue
        except Exception:
            db.rollback()
            logger.exception("Ingestion drain failed for one message")
            stats.failed += 1
            continue
        finally:
            db.close()
        if outcome == "retry":
            stats.failed += 1
            continue
        sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=receipt)
        stats.deleted += 1
        if outcome == "registered":
            stats.registered += 1
    return stats
