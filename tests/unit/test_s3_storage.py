"""S3 object storage against moto's in-process S3 (real boto3 code paths, no network)."""

from collections.abc import Iterator
from urllib.parse import parse_qs, urlparse

import boto3
import pytest
from moto import mock_aws

from app.platform.storage import (
    InvalidKeyError,
    LocalObjectStorage,
    ObjectNotFoundError,
    S3ObjectStorage,
    create_storage,
)
from tests.conftest import make_settings

BUCKET = "shikshag-test-bucket"
REGION = "ap-south-1"


@pytest.fixture
def storage(monkeypatch: pytest.MonkeyPatch) -> Iterator[S3ObjectStorage]:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        boto3.client("s3", region_name=REGION).create_bucket(
            Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION}
        )
        yield S3ObjectStorage(BUCKET, region=REGION)


async def test_put_get_delete_round_trip(storage: S3ObjectStorage) -> None:
    await storage.put("questions/abc/1.png", b"png-bytes")
    assert await storage.get("questions/abc/1.png") == b"png-bytes"
    await storage.delete("questions/abc/1.png")
    with pytest.raises(ObjectNotFoundError):
        await storage.get("questions/abc/1.png")


async def test_deleting_a_missing_key_is_not_an_error(storage: S3ObjectStorage) -> None:
    await storage.delete("questions/never/existed.png")  # same behaviour as local disk


async def test_a_missing_key_is_object_not_found(storage: S3ObjectStorage) -> None:
    with pytest.raises(ObjectNotFoundError):
        await storage.get("questions/nothing/here.png")


@pytest.mark.parametrize("key", ["../etc/passwd", "/abs", "UPPER/case", "a//b", "a/../b", ""])
async def test_keys_are_validated_like_the_local_backend(
    storage: S3ObjectStorage, key: str
) -> None:
    with pytest.raises(InvalidKeyError):
        await storage.put(key, b"x")
    with pytest.raises(InvalidKeyError):
        await storage.get(key)
    with pytest.raises(InvalidKeyError):
        await storage.delete(key)
    with pytest.raises(InvalidKeyError):
        storage.presigned_url(key, ttl_seconds=60)


async def test_content_type_follows_the_extension(storage: S3ObjectStorage) -> None:
    await storage.put("questions/q/1.png", b"x")
    await storage.put("lectures/l/video.mp4", b"x")
    s3 = boto3.client("s3", region_name=REGION)
    assert s3.head_object(Bucket=BUCKET, Key="questions/q/1.png")["ContentType"] == "image/png"
    assert s3.head_object(Bucket=BUCKET, Key="lectures/l/video.mp4")["ContentType"] == "video/mp4"


async def test_prefix_scopes_every_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION})
        scoped = S3ObjectStorage(BUCKET, region=REGION, prefix="/staging/")
        await scoped.put("questions/q/1.png", b"x")
        assert s3.head_object(Bucket=BUCKET, Key="staging/questions/q/1.png")
        assert await scoped.get("questions/q/1.png") == b"x"


def test_presigned_url_points_at_the_object_and_expires(storage: S3ObjectStorage) -> None:
    url = storage.presigned_url("questions/q/1.png", ttl_seconds=900)
    assert url is not None
    parsed = urlparse(url)
    assert parsed.scheme == "https"
    assert parsed.hostname == f"{BUCKET}.s3.{REGION}.amazonaws.com"
    assert parsed.path == "/questions/q/1.png"
    query = parse_qs(parsed.query)
    assert query["X-Amz-Expires"] == ["900"]
    assert query["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"]
    assert "X-Amz-Signature" in query


def test_local_storage_offers_no_direct_url(tmp_path: object) -> None:
    local = LocalObjectStorage(str(tmp_path))
    assert local.presigned_url("questions/q/1.png", ttl_seconds=60) is None


def test_factory_picks_the_backend_from_settings(
    tmp_path: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    local = create_storage(make_settings(STORAGE_BACKEND="local", STORAGE_LOCAL_ROOT=str(tmp_path)))
    assert isinstance(local, LocalObjectStorage)
    remote = create_storage(make_settings(STORAGE_BACKEND="s3", STORAGE_S3_BUCKET=BUCKET))
    assert isinstance(remote, S3ObjectStorage)
