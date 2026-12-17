"""Register objects that land under the inbound prefix.

Source objects stay where they are. This module lists and heads them, and never
copies, moves, or deletes them.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from datetime import datetime, timezone

from botocore.exceptions import ClientError
from sqlalchemy import nullslast
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.models.inbound_ingestion import ArrivalStatus, InboundPackage, IngestionEvent
from app.services.s3_service import required_bucket, s3_client, settings_root_prefix, storage_uri

SCAN_PAGE_SIZE = 1000
RETRY_BATCH_SIZE = 100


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
    continuation_token: str | None = None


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
    if tag:
        raw = f"obj\n{bucket}\n{object_key}\n{tag}"
    elif version:
        raw = f"obj\n{bucket}\n{object_key}\n{version}"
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
                IngestionEvent.object_key == item.object_key,
                IngestionEvent.sequencer == item.sequencer,
            )
            .order_by(IngestionEvent.id.asc())
            .first()
        )
        if row is not None:
            return row
    version = normalize_version_id(item.version_id)
    tag = normalize_etag(item.etag)
    if tag:
        rows = (
            db.query(IngestionEvent)
            .filter(
                IngestionEvent.bucket == item.bucket,
                IngestionEvent.object_key == item.object_key,
                IngestionEvent.etag == tag,
            )
            .order_by(IngestionEvent.id.asc())
            .all()
        )
        if version:
            for row in rows:
                if row.version_id == version:
                    return row
            for row in rows:
                if row.version_id is None:
                    return row
        elif rows:
            for row in rows:
                if row.version_id is None:
                    return row
            return rows[0]
    elif version:
        row = (
            db.query(IngestionEvent)
            .filter(
                IngestionEvent.bucket == item.bucket,
                IngestionEvent.object_key == item.object_key,
                IngestionEvent.version_id == version,
            )
            .order_by(IngestionEvent.id.asc())
            .first()
        )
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


def _remember_identity(row: IngestionEvent, item: Arrival) -> None:
    """Fill version and sequencer onto a row that was stored before those values arrived."""
    version = normalize_version_id(item.version_id)
    if version and not row.version_id:
        row.version_id = version
    tag = normalize_etag(item.etag)
    if tag and not row.etag:
        row.etag = tag
    if item.sequencer and not row.sequencer:
        row.sequencer = item.sequencer
    if tag or version or item.sequencer:
        row.idempotency_key = identity_key(
            bucket=row.bucket,
            object_key=row.object_key,
            version_id=row.version_id,
            etag=row.etag,
            sequencer=row.sequencer,
        )


def _fill(row: IngestionEvent, item: Arrival, package: InboundPackage | None) -> None:
    row.filename = _filename(item.object_key)
    row.storage_uri = storage_uri(item.object_key)
    row.size_bytes = item.size_bytes
    if item.event_time is not None:
        row.event_time = item.event_time
    version = normalize_version_id(item.version_id)
    if version:
        row.version_id = version
    tag = normalize_etag(item.etag)
    if tag:
        row.etag = tag
    if item.sequencer:
        row.sequencer = item.sequencer
    row.idempotency_key = identity_key(
        bucket=item.bucket,
        object_key=item.object_key,
        version_id=row.version_id,
        etag=row.etag,
        sequencer=row.sequencer,
    )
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
        _remember_identity(existing, item)
        if existing.status == ArrivalStatus.FAILED or refresh:
            _fill(existing, item, package)
            db.flush()
            return RegisterResult(existing, created=False, updated=True)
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
        _remember_identity(found, item)
        db.flush()
        return RegisterResult(found, created=False, updated=False)
    return RegisterResult(row, created=True, updated=False)


def mark_failed(db: Session, item: Arrival, message: str) -> IngestionEvent | None:
    """Remember a failed attempt without removing the source object."""
    try:
        root = require_inbound_root()
        expected_bucket = required_bucket()
    except (IngestionConfigError, ValueError):
        return None
    if item.bucket != expected_bucket:
        return None
    place = placement_for_key(item.object_key, root)
    if not place.inside:
        return None
    package = _package_for(db, place.folder, root)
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
        row.package_id = package.id if package is not None else None
        row.package = package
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
        package_id=package.id if package is not None else None,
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
        .order_by(nullslast(IngestionEvent.event_time.desc()), IngestionEvent.id.desc())
        .limit(capped)
        .all()
    )


def _listed_object(obj: dict) -> ListedObject | None:
    key = obj.get("Key")
    if not isinstance(key, str):
        return None
    size = obj.get("Size")
    etag = obj.get("ETag")
    modified = obj.get("LastModified")
    return ListedObject(
        key=key,
        size_bytes=size if isinstance(size, int) else None,
        etag=etag if isinstance(etag, str) else None,
        version_id=None,
        last_modified=modified if isinstance(modified, datetime) else None,
    )


def scan_inbound(db: Session, *, continuation_token: str | None = None) -> ScanResult:
    """Register one page of objects already stored under the inbound prefix.

    Pass the previous continuation token to read the next page. Does not move objects.
    Listing uses ListObjectsV2, which returns current objects only, so a scan cannot
    walk historical versions. A later notification fills in the version id.
    """
    root = require_inbound_root()
    bucket = required_bucket()
    prefix = f"{root}/"
    client = s3_client()
    kwargs: dict = {"Bucket": bucket, "Prefix": prefix, "MaxKeys": SCAN_PAGE_SIZE}
    token = (continuation_token or "").strip()
    if token:
        kwargs["ContinuationToken"] = token
    page = client.list_objects_v2(**kwargs)
    result = ScanResult()
    for obj in page.get("Contents") or []:
        if not isinstance(obj, dict):
            continue
        listed = _listed_object(obj)
        if listed is None or listed.key.endswith("/"):
            result.skipped += 1
            continue
        arrival = Arrival(
            bucket=bucket,
            object_key=listed.key,
            size_bytes=listed.size_bytes,
            event_time=listed.last_modified,
            version_id=None,
            etag=listed.etag,
            sequencer=None,
            source="scan",
        )
        place = placement_for_key(listed.key, root)
        if not place.inside:
            result.skipped += 1
            continue
        recorded = register_arrival(db, arrival)
        if recorded.created or recorded.updated:
            result.registered += 1
        else:
            result.already_recorded += 1
    next_token = page.get("NextContinuationToken")
    result.truncated = bool(page.get("IsTruncated")) and isinstance(next_token, str) and bool(next_token)
    result.continuation_token = next_token if result.truncated else None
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
        if row.status == ArrivalStatus.REGISTERED:
            raise RuntimeError(f"Could not read the source object ({code}).") from exc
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


def retry_failed(db: Session) -> tuple[int, int]:
    failed_ids = [
        row_id
        for (row_id,) in db.query(IngestionEvent.id)
        .filter(IngestionEvent.status == ArrivalStatus.FAILED)
        .order_by(IngestionEvent.id.asc())
        .limit(RETRY_BATCH_SIZE)
        .all()
    ]
    recovered = 0
    for event_id in failed_ids:
        row = reprocess_event(db, event_id)
        if row.status == ArrivalStatus.REGISTERED:
            recovered += 1
    remaining = (
        db.query(IngestionEvent)
        .filter(IngestionEvent.status == ArrivalStatus.FAILED)
        .count()
    )
    return recovered, remaining
