"""Object storage for uploaded files (question PDFs, page images, question media).

Local development and tests use `LocalObjectStorage` (a directory, shared by the API and worker
containers through a volume). Deployed environments get an S3 adapter with the same interface
when staging is stood up (decision D8 deferred it).

Files are never served straight from storage. Staff routes stream them after an auth check;
student-facing media gets short-lived signed URLs (`FileUrlSigner`), the local stand-in for
CloudFront signed URLs (decision D2).
"""

from app.platform.storage.local import InvalidKeyError, LocalObjectStorage, ObjectNotFoundError
from app.platform.storage.signing import FileUrlSigner, InvalidFileTokenError

__all__ = [
    "FileUrlSigner",
    "InvalidFileTokenError",
    "InvalidKeyError",
    "LocalObjectStorage",
    "ObjectNotFoundError",
]
