"""The API's error envelope: ``{"error": {"code", "message", "details"?}}``."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect

from ..errors import (
    ApiKeyConflictError,
    ApiKeyNotFoundError,
    ArtifactNotFoundError,
    IdempotencyKeyReusedError,
    InputLimitError,
    InsufficientScopeError,
    InvalidApiKeyError,
    InvalidInputError,
    JobFinishedError,
    JobNotFoundError,
    LimitAboveMaximumError,
    OcrdError,
    PresigningUnavailableError,
    RateLimitedError,
    SourceInUseError,
    SourceNotFoundError,
    StorageQuotaError,
    TooManyJobsError,
    UnsupportedInputError,
    UploadConflictError,
    UploadNotFoundError,
    UploadVerificationError,
)
from ..telemetry import metrics
from ..telemetry.logs import bind


class ErrorDetail(BaseModel):
    loc: list[str | int] = Field(description="Where in the request the problem is.")
    message: str


class ErrorBody(BaseModel):
    code: str = Field(description="Stable machine-readable error code.")
    message: str = Field(description="What went wrong and how to fix it.")
    details: list[ErrorDetail] | None = Field(
        default=None, description="Per-field problems, for `invalid_request`."
    )


class ErrorResponse(BaseModel):
    error: ErrorBody


def _documented(description: str) -> dict[str, Any]:
    """OpenAPI documentation for one error response; name each code it can carry."""
    return {"model": ErrorResponse, "description": description}


Responses = dict[int | str, dict[str, Any]]
"""OpenAPI response documentation for a route, keyed by status code."""

_INVALID_REQUEST = "`invalid_request`: the request body or parameters are invalid."
_RATE_LIMITED = (
    "`rate_limited`: the key, or an address without a valid key, sent more requests than its rate"
    " allows; the `Retry-After` header says how many seconds to wait."
)

AUTH_RESPONSES: Responses = {
    401: _documented(
        "`invalid_api_key`: no API key, or an unrecognised one. `api_key_revoked`: the key is revoked."
    ),
    403: _documented("`insufficient_scope`: the key lacks the scope this operation requires."),
    422: _documented(_INVALID_REQUEST),
    429: _documented(_RATE_LIMITED),
}
"""What every route that requires a key can answer."""
KEY_NOT_FOUND: Responses = {404: _documented("`api_key_not_found`: no key has this ID.")}
KEY_CONFLICT: Responses = {
    409: _documented(
        "`cannot_rotate_revoked_key`: the key is revoked. `last_admin_key`: the operation"
        " would leave no active admin key."
    )
}
LIMIT_ABOVE_MAXIMUM: Responses = {
    422: _documented(
        "`limit_above_maximum`: a limit override is above the service's maximum."
        f" {_INVALID_REQUEST}"
    )
}

_UPLOAD_NOT_FOUND: Responses = {
    404: _documented(
        "`upload_not_found`: the key has no upload with this ID, or it expired: an upload must be"
        " finalized within 24 hours."
    )
}
_QUOTA_EXCEEDED = (
    "`storage_quota_exceeded`: the key's files on the server leave too little room in its storage"
    " quota."
)
UPLOAD_CREATE_RESPONSES: Responses = {
    409: _documented(_QUOTA_EXCEEDED),
    413: _documented(
        "`file_too_large`: the declared size is over the service's or the key's file size limit."
    ),
}
UPLOAD_CONTENT_RESPONSES: Responses = _UPLOAD_NOT_FOUND | {
    409: _documented("`upload_finalized`: the upload is finalized and accepts no more content."),
    422: _documented(
        "`upload_size_mismatch`: more bytes were sent than declared; nothing was stored."
        f" {_INVALID_REQUEST}"
    ),
}
_PRESIGNING_UNAVAILABLE = (
    "`presigning_unavailable`: the service's storage has no presigned URLs; use the `content`"
    " route instead."
)
UPLOAD_PRESIGN_RESPONSES: Responses = _UPLOAD_NOT_FOUND | {
    409: _documented(
        "`upload_finalized`: the upload is finalized and accepts no more content."
        f" {_PRESIGNING_UNAVAILABLE}"
    )
}
UPLOAD_FINALIZE_RESPONSES: Responses = _UPLOAD_NOT_FOUND | {
    409: _documented("`upload_content_missing`: no content has been sent yet."),
    413: _documented(
        "The content is a DOCX package over an expansion limit: `zip_too_many_entries`,"
        " `zip_too_large`, `zip_ratio_too_high` or `xml_part_too_large`."
    ),
    422: _documented(
        "`upload_size_mismatch`, `upload_checksum_mismatch`: the content is not what was"
        " declared; send it again. `unsupported_input`: not a PDF, TIFF, JPEG, PNG, DOC or DOCX"
        " file. `encrypted_input`: a password-protected DOC or DOCX. `invalid_input`: a corrupt"
        f" DOC or DOCX. {_INVALID_REQUEST}"
    ),
}
UPLOAD_DELETE_RESPONSES: Responses = _UPLOAD_NOT_FOUND | {
    409: _documented("`upload_finalized`: the upload is finalized, so it is a source now.")
}

_SOURCE_NOT_FOUND: Responses = {
    404: _documented(
        "`source_not_found`: the key has no source with this ID. It may have expired, or been"
        " deleted, for example with its last job."
    )
}
SOURCE_DELETE_RESPONSES: Responses = _SOURCE_NOT_FOUND | {
    409: _documented("`source_in_use`: the source has jobs. It is deleted with the last one.")
}

JOB_SUBMIT_RESPONSES: Responses = _SOURCE_NOT_FOUND | {
    409: _documented(
        f"{_QUOTA_EXCEEDED} `idempotency_key_reused`: the key has used this `Idempotency-Key` for"
        " a different submission."
    ),
    429: _documented(
        "`too_many_concurrent_jobs`: the key has as many unfinished jobs as it may have; try"
        f" again when one has finished. {_RATE_LIMITED}"
    ),
}
_JOB_NOT_FOUND = "`job_not_found`: the key has no job with this ID, or it expired."
JOB_NOT_FOUND: Responses = {404: _documented(_JOB_NOT_FOUND)}
JOB_CANCEL_RESPONSES: Responses = JOB_NOT_FOUND | {
    409: _documented("`job_finished`: the job ended before it could be cancelled.")
}
ARTIFACT_NOT_FOUND: Responses = {
    404: _documented(
        f"{_JOB_NOT_FOUND} `artifact_not_found`: the job has no artifact with this ID."
    )
}
ARTIFACT_PRESIGN_RESPONSES: Responses = ARTIFACT_NOT_FOUND | {
    409: _documented(_PRESIGNING_UNAVAILABLE)
}

_STATUS: tuple[tuple[type[OcrdError], int], ...] = (
    (InvalidApiKeyError, 401),
    (InsufficientScopeError, 403),
    (ApiKeyNotFoundError, 404),
    (UploadNotFoundError, 404),
    (SourceNotFoundError, 404),
    (JobNotFoundError, 404),
    (ArtifactNotFoundError, 404),
    (ApiKeyConflictError, 409),
    (UploadConflictError, 409),
    (SourceInUseError, 409),
    (JobFinishedError, 409),
    (IdempotencyKeyReusedError, 409),
    (StorageQuotaError, 409),
    (PresigningUnavailableError, 409),
    (InputLimitError, 413),
    (UploadVerificationError, 422),
    (UnsupportedInputError, 422),
    (InvalidInputError, 422),
    (LimitAboveMaximumError, 422),
    (TooManyJobsError, 429),
)
_HTTP_CODES = {404: "not_found", 405: "method_not_allowed"}


def error_response(
    status: int,
    code: str,
    message: str,
    *,
    details: list[dict[str, object]] | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    """An error envelope, whose code also goes in the log line of the request being answered."""
    bind(error_code=code)
    body: dict[str, object] = {"code": code, "message": message}
    if details is not None:
        body["details"] = details
    return JSONResponse({"error": body}, status_code=status, headers=headers)


def rate_limited_response(exc: RateLimitedError) -> JSONResponse:
    """The refusal of a request over its rate, which is made before the error handlers apply."""
    return error_response(429, exc.code, str(exc), headers={"Retry-After": str(exc.retry_after)})


def unexpected_error_response(request_id: str) -> JSONResponse:
    """The answer to a request that failed with an error no handler knows."""
    message = (
        "The service could not answer because of an unexpected error. Give the operator this"
        f" request ID: {request_id}."
    )
    return error_response(500, "internal_error", message)


def install_error_handlers(app: FastAPI) -> None:
    """Render client errors in the error envelope. Other errors stay 500s."""

    @app.exception_handler(OcrdError)
    async def ocrd_error(request: Request, exc: OcrdError) -> JSONResponse:
        status = next((code for kind, code in _STATUS if isinstance(exc, kind)), None)
        if status is None:
            raise exc  # not a client error; the server's 500 handling applies
        metrics.limit_rejection(exc.code)
        headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
        return error_response(status, exc.code, str(exc), headers=headers)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = _HTTP_CODES.get(exc.status_code, "http_error")
        return error_response(exc.status_code, code, str(exc.detail), headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        details: list[dict[str, object]] = [
            {"loc": list(error["loc"]), "message": error["msg"]} for error in exc.errors()
        ]
        return error_response(422, "invalid_request", "The request is invalid.", details=details)

    @app.exception_handler(ClientDisconnect)
    async def client_disconnected(request: Request, exc: ClientDisconnect) -> JSONResponse:
        # Nobody receives this; it keeps a dropped upload from being logged as a server error.
        return error_response(400, "client_disconnected", "The connection closed mid-request.")
