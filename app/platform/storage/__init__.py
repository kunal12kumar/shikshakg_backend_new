"""Object storage for uploaded files (question PDFs, page images, question media, lecture files).

Two backends behind one interface (`ObjectStorage`), chosen by `STORAGE_BACKEND`:

- `local` (development and tests): a directory, shared by the API and worker containers through a
  volume.
- `s3` (every deployed environment, which settings enforce): a private bucket. Deployed tasks
  share no disk, so local storage cannot work there.

Files are never served straight from storage by the API process when S3 is in use: question
images and lecture files get short-lived presigned S3 URLs, and `/files/{token}` redirects to
one. On local disk, staff routes and `/files/{token}` stream them after an auth check or a
signature check (`FileUrlSigner`).
"""

from app.core.config import Settings
from app.platform.storage.base import (
    InvalidKeyError,
    ObjectNotFoundError,
    ObjectStorage,
)
from app.platform.storage.local import LocalObjectStorage
from app.platform.storage.s3 import S3ObjectStorage
from app.platform.storage.signing import FileUrlSigner, InvalidFileTokenError


def create_storage(settings: Settings) -> ObjectStorage:
    if settings.STORAGE_BACKEND == "s3":
        if not settings.STORAGE_S3_BUCKET:
            raise ValueError("STORAGE_S3_BUCKET is required when STORAGE_BACKEND=s3")
        return S3ObjectStorage(
            settings.STORAGE_S3_BUCKET,
            region=settings.AWS_REGION,
            prefix=settings.STORAGE_S3_PREFIX,
            endpoint_url=settings.STORAGE_S3_ENDPOINT_URL,
        )
    return LocalObjectStorage(settings.STORAGE_LOCAL_ROOT)


__all__ = [
    "FileUrlSigner",
    "InvalidFileTokenError",
    "InvalidKeyError",
    "LocalObjectStorage",
    "ObjectNotFoundError",
    "ObjectStorage",
    "S3ObjectStorage",
    "create_storage",
]
