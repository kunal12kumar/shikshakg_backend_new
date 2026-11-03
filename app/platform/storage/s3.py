"""Amazon S3 object storage (deployed environments).

Same interface as `LocalObjectStorage`. boto3 is synchronous, so every network call runs in a
worker thread (the same pattern as the Bedrock client). Presigning is local computation (no
request is made), so `presigned_url` is plain synchronous code.

Credentials come from boto3's default chain: the ECS task role when deployed, the environment
or a profile on a laptop. Nothing here ever holds a static key.
"""

import asyncio
import mimetypes
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from app.platform.storage.base import ObjectNotFoundError, validate_key

_NOT_FOUND_CODES = frozenset({"NoSuchKey", "404", "NotFound"})


class S3ObjectStorage:
    def __init__(
        self,
        bucket: str,
        *,
        region: str,
        prefix: str = "",
        endpoint_url: str | None = None,
        client: Any | None = None,
    ) -> None:
        self._bucket = bucket
        self._prefix = prefix.strip("/")
        self._client = client or boto3.client(
            "s3",
            region_name=region,
            endpoint_url=endpoint_url,
            config=Config(
                signature_version="s3v4",
                retries={"max_attempts": 4, "mode": "standard"},
                connect_timeout=3,
                read_timeout=30,
                # Uploads and downloads run in the default thread pool; keep connections for it.
                max_pool_connections=32,
                s3={"addressing_style": "virtual" if endpoint_url is None else "path"},
            ),
        )

    def _object_key(self, key: str) -> str:
        validate_key(key)
        return f"{self._prefix}/{key}" if self._prefix else key

    def _put(self, key: str, data: bytes) -> None:
        content_type = mimetypes.guess_type(key)[0] or "application/octet-stream"
        self._client.put_object(
            Bucket=self._bucket,
            Key=self._object_key(key),
            Body=data,
            ContentType=content_type,
        )

    def _get(self, key: str) -> bytes:
        try:
            response = self._client.get_object(Bucket=self._bucket, Key=self._object_key(key))
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in _NOT_FOUND_CODES:
                raise ObjectNotFoundError(key) from exc
            raise
        body: bytes = response["Body"].read()
        return body

    def _delete(self, key: str) -> None:
        # S3 deletes are idempotent: a missing key is not an error, matching the local backend.
        self._client.delete_object(Bucket=self._bucket, Key=self._object_key(key))

    async def put(self, key: str, data: bytes) -> None:
        validate_key(key)
        await asyncio.to_thread(self._put, key, data)

    async def get(self, key: str) -> bytes:
        validate_key(key)
        return await asyncio.to_thread(self._get, key)

    async def delete(self, key: str) -> None:
        validate_key(key)
        await asyncio.to_thread(self._delete, key)

    def presigned_url(self, key: str, *, ttl_seconds: int) -> str | None:
        url: str = self._client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self._bucket, "Key": self._object_key(key)},
            ExpiresIn=ttl_seconds,
        )
        return url
