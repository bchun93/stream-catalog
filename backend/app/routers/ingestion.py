import logging

from botocore.exceptions import ClientError
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.database import get_db
from app.deps import require_admin_token
from app.models.inbound_ingestion import IngestionEvent
from app.schemas.ingestion import (
    IngestionDrainRead,
    IngestionEventRead,
    IngestionRetryRead,
    IngestionScanRead,
)
from app.services.ingestion_consumer import IngestionQueueError, drain_ingestion_queue
from app.services.ingestion_service import (
    IngestionConfigError,
    list_events,
    reprocess_event,
    retry_failed,
    scan_inbound,
)
from app.services.s3_service import required_bucket

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/ingestion", tags=["ingestion"], dependencies=[Depends(require_admin_token)])


def _to_read(row: IngestionEvent) -> IngestionEventRead:
    package = row.package
    status = row.status.value if hasattr(row.status, "value") else str(row.status)
    return IngestionEventRead(
        id=row.id,
        filename=row.filename,
        storage_uri=row.storage_uri,
        object_key=row.object_key,
        size_bytes=row.size_bytes,
        event_time=row.event_time,
        version_id=row.version_id,
        status=status,
        package_name=package.folder_name if package is not None else None,
        package_prefix=package.relative_prefix if package is not None else None,
        error_message=row.error_message,
        source=row.source,
    )


def _config_error(exc: Exception) -> HTTPException:
    return HTTPException(status_code=503, detail=str(exc))


@router.get("/events", response_model=list[IngestionEventRead])
def get_events(
    limit: int = Query(default=200, ge=1, le=500),
    db: Session = Depends(get_db),
) -> list[IngestionEventRead]:
    return [_to_read(row) for row in list_events(db, limit=limit)]


@router.post("/scan", response_model=IngestionScanRead)
def scan_existing(
    continuation_token: str | None = Query(default=None, max_length=2048),
    db: Session = Depends(get_db),
) -> IngestionScanRead:
    try:
        required_bucket()
        result = scan_inbound(db, continuation_token=continuation_token)
    except (IngestionConfigError, ValueError, RuntimeError) as exc:
        raise _config_error(exc) from exc
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code") or "ListFailed")
        raise HTTPException(
            status_code=502, detail=f"Could not list the inbound prefix ({code})."
        ) from exc
    return IngestionScanRead(
        registered=result.registered,
        already_recorded=result.already_recorded,
        skipped=result.skipped,
        truncated=result.truncated,
        continuation_token=result.continuation_token,
    )


@router.post("/events/{event_id}/reprocess", response_model=IngestionEventRead)
def reprocess(event_id: int, db: Session = Depends(get_db)) -> IngestionEventRead:
    try:
        row = reprocess_event(db, event_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (IngestionConfigError, ValueError, RuntimeError) as exc:
        raise _config_error(exc) from exc
    return _to_read(row)


@router.post("/retry-failed", response_model=IngestionRetryRead)
def retry_failed_events(db: Session = Depends(get_db)) -> IngestionRetryRead:
    try:
        recovered, remaining = retry_failed(db)
    except (IngestionConfigError, ValueError, RuntimeError) as exc:
        raise _config_error(exc) from exc
    return IngestionRetryRead(recovered=recovered, remaining=remaining)


@router.post("/drain", response_model=IngestionDrainRead)
def drain_once(max_messages: int = Query(default=10, ge=1, le=10)) -> IngestionDrainRead:
    try:
        stats = drain_ingestion_queue(max_messages=max_messages, wait_time_seconds=0)
    except IngestionQueueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ClientError as exc:
        logger.exception("Ingestion queue drain failed")
        raise HTTPException(status_code=502, detail="Could not read the ingestion queue.") from exc
    return IngestionDrainRead(
        received=stats.received,
        deleted=stats.deleted,
        registered=stats.registered,
        failed=stats.failed,
        limit=max_messages,
    )
