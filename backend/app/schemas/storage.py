from datetime import datetime
import re

from pydantic import BaseModel, Field, field_validator

_CONTENT_TYPE = re.compile(r"^[\w!#$&^.+-]+/[\w!#$&^.+-]+$")


class StorageConfigRead(BaseModel):
    bucket: str
    root_prefix: str


class StorageFolderRead(BaseModel):
    name: str
    prefix: str


class StorageObjectRead(BaseModel):
    key: str
    name: str
    size_bytes: int | None = None
    last_modified: datetime | None = None
    etag: str
    storage_uri: str


class StorageBrowseRead(BaseModel):
    bucket: str
    root_prefix: str
    prefix: str
    folders: list[StorageFolderRead]
    objects: list[StorageObjectRead]
    truncated: bool


class StoragePresignUploadRequest(BaseModel):
    prefix: str = ""
    filename: str = Field(min_length=1)
    content_type: str | None = None


class StoragePresignUploadRead(BaseModel):
    key: str
    storage_uri: str
    upload_url: str
    method: str
    headers: dict[str, str]


class PackageFilePresignRequest(BaseModel):
    relative_path: str = Field(min_length=1, max_length=512)
    content_type: str | None = Field(default=None, max_length=200)
    size_bytes: int = Field(ge=0, le=5 * 1024 * 1024 * 1024 * 1024)

    @field_validator("content_type")
    @classmethod
    def _content_type(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        mime = value.split(";", 1)[0].strip()
        if not _CONTENT_TYPE.match(mime):
            raise ValueError("content_type must be a media type like video/mp4.")
        return mime


class PackagePresignRequest(BaseModel):
    package_name: str = Field(min_length=1, max_length=200)
    files: list[PackageFilePresignRequest] = Field(min_length=1, max_length=1000)


class PackageUploadPartRead(BaseModel):
    part_number: int
    upload_url: str
    byte_start: int
    byte_end: int


class PackageFilePresignRead(BaseModel):
    source_path: str
    relative_path: str
    key: str
    storage_uri: str
    upload_url: str | None = None
    method: str
    headers: dict[str, str]
    upload_id: str | None = None
    parts: list[PackageUploadPartRead] | None = None


class PackagePresignRead(BaseModel):
    package_name: str
    prefix: str
    storage_uri: str
    files: list[PackageFilePresignRead]


class PackagePartComplete(BaseModel):
    part_number: int = Field(ge=1, le=10000)
    etag: str = Field(min_length=1, max_length=200)


class PackageCompleteRequest(BaseModel):
    key: str = Field(min_length=1)
    upload_id: str = Field(min_length=1, max_length=1024)
    parts: list[PackagePartComplete] = Field(min_length=1, max_length=10000)


class PackageAbortRequest(BaseModel):
    key: str = Field(min_length=1)
    upload_id: str = Field(min_length=1, max_length=1024)


class StoragePresignDownloadRead(BaseModel):
    download_url: str
    key: str
    storage_uri: str


class StorageObjectRenameRequest(BaseModel):
    key: str = Field(min_length=1)
    new_name: str = Field(min_length=1, max_length=255)
    expected_etag: str = Field(min_length=1)
    expected_size: int = Field(ge=0)


class StorageObjectMutationRead(BaseModel):
    key: str
    storage_uri: str
