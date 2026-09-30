"""Signed, short-lived file URLs (question images): `/api/v1/files/{token}`. The token names the
file and expires; there is no other way to reach stored files without staff credentials."""

import mimetypes

from fastapi import APIRouter
from fastapi.responses import FileResponse
from starlette.requests import Request

from app.core.errors import NotFoundError
from app.platform.storage import (
    FileUrlSigner,
    InvalidFileTokenError,
    InvalidKeyError,
    LocalObjectStorage,
    ObjectNotFoundError,
)

router = APIRouter(tags=["files"])


@router.get("/files/{token}")
async def signed_file(request: Request, token: str) -> FileResponse:
    signer: FileUrlSigner = request.app.state.file_signer
    storage: LocalObjectStorage = request.app.state.storage
    try:
        key = signer.verify(token)
        path = storage.path_for(key)
    except (InvalidFileTokenError, InvalidKeyError, ObjectNotFoundError) as exc:
        # Expired, forged and missing all look the same from outside.
        raise NotFoundError(
            "This link has expired or doesn't exist.", code="file_not_found"
        ) from exc
    media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return FileResponse(
        path,
        media_type=media_type,
        headers={
            "Cache-Control": f"private, max-age={signer.ttl_seconds}",
            "X-Content-Type-Options": "nosniff",
        },
    )
