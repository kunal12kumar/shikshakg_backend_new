import asyncio
import os
import uuid
from pathlib import Path

from app.platform.storage.base import InvalidKeyError, ObjectNotFoundError, validate_key

__all__ = ["InvalidKeyError", "LocalObjectStorage", "ObjectNotFoundError"]


class LocalObjectStorage:
    def __init__(self, root: str | Path) -> None:
        self._root = Path(root).resolve()

    def _path(self, key: str) -> Path:
        validate_key(key)
        path = (self._root / key).resolve()
        if self._root not in path.parents:
            raise InvalidKeyError(key)
        return path

    def _put(self, key: str, data: bytes) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)  # atomic: readers never see a half-written file

    def _get(self, key: str) -> bytes:
        try:
            return self._path(key).read_bytes()
        except FileNotFoundError as exc:
            raise ObjectNotFoundError(key) from exc

    async def put(self, key: str, data: bytes) -> None:
        await asyncio.to_thread(self._put, key, data)

    async def get(self, key: str) -> bytes:
        return await asyncio.to_thread(self._get, key)

    async def delete(self, key: str) -> None:
        await asyncio.to_thread(self._path(key).unlink, True)

    def presigned_url(self, key: str, *, ttl_seconds: int) -> str | None:
        return None  # served by the API through /files/{token}

    def path_for(self, key: str) -> Path:
        """Filesystem path for streaming a stored file (local storage only)."""
        path = self._path(key)
        if not path.is_file():
            raise ObjectNotFoundError(key)
        return path
