import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from botocore.exceptions import ClientError, EndpointConnectionError

from app.deps import require_admin_token
from app.schemas.storage import (
    PackageAbortRequest,
    PackageCompleteRequest,
    PackageFilePresignRead,
    PackagePresignRead,
    PackagePresignRequest,
    PackageUploadPartRead,
    StorageBrowseRead,
    StorageConfigRead,
    StorageFolderRead,
    StorageObjectRead,
    StorageObjectMutationRead,
    StorageObjectRenameRequest,
    StoragePresignDownloadRead,
    StoragePresignUploadRead,
    StoragePresignUploadRequest,
)
from app.services import s3_service

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/storage", tags=["storage"])


def _to_browse_read(result: s3_service.S3BrowseResult) -> StorageBrowseRead:
    return StorageBrowseRead(
        bucket=result.bucket,
        root_prefix=result.root_prefix,
        prefix=result.prefix,
        folders=[StorageFolderRead(name=f.name, prefix=f.prefix) for f in result.folders],
        objects=[
            StorageObjectRead(
                key=obj.key,
                name=obj.name,
                size_bytes=obj.size_bytes,
                last_modified=obj.last_modified,
                etag=obj.etag or "",
                storage_uri=s3_service.storage_uri(obj.key),
            )
            for obj in result.objects
        ],
        truncated=result.truncated,
    )


@router.get("/config", response_model=StorageConfigRead)
def get_storage_config(_: None = Depends(require_admin_token)):
    try:
        bucket = s3_service.required_bucket()
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return StorageConfigRead(
        bucket=bucket,
        root_prefix=s3_service.settings_root_prefix(),
    )


@router.get("/browse", response_model=StorageBrowseRead)
def browse_storage(
    prefix: str = Query("", description="Folder path under the configured ingest root"),
    max_keys: int = Query(500, ge=1, le=5000),
    _: None = Depends(require_admin_token),
):
    try:
        result = s3_service.browse_objects(prefix, max_keys=max_keys)
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except EndpointConnectionError as exc:
        logger.exception("browse_storage failed")
        raise HTTPException(
            status_code=503,
            detail=(
                "S3 is unreachable from this API process (DNS or network). "
                "Restart the backend after sleep, VPN, or Wi-Fi changes."
            ),
        ) from exc
    except Exception as exc:
        logger.exception("browse_storage failed")
        raise HTTPException(status_code=503, detail=f"S3 browse failed: {exc}") from exc
    return _to_browse_read(result)


@router.post("/presign-upload", response_model=StoragePresignUploadRead)
def presign_upload(
    payload: StoragePresignUploadRequest,
    _: None = Depends(require_admin_token),
):
    try:
        result = s3_service.presign_upload(
            relative_prefix=payload.prefix,
            filename=payload.filename,
            content_type=payload.content_type,
        )
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("presign_upload failed")
        raise HTTPException(status_code=503, detail=f"S3 presign upload failed: {exc}") from exc
    return StoragePresignUploadRead(
        key=result.key,
        storage_uri=result.storage_uri,
        upload_url=result.upload_url,
        method=result.method,
        headers=result.headers,
    )


@router.post("/presign-package", response_model=PackagePresignRead)
def presign_package(
    payload: PackagePresignRequest,
    _: None = Depends(require_admin_token),
):
    try:
        result = s3_service.presign_package_upload(
            package_name=payload.package_name,
            files=[
                (item.relative_path, item.content_type, item.size_bytes)
                for item in payload.files
            ],
        )
    except s3_service.PackageInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("presign_package failed")
        raise HTTPException(status_code=503, detail="S3 package presign failed.") from exc
    return PackagePresignRead(
        package_name=result.package_name,
        prefix=result.prefix,
        storage_uri=result.storage_uri,
        files=[
            PackageFilePresignRead(
                source_path=item.source_path,
                relative_path=item.relative_path,
                key=item.key,
                storage_uri=item.storage_uri,
                upload_url=item.upload_url,
                method=item.method,
                headers=item.headers,
                upload_id=item.upload_id,
                parts=[
                    PackageUploadPartRead(
                        part_number=part.part_number,
                        upload_url=part.upload_url,
                        byte_start=part.byte_start,
                        byte_end=part.byte_end,
                    )
                    for part in item.parts
                ]
                if item.parts
                else None,
            )
            for item in result.files
        ],
    )


