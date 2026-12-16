from unittest.mock import patch

import pytest

from app.services import s3_service
from app.services.s3_service import PackageInputError


def test_normalize_package_path_keeps_nested_files():
    assert (
        s3_service.normalize_package_relative_path("video/Feature Master.mov")
        == "video/Feature Master.mov"
    )
    assert s3_service.normalize_package_relative_path("subs/café.srt") == "subs/café.srt"
    assert s3_service.normalize_package_relative_path("_.._") == "_.._"


@pytest.mark.parametrize(
    "path",
    [
        "../secret.txt",
        "video/../../secret.txt",
        "/etc/passwd",
        "video/",
        "",
        "a/../b.mov",
        ".env",
        "video/.secret.mov",
        "video/file\u200b.txt",
        "video/．．",
        "foo／secret.txt",
    ],
)
def test_normalize_package_path_rejects_traversal(path: str):
    with pytest.raises(PackageInputError):
        s3_service.normalize_package_relative_path(path)


def test_presign_package_keeps_the_tree_under_one_folder(configured_s3):
    class FakeClient:
        def generate_presigned_url(self, _operation, *, Params, ExpiresIn, HttpMethod):
            assert ExpiresIn == s3_service.PACKAGE_URL_TTL
            assert HttpMethod == "PUT"
            assert "ContentLength" in Params
            assert Params["IfNoneMatch"] == "*"
            return f"https://upload.test/{Params['Key']}"

    with (
        patch.object(s3_service, "s3_client", return_value=FakeClient()),
        patch.object(s3_service, "package_folder_name", return_value="Acme_PKG-1"),
    ):
        result = s3_service.presign_package_upload(
            package_name="Acme PKG",
            files=[
                ("video/Feature Master.mov", "video/quicktime", 12),
                ("subs/café.srt", None, 4),
                ("a b.txt", None, 1),
                ("a_b.txt", None, 1),
                ("notes/日本語.txt", None, 2),
            ],
        )

    assert result.prefix == "Acme_PKG-1"
    assert result.storage_uri == "s3://bucket/deliveries/inbound/Acme_PKG-1"
    assert [item.key for item in result.files] == [
        "deliveries/inbound/Acme_PKG-1/video/Feature Master.mov",
        "deliveries/inbound/Acme_PKG-1/subs/café.srt",
        "deliveries/inbound/Acme_PKG-1/a b.txt",
        "deliveries/inbound/Acme_PKG-1/a_b.txt",
        "deliveries/inbound/Acme_PKG-1/notes/日本語.txt",
    ]
    assert result.files[0].upload_url
    assert result.files[0].parts is None
    assert result.files[0].headers["If-None-Match"] == "*"
    assert "Content-Length" not in result.files[0].headers


def test_presign_package_rejects_duplicate_paths(configured_s3):
    with pytest.raises(PackageInputError):
        s3_service.presign_package_upload(
            package_name="Acme",
            files=[("notes.txt", None, 1), ("notes.txt", None, 1)],
        )


def test_large_package_file_uses_multipart(configured_s3):
    class FakeClient:
        def __init__(self):
            self.created: list[str] = []

        def create_multipart_upload(self, **kwargs):
            self.created.append(kwargs["Key"])
            return {"UploadId": "upload-1"}

        def generate_presigned_url(self, operation, *, Params, ExpiresIn, HttpMethod):
            assert operation == "upload_part"
            assert Params["UploadId"] == "upload-1"
            assert HttpMethod == "PUT"
            return f"https://upload.test/{Params['PartNumber']}"

    client = FakeClient()
    with (
        patch.object(s3_service, "s3_client", return_value=client),
        patch.object(s3_service, "package_folder_name", return_value="Big-1"),
    ):
        result = s3_service.presign_package_upload(
            package_name="Big",
            files=[("video/master.mov", "video/quicktime", 80 * 1024 * 1024)],
        )

    assert client.created == ["deliveries/inbound/Big-1/video/master.mov"]
    parts = result.files[0].parts or []
    assert result.files[0].upload_id == "upload-1"
    assert len(parts) >= 2
    assert parts[0].byte_start == 0
    assert parts[0].byte_end == 64 * 1024 * 1024
    assert parts[-1].byte_end == 80 * 1024 * 1024
    assert result.files[0].headers == {"Content-Type": "video/quicktime"}


