"""Upload session routes: create, transfer content or presign its transfer, finalize, delete
(require the ``parse`` scope)."""

from __future__ import annotations

from datetime import datetime, timedelta
from tempfile import SpooledTemporaryFile
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from ..api_keys import ApiKey, Scope
from ..uploads import MAX_FILENAME_LENGTH, TRANSFER_TIME, Source, Upload, UploadService
from .auth import require_scope
from .errors import (
    AUTH_RESPONSES,
    UPLOAD_CONTENT_RESPONSES,
    UPLOAD_CREATE_RESPONSES,
    UPLOAD_DELETE_RESPONSES,
    UPLOAD_FINALIZE_RESPONSES,
    UPLOAD_PRESIGN_RESPONSES,
)
from .presigned import PresignedRequestOut, uncached

router = APIRouter(prefix="/v1/uploads", tags=["uploads"], responses=AUTH_RESPONSES)

_SPOOL_BYTES = 1 << 20
"""Request bytes held in memory before a transfer spills to a temporary file."""


def upload_service(request: Request) -> UploadService:
    service: UploadService = request.app.state.uploads
    return service


Uploads = Annotated[UploadService, Depends(upload_service)]
ParseKey = Annotated[ApiKey, require_scope(Scope.PARSE)]


class CreateUpload(BaseModel):
    size_bytes: int = Field(ge=1, description="The file's exact size.")
    sha256: str = Field(
        pattern=r"^[0-9a-fA-F]{64}$", description="The file's SHA-256, as 64 hexadecimal digits."
    )
    filename: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_FILENAME_LENGTH,
        pattern=r"^[^\x00-\x1f\x7f]+$",
        description="A label for the document. The file type comes from the content, not the name.",
    )


class UploadOut(BaseModel):
    """An open upload session."""

    id: str = Field(description="Upload ID, used to send the content and finalize.")
    size_bytes: int
    sha256: str
    filename: str | None
    created_at: datetime
    expires_at: datetime = Field(description="The upload must be finalized before this time.")

    @classmethod
    def of(cls, upload: Upload) -> UploadOut:
        return cls(
            id=upload.id,
            size_bytes=upload.size_bytes,
            sha256=upload.sha256,
            filename=upload.filename,
            created_at=upload.created_at,
            expires_at=upload.expires_at,
        )


class SourceOut(BaseModel):
    """A verified source document."""

    id: str = Field(description="Source ID, used to submit the document for parsing.")
    mime: str = Field(description="The file type identified from the content.")
    size_bytes: int
    sha256: str
    filename: str | None
    created_at: datetime
    expires_at: datetime = Field(
        description="When the document and its jobs are deleted. Parsing it does not extend this."
    )

    @classmethod
    def of(cls, source: Source) -> SourceOut:
        return cls(
            id=source.id,
            mime=source.mime,
            size_bytes=source.size_bytes,
            sha256=source.sha256,
            filename=source.filename,
            created_at=source.created_at,
            expires_at=source.expires_at,
        )


@router.post(
    "",
    status_code=201,
    responses=UPLOAD_CREATE_RESPONSES,
    summary="Create an upload session",
    description=(
        "Declares a file by its exact size and SHA-256. Next, send its bytes to"
        " `PUT /v1/uploads/{upload_id}/content`, or straight to storage with"
        " `POST /v1/uploads/{upload_id}/presigned-url`, then call"
        " `POST /v1/uploads/{upload_id}/finalize`. Requires `parse`."
    ),
)
def create_upload(body: CreateUpload, uploads: Uploads, key: ParseKey) -> UploadOut:
    return UploadOut.of(
        uploads.create(
            key, size_bytes=body.size_bytes, sha256=body.sha256, filename=body.filename
        )
    )


@router.put(
    "/{upload_id}/content",
    status_code=204,
    responses=UPLOAD_CONTENT_RESPONSES,
    summary="Send an upload's content",
    description=(
        "The request body is the file itself, not a form. Sending again replaces what was sent"
        " before. The content is checked when the upload is finalized. Requires `parse`."
    ),
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
            },
        }
    },
)
async def put_content(upload_id: str, request: Request, uploads: Uploads, key: ParseKey) -> None:
    upload = await run_in_threadpool(uploads.get_open, key, upload_id)
    size = 0
    with SpooledTemporaryFile(max_size=_SPOOL_BYTES) as received:
        async for chunk in request.stream():
            size += len(chunk)
            upload.check_received(size)
            await run_in_threadpool(received.write, chunk)
        await run_in_threadpool(uploads.store_content, key, upload_id, received)


@router.post(
    "/{upload_id}/presigned-url",
    responses=UPLOAD_PRESIGN_RESPONSES,
    summary="Get a URL for sending an upload's content straight to storage",
    description=(
        "Returns a request that stores the file without passing it through the API. Make it"
        " within two minutes, with the given headers and the file as the body. Then"
        " finalize the upload, which checks the content as usual; storage may already refuse"
        " content that is not what was declared."
        " Only available when the service uses S3-compatible storage. Requires `parse`."
    ),
)
def presign_content(
    upload_id: str, response: Response, uploads: Uploads, key: ParseKey
) -> PresignedRequestOut:
    return uncached(response, PresignedRequestOut.of(uploads.presign_content(key, upload_id)))


@router.post(
    "/{upload_id}/finalize",
    responses=UPLOAD_FINALIZE_RESPONSES,
    summary="Finalize an upload",
    description=(
        "Checks the content's size, SHA-256 and file type, then turns the upload into a source"
        " document. Pages are not decoded, so other damage is found when the document is parsed."
        " If a check fails, the upload stays open and the content can be sent again."
        " Finalizing a finalized upload returns the same source. Requires `parse`."
    ),
)
def finalize_upload(upload_id: str, uploads: Uploads, key: ParseKey) -> SourceOut:
    return SourceOut.of(uploads.finalize(key, upload_id))


@router.delete(
    "/{upload_id}",
    status_code=204,
    responses=UPLOAD_DELETE_RESPONSES,
    summary="Delete an unfinished upload",
    description=(
        "Deletes an upload that is not finalized, with whatever was sent for it, so that it no"
        " longer counts against the key's storage quota. Without this, it counts until it"
        " expires. If you asked for a presigned URL, it counts for another"
        f" {TRANSFER_TIME // timedelta(minutes=1)} minutes after that has expired, because a"
        " transfer could still be under way. Requires `parse`."
    ),
)
def delete_upload(upload_id: str, uploads: Uploads, key: ParseKey) -> None:
    uploads.delete(key, upload_id)