@router.post("/package-upload/complete")
def complete_package_upload(
    payload: PackageCompleteRequest,
    _: None = Depends(require_admin_token),
):
    try:
        uri = s3_service.complete_package_upload(
            payload.key,
            payload.upload_id,
            [(part.part_number, part.etag) for part in payload.parts],
        )
    except s3_service.PackageInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ClientError as exc:
        _raise_package_conflict(exc)
    except Exception as exc:
        logger.exception("complete_package_upload failed")
        raise HTTPException(status_code=503, detail="S3 package complete failed.") from exc
    return {"storage_uri": uri}


@router.post("/package-upload/abort", status_code=204)
def abort_package_upload(
    payload: PackageAbortRequest,
    _: None = Depends(require_admin_token),
):
    try:
        s3_service.abort_package_upload(payload.key, payload.upload_id)
    except s3_service.PackageInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("abort_package_upload failed")
        raise HTTPException(status_code=503, detail="S3 package abort failed.") from exc


@router.get("/presign-download", response_model=StoragePresignDownloadRead)
def presign_download(
    key: str = Query(..., min_length=1),
    _: None = Depends(require_admin_token),
):
    try:
        url = s3_service.presign_download(key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("presign_download failed")
        raise HTTPException(status_code=503, detail=f"S3 presign download failed: {exc}") from exc
    return StoragePresignDownloadRead(
        download_url=url,
        key=key,
        storage_uri=s3_service.storage_uri(key),
    )


def _raise_package_conflict(exc: ClientError) -> None:
    code = str(exc.response.get("Error", {}).get("Code", ""))
    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    if code in {"PreconditionFailed", "ConditionalRequestConflict"} or status in {409, 412}:
        raise HTTPException(
            status_code=409,
            detail="That object already exists.",
        ) from exc
    raise HTTPException(status_code=503, detail="S3 package upload failed.") from exc


def _raise_s3_mutation_error(operation: str, exc: ClientError) -> None:
    code = str(exc.response.get("Error", {}).get("Code", ""))
    status = 403 if code in {"AccessDenied", "AllAccessDisabled"} else 503
    logger.exception("S3 %s failed with AWS error %s", operation, code or "unknown")
    raise HTTPException(
        status_code=status,
        detail=(
            f"S3 permission denied while attempting to {operation} the object."
            if status == 403
            else f"S3 {operation} failed. Retry or check the server logs."
        ),
    ) from exc


@router.patch("/objects/rename", response_model=StorageObjectMutationRead)
def rename_storage_object(
    payload: StorageObjectRenameRequest,
    _: None = Depends(require_admin_token),
):
    try:
        key, uri = s3_service.rename_object(
            payload.key,
            payload.new_name,
            payload.expected_etag,
            payload.expected_size,
        )
        return StorageObjectMutationRead(key=key, storage_uri=uri)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except s3_service.StaleObjectError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ClientError as exc:
        _raise_s3_mutation_error("rename", exc)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("rename_storage_object failed")
        raise HTTPException(status_code=503, detail="S3 rename failed.") from exc


@router.delete("/objects", status_code=204)
def delete_storage_object(
    key: str = Query(..., min_length=1),
    expected_etag: str = Query(..., min_length=1),
    _: None = Depends(require_admin_token),
):
    try:
        s3_service.delete_object(key, expected_etag)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except s3_service.StaleObjectError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ClientError as exc:
        _raise_s3_mutation_error("delete", exc)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("delete_storage_object failed")
        raise HTTPException(status_code=503, detail="S3 delete failed.") from exc
