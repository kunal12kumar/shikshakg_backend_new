"""Signed, short-lived file URLs (question images): `/api/v1/files/{token}`. The token names the
file and expires; there is no other way to reach stored files without staff credentials.

With S3 storage new links point straight at S3, so this route is only reached by a link minted
by an older release or by a client that kept a local-style path; it then redirects to a fresh
presigned S3 URL instead of carrying the bytes."""

import mimetypes

from fastapi import APIRouter
from fastapi.responses import FileResponse, RedirectResponse
from starlette.requests import Request

from app.core.errors import NotFoundError
from app.platform.storage import (
    FileUrlSigner,
    InvalidFileTokenError,
    InvalidKeyError,
    LocalObjectStorage,
    ObjectNotFoundError,
    ObjectStorage,
)

router = APIRouter(tags=["files"])

_REDIRECT_TTL_SECONDS = 300


@router.get("/files/{token}", response_model=None)
async def signed_file(request: Request, token: str) -> FileResponse | RedirectResponse:
    signer: FileUrlSigner = request.app.state.file_signer
    storage: ObjectStorage = request.app.state.storage
    try:
        key = signer.verify(token)
        if isinstance(storage, LocalObjectStorage):
            path = storage.path_for(key)
        else:
            direct = storage.presigned_url(key, ttl_seconds=_REDIRECT_TTL_SECONDS)
            if direct is None:
                raise ObjectNotFoundError(key)
            return RedirectResponse(
                direct, status_code=302, headers={"Cache-Control": "private, no-store"}
            )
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
