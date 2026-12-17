"""Register objects that land under the inbound prefix.

Source objects stay where they are. This module lists and heads them, and never
copies, moves, or deletes them.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterator

from botocore.exceptions import ClientError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.config import settings
from app.models.inbound_ingestion import ArrivalStatus, InboundPackage, IngestionEvent
from app.services.s3_service import required_bucket, s3_client, settings_root_prefix, storage_uri

SCAN_MAX_OBJECTS = 10_000


class IngestionConfigError(RuntimeError):
    """Bucket or inbound prefix is not configured."""


@dataclass(frozen=True)
class Placement:
    inside: bool
    folder: str | None


@dataclass(frozen=True)
class Arrival:
    bucket: str
    object_key: str
    size_bytes: int | None
    event_time: datetime | None
    version_id: str | None
    etag: str | None
    sequencer: str | None
    source: str


@dataclass(frozen=True)
class RegisterResult:
    row: IngestionEvent
    created: bool
    updated: bool


@dataclass(frozen=True)
class ListedObject:
    key: str
    size_bytes: int | None
    etag: str | None
    version_id: str | None
    last_modified: datetime | None


@dataclass
class ScanResult:
    registered: int = 0
    already_recorded: int = 0
    skipped: int = 0
    truncated: bool = False


def require_inbound_root() -> str:
    root = settings_root_prefix()
    if not root:
        raise IngestionConfigError(
            "Inbound registration requires INGEST_S3_PREFIX and ASPERA_DROP_PREFIX."
        )
    return root


def normalize_etag(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip().strip('"')
    return text or None


def normalize_version_id(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text == "null":
        return None
    return text


def placement_for_key(object_key: str, root: str) -> Placement:
    """The package is the first folder under the inbound root. A file at the root is unresolved."""
    key = object_key.strip().lstrip("/")
    root = root.strip().strip("/")
    if not key or key.endswith("/"):
        return Placement(False, None)
    if root:
        if key == root:
            return Placement(False, None)
        prefix = f"{root}/"
        if not key.startswith(prefix):
            return Placement(False, None)
        relative = key[len(prefix) :]
    else:
        relative = key
    parts = [part for part in relative.split("/") if part != ""]
    if any(part in {".", ".."} for part in parts):
        return Placement(False, None)
    if len(parts) >= 2:
        return Placement(True, parts[0])
    if len(parts) == 1:
        return Placement(True, None)
    return Placement(False, None)


def identity_key(
    *,
    bucket: str,
    object_key: str,
    version_id: str | None,
    etag: str | None,
    sequencer: str | None,
) -> str:
    version = normalize_version_id(version_id) or ""
    tag = normalize_etag(etag) or ""
    if version or tag:
        raw = f"obj\n{bucket}\n{object_key}\n{version}\n{tag}"
    elif sequencer:
        raw = f"seq\n{bucket}\n{object_key}\n{sequencer}"
    else:
        raw = f"obj\n{bucket}\n{object_key}"
    return hashlib.sha256(raw.encode()).hexdigest()


def _filename(object_key: str) -> str:
    name = os.path.basename(object_key.rstrip("/"))
    return name or object_key


def _find_existing(db: Session, item: Arrival, idempotency: str) -> IngestionEvent | None:
    if item.sequencer:
        row = (
            db.query(IngestionEvent)
            .filter(
                IngestionEvent.bucket == item.bucket,
                IngestionEvent.sequencer == item.sequencer,
            )
            .one_or_none()
        )
        if row is not None:
            return row
    version = normalize_version_id(item.version_id)
    tag = normalize_etag(item.etag)
    if version or tag:
        query = db.query(IngestionEvent).filter(
            IngestionEvent.bucket == item.bucket,
            IngestionEvent.object_key == item.object_key,
        )
        if version:
            query = query.filter(IngestionEvent.version_id == version)
        else:
            query = query.filter(IngestionEvent.version_id.is_(None))
        if tag:
            query = query.filter(IngestionEvent.etag == tag)
        else:
            query = query.filter(IngestionEvent.etag.is_(None))
        row = query.one_or_none()
        if row is not None:
            return row
    return (
        db.query(IngestionEvent)
        .filter(IngestionEvent.idempotency_key == idempotency)
        .one_or_none()
    )


def _package_for(db: Session, folder: str | None, root: str) -> InboundPackage | None:
    if not folder:
        return None
    existing = (
        db.query(InboundPackage)
        .filter(InboundPackage.relative_prefix == folder)
        .one_or_none()
    )
    if existing is not None:
        return existing
    bucket = required_bucket()
    package = InboundPackage(
        folder_name=folder,
        relative_prefix=folder,
        storage_uri=f"s3://{bucket}/{root}/{folder}/",
    )
    try:
        with db.begin_nested():
            db.add(package)
            db.flush()
    except IntegrityError:
        db.expunge(package)
        package = (
            db.query(InboundPackage)
            .filter(InboundPackage.relative_prefix == folder)
            .one()
        )
    return package


def _fill(row: IngestionEvent, item: Arrival, package: InboundPackage | None) -> None:
    row.filename = _filename(item.object_key)
    row.storage_uri = storage_uri(item.object_key)
    row.size_bytes = item.size_bytes
    if item.event_time is not None:
        row.event_time = item.event_time
    row.version_id = normalize_version_id(item.version_id)
    row.etag = normalize_etag(item.etag)
    if item.sequencer:
        row.sequencer = item.sequencer
    row.source = item.source
    row.package_id = package.id if package is not None else None
    row.package = package
    row.status = ArrivalStatus.REGISTERED
    row.error_message = None
    row.updated_at = datetime.now(timezone.utc)


def register_arrival(db: Session, item: Arrival, *, refresh: bool = False) -> RegisterResult:
    """Insert one arrival, or return the row already stored for this object version."""
    root = require_inbound_root()
    expected_bucket = required_bucket()
    if item.bucket != expected_bucket:
        raise IngestionConfigError(
            "That object is not in the configured ingest bucket."
        )
    place = placement_for_key(item.object_key, root)
    if not place.inside:
        raise ValueError("That object is outside the inbound prefix.")
    idempotency = identity_key(
        bucket=item.bucket,
        object_key=item.object_key,
        version_id=item.version_id,
        etag=item.etag,
        sequencer=item.sequencer,
    )
    existing = _find_existing(db, item, idempotency)
    package = _package_for(db, place.folder, root)
    if existing is not None:
        if existing.status == ArrivalStatus.FAILED or refresh:
            _fill(existing, item, package)
            db.flush()
            return RegisterResult(existing, created=False, updated=True)
        if item.sequencer and not existing.sequencer:
            existing.sequencer = item.sequencer
            db.flush()
        return RegisterResult(existing, created=False, updated=False)

    row = IngestionEvent(
        idempotency_key=idempotency,
        bucket=item.bucket,
        object_key=item.object_key,
        filename=_filename(item.object_key),
        storage_uri=storage_uri(item.object_key),
        size_bytes=item.size_bytes,
        event_time=item.event_time,
        version_id=normalize_version_id(item.version_id),
        etag=normalize_etag(item.etag),
        sequencer=item.sequencer,
        status=ArrivalStatus.REGISTERED,
        source=item.source,
        package_id=package.id if package is not None else None,
    )
    try:
        with db.begin_nested():
            db.add(row)
            if package is not None:
                row.package = package
            db.flush()
    except IntegrityError:
        db.expunge(row)
        found = _find_existing(db, item, idempotency)
        if found is None:
            raise
        return RegisterResult(found, created=False, updated=False)
    return RegisterResult(row, created=True, updated=False)


def mark_failed(db: Session, item: Arrival, message: str) -> IngestionEvent | None:
    """Remember a failed attempt without removing the source object."""
    try:
        root = require_inbound_root()
        expected_bucket = required_bucket()
    except IngestionConfigError:
        return None
    if item.bucket != expected_bucket:
        return None
    if not placement_for_key(item.object_key, root).inside:
        return None
    idempotency = identity_key(
        bucket=item.bucket,
        object_key=item.object_key,
        version_id=item.version_id,
        etag=item.etag,
        sequencer=item.sequencer,
    )
    row = _find_existing(db, item, idempotency)
    text = message.strip()[:2000] or "Registration failed."
    if row is not None:
        if row.status == ArrivalStatus.REGISTERED:
            return row
        row.status = ArrivalStatus.FAILED
        row.error_message = text
        row.updated_at = datetime.now(timezone.utc)
        db.flush()
        return row
    row = IngestionEvent(
        idempotency_key=idempotency,
        bucket=item.bucket,
        object_key=item.object_key,
        filename=_filename(item.object_key),
        storage_uri=storage_uri(item.object_key),
        size_bytes=item.size_bytes,
        event_time=item.event_time,
        version_id=normalize_version_id(item.version_id),
        etag=normalize_etag(item.etag),
        sequencer=item.sequencer,
        status=ArrivalStatus.FAILED,
        error_message=text,
        source=item.source,
    )
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError:
        db.expunge(row)
        return _find_existing(db, item, idempotency)
    return row


def list_events(db: Session, *, limit: int = 200) -> list[IngestionEvent]:
    capped = min(max(limit, 1), 500)
    return (
        db.query(IngestionEvent)
        .options(joinedload(IngestionEvent.package))
        .order_by(IngestionEvent.id.desc())
        .limit(capped)
        .all()
    )


def _iter_current_objects(client, bucket: str, prefix: str) -> Iterator[ListedObject]:
    started = False
    try:
        paginator = client.get_paginator("list_object_versions")
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            started = True
            for ver in page.get("Versions") or []:
                if ver.get("IsLatest") is False:
                    continue
                key = ver.get("Key")
                if not isinstance(key, str):
                    continue
                yield ListedObject(
                    key=key,
                    size_bytes=ver.get("Size"),
                    etag=ver.get("ETag"),
                    version_id=ver.get("VersionId"),
                    last_modified=ver.get("LastModified"),
                )
        return
    except ClientError as exc:
        if started:
            raise
        error = getattr(exc, "response", {}).get("Error", {})
        code = str(error.get("Code") or "")
        if code not in {"AccessDenied", "NotImplemented", "MethodNotAllowed", "InvalidRequest"}:
            raise

    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents") or []:
            key = obj.get("Key")
            if not isinstance(key, str):
                continue
            yield ListedObject(
                key=key,
                size_bytes=obj.get("Size"),
                etag=obj.get("ETag"),
                version_id=None,
                last_modified=obj.get("LastModified"),
            )


def scan_inbound(db: Session) -> ScanResult:
    """Register objects already stored under the inbound prefix. Does not move them."""
    root = require_inbound_root()
    bucket = required_bucket()
    prefix = f"{root}/"
    client = s3_client()
    result = ScanResult()
    seen = 0
    for obj in _iter_current_objects(client, bucket, prefix):
        if obj.key.endswith("/"):
            result.skipped += 1
            continue
        seen += 1
        if seen > SCAN_MAX_OBJECTS:
            result.truncated = True
            break
        arrival = Arrival(
            bucket=bucket,
            object_key=obj.key,
            size_bytes=obj.size_bytes if isinstance(obj.size_bytes, int) else None,
            event_time=obj.last_modified if isinstance(obj.last_modified, datetime) else None,
            version_id=obj.version_id if isinstance(obj.version_id, str) else None,
            etag=obj.etag if isinstance(obj.etag, str) else None,
            sequencer=None,
            source="scan",
        )
        place = placement_for_key(obj.key, root)
        if not place.inside:
            result.skipped += 1
            continue
        recorded = register_arrival(db, arrival)
        if recorded.created or recorded.updated:
            result.registered += 1
        else:
            result.already_recorded += 1
    db.commit()
    return result


def reprocess_event(db: Session, event_id: int) -> IngestionEvent:
    """Re-read object metadata and register the same row again. The object stays in place."""
    row = db.get(IngestionEvent, event_id)
    if row is None:
        raise LookupError("Ingestion event not found.")
    client = s3_client()
    kwargs: dict = {"Bucket": row.bucket, "Key": row.object_key}
    if row.version_id:
        kwargs["VersionId"] = row.version_id
    try:
        head = client.head_object(**kwargs)
    except ClientError as exc:
        error = getattr(exc, "response", {}).get("Error", {})
        code = str(error.get("Code") or "HeadObjectFailed")
        row.status = ArrivalStatus.FAILED
        row.error_message = f"Could not read the source object ({code})."
        row.updated_at = datetime.now(timezone.utc)
        db.commit()
        return row
    last_modified = head.get("LastModified")
    version = head.get("VersionId")
    etag = head.get("ETag")
    size = head.get("ContentLength")
    arrival = Arrival(
        bucket=row.bucket,
        object_key=row.object_key,
        size_bytes=size if isinstance(size, int) else row.size_bytes,
        event_time=last_modified if isinstance(last_modified, datetime) else row.event_time,
        version_id=version if isinstance(version, str) else row.version_id,
        etag=etag if isinstance(etag, str) else row.etag,
        sequencer=row.sequencer,
        source="reprocess",
    )
    recorded = register_arrival(db, arrival, refresh=True)
    db.commit()
    return recorded.row


def retry_failed(db: Session) -> int:
    failed_ids = [
        row_id
        for (row_id,) in db.query(IngestionEvent.id)
        .filter(IngestionEvent.status == ArrivalStatus.FAILED)
        .all()
    ]
    recovered = 0
    for event_id in failed_ids:
        row = reprocess_event(db, event_id)
        if row.status == ArrivalStatus.REGISTERED:
            recovered += 1
    return recovered