def test_huge_package_file_keeps_parts_within_s3_limit(configured_s3):
    class FakeClient:
        def create_multipart_upload(self, **kwargs):
            return {"UploadId": "upload-big"}

        def generate_presigned_url(self, _operation, *, Params, ExpiresIn, HttpMethod):
            return f"https://upload.test/{Params['PartNumber']}"

    size = 600 * 1024 * 1024 * 1024
    with (
        patch.object(s3_service, "s3_client", return_value=FakeClient()),
        patch.object(s3_service, "package_folder_name", return_value="Huge-1"),
    ):
        result = s3_service.presign_package_upload(
            package_name="Huge",
            files=[("video/master.mov", "video/quicktime", size)],
        )

    parts = result.files[0].parts or []
    assert parts
    assert all(part.byte_end - part.byte_start <= 5 * 1024 * 1024 * 1024 for part in parts)
    assert parts[-1].byte_end == size
    assert len(parts) < 10000


def test_complete_package_upload_refuses_to_replace_an_existing_object(configured_s3):
    class FakeClient:
        def __init__(self):
            self.kwargs: dict | None = None

        def complete_multipart_upload(self, **kwargs):
            self.kwargs = kwargs
            return {}

    client = FakeClient()
    with patch.object(s3_service, "s3_client", return_value=client):
        uri = s3_service.complete_package_upload(
            "deliveries/inbound/pkg/video/master.mov",
            "upload-1",
            [(2, '"second"'), (1, '"first"')],
        )

    assert uri == "s3://bucket/deliveries/inbound/pkg/video/master.mov"
    assert client.kwargs is not None
    assert client.kwargs["IfNoneMatch"] == "*"
    assert client.kwargs["MultipartUpload"]["Parts"] == [
        {"PartNumber": 1, "ETag": '"first"'},
        {"PartNumber": 2, "ETag": '"second"'},
    ]


def test_presign_package_requires_an_ingest_root(configured_s3):
    with (
        patch.object(s3_service.settings, "ingest_s3_prefix", ""),
        patch.object(s3_service.settings, "aspera_drop_prefix", ""),
        patch.object(s3_service, "s3_client", side_effect=AssertionError("S3 client should not be created")),
        pytest.raises(RuntimeError),
    ):
        s3_service.presign_package_upload(
            package_name="Acme",
            files=[("video/master.mov", None, 10)],
        )


def test_presign_package_rejects_too_many_parts_before_s3(configured_s3):
    files = [("a.mov", None, 400 * 1024 * 1024 * 1024), ("b.mov", None, 400 * 1024 * 1024 * 1024)]
    with (
        patch.object(s3_service, "s3_client", side_effect=AssertionError("S3 client should not be created")),
        pytest.raises(PackageInputError, match="too many upload parts"),
    ):
        s3_service.presign_package_upload(package_name="Wide", files=files)


def test_presign_aborts_multipart_uploads_when_a_later_file_fails(configured_s3):
    class FakeClient:
        def __init__(self):
            self.created = 0
            self.aborted: list[str] = []

        def create_multipart_upload(self, **kwargs):
            self.created += 1
            if self.created == 2:
                raise RuntimeError("second file failed")
            return {"UploadId": "upload-1"}

        def generate_presigned_url(self, _operation, *, Params, ExpiresIn, HttpMethod):
            return f"https://upload.test/{Params['PartNumber']}"

        def abort_multipart_upload(self, **kwargs):
            self.aborted.append(kwargs["Key"])

    client = FakeClient()
    with (
        patch.object(s3_service, "s3_client", return_value=client),
        patch.object(s3_service, "package_folder_name", return_value="Abort-1"),
        pytest.raises(RuntimeError, match="second file failed"),
    ):
        s3_service.presign_package_upload(
            package_name="Abort",
            files=[
                ("a.mov", "video/quicktime", 80 * 1024 * 1024),
                ("b.mov", "video/quicktime", 80 * 1024 * 1024),
            ],
        )

    assert client.aborted == ["deliveries/inbound/Abort-1/a.mov"]


def test_presign_package_rejects_a_drop_larger_than_five_tebibytes(configured_s3):
    huge = 3 * 1024 * 1024 * 1024 * 1024
    with (
        patch.object(s3_service, "s3_client", side_effect=AssertionError("S3 client should not be created")),
        pytest.raises(PackageInputError, match="larger than one drop"),
    ):
        s3_service.presign_package_upload(
            package_name="Big",
            files=[("a.mov", None, huge), ("b.mov", None, huge)],
        )


def test_package_file_over_s3_max_is_rejected(configured_s3):
    with pytest.raises(PackageInputError):
        s3_service.presign_package_upload(
            package_name="Huge",
            files=[("video/master.mov", None, 5 * 1024 * 1024 * 1024 * 1024 + 1)],
        )


@pytest.fixture
def configured_s3():
    with (
        patch.object(s3_service.settings, "ingest_s3_bucket", "bucket"),
        patch.object(s3_service.settings, "ingest_s3_prefix", "deliveries"),
        patch.object(s3_service.settings, "aspera_drop_prefix", "inbound"),
    ):
        yield
