from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class IngestionEventRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    filename: str
    storage_uri: str
    object_key: str
    size_bytes: int | None
    event_time: datetime | None
    version_id: str | None
    status: str
    package_name: str | None
    package_prefix: str | None
    error_message: str | None
    source: str


class IngestionScanRead(BaseModel):
    registered: int
    already_recorded: int
    skipped: int
    truncated: bool
    continuation_token: str | None = None


class IngestionRetryRead(BaseModel):
    recovered: int
    remaining: int


class IngestionDrainRead(BaseModel):
    received: int
    deleted: int
    registered: int
    failed: int
    limit: int = Field(ge=1, le=10)
