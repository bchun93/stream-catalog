import secrets

from fastapi import Header, HTTPException, Request

from app.config import settings


def _token_matches(provided: str | None, expected: str) -> bool:
    supplied = (provided or "").strip()
    if not supplied or len(supplied) != len(expected):
        return False
    return secrets.compare_digest(supplied, expected)


def require_admin_token() -> None:
    """Catalog, S3, and ingest routes are open. No admin key is required."""
    return None


def require_consumer_secret(
    x_rekognition_consumer_secret: str | None = Header(default=None),
) -> None:
    """Protect the SQS consumer endpoint. The secret must be configured."""
    expected = (settings.rekognition_consumer_secret or "").strip()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="REKOGNITION_CONSUMER_SECRET is not configured on the server.",
        )
    if not _token_matches(x_rekognition_consumer_secret, expected):
        raise HTTPException(
            status_code=403, detail="Missing or invalid consumer secret."
        )


def require_db(request: Request) -> None:
    if not getattr(request.app.state, "db_ready", False):
        raise HTTPException(
            status_code=503,
            detail=(
                "Database not configured. On Render, set DATABASE_URL to your "
                "Neon PostgreSQL URL (Dashboard → Environment)."
            ),
        )
