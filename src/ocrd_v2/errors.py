"""Domain errors surfaced by the local CLI/library.

Each :class:`OcrdError` carries a stable machine-readable ``code`` for API responses and metrics.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

InputLimitCode = Literal[
    "file_too_large",
    "too_many_pages",
    "page_too_large",
    "ingest_timeout",
    "zip_too_many_entries",
    "zip_too_large",
    "zip_ratio_too_high",
    "xml_part_too_large",
    "converted_pdf_too_large",
]
"""Which ingestion limit an :class:`InputLimitError` reports."""

ApiKeyConflictCode = Literal["cannot_rotate_revoked_key", "last_admin_key"]
"""Why an :class:`ApiKeyConflictError` refused a key management operation."""

UploadConflictCode = Literal["upload_content_missing", "upload_finalized"]
"""Why an :class:`UploadConflictError` refused an upload operation."""

UploadVerificationCode = Literal["upload_size_mismatch", "upload_checksum_mismatch"]
"""How an upload's content differs from its declaration, in an :class:`UploadVerificationError`."""


class OcrdError(Exception):
    """Base class for expected OCRd errors."""

    code: str = "ocrd_error"


class ServiceFailedError(Exception):
    """An error, which the service has already logged, ended it.

    A signal from ``telemetry`` to the CLI, so it has no code. It is defined here because the CLI
    catches it without the packages of telemetry.
    """


class ConfigurationError(OcrdError):
    """A setting is invalid (an operator problem, not a bad document)."""

    code = "configuration_error"


class UnsupportedInputError(OcrdError):
    """Input content is not a supported media type."""

    code = "unsupported_input"


class EncryptedInputError(UnsupportedInputError):
    """Input is password-protected or encrypted; decryption is not supported."""

    code = "encrypted_input"


class InvalidInputError(OcrdError):
    """Input matches a supported type by magic bytes but is corrupt or cannot be decoded."""

    code = "invalid_input"


class InputLimitError(OcrdError):
    """Input exceeds an ingestion limit; it was rejected before the work the limit guards."""

    def __init__(self, code: InputLimitCode, message: str) -> None:
        super().__init__(message)
        self.code: InputLimitCode = code


class OfficeConversionError(OcrdError):
    """LibreOffice could not convert this Office document to PDF."""

    code = "office_conversion_failed"


class OfficeConversionTimeoutError(OfficeConversionError):
    """Office document conversion exceeded its time limit and was stopped."""

    code = "office_conversion_timeout"


class OfficeConverterUnavailableError(OcrdError):
    """LibreOffice or its sandbox is missing, too old, misconfigured, or cannot start (an operator problem)."""

    code = "office_converter_unavailable"


class EngineContractError(OcrdError):
    """An engine adapter violated the engine port contract."""

    code = "engine_contract_violation"


class EngineUnavailableError(OcrdError):
    """The configured engine could not initialize or run inference."""

    code = "engine_unavailable"


class UnexpectedEngineError(OcrdError):
    """The engine raised something it should not have while reading a page."""

    code = "internal_error"


class ExportError(OcrdError):
    """An exporter cannot produce its artifact from the inputs it was given."""

    code = "export_failed"


class PdfRendererUnavailableError(ExportError):
    """WeasyPrint or one of its native libraries, such as Pango, is missing or cannot be loaded."""

    code = "pdf_renderer_unavailable"


class ObjectNotFoundError(OcrdError):
    """Object storage holds nothing under the requested key."""

    code = "object_not_found"


class PresigningUnavailableError(OcrdError):
    """The configured storage cannot issue presigned URLs."""

    code = "presigning_unavailable"


class InvalidApiKeyError(OcrdError):
    """The request carries no API key token, or one that does not match any key."""

    code = "invalid_api_key"

    def __init__(
        self, message: str, *, prefix: str | None = None, key_id: str | None = None
    ) -> None:
        super().__init__(message)
        self.prefix = prefix
        """The prefix of a well-formed token. Whoever sent it need not hold that key."""
        self.key_id = key_id
        """The key with that prefix, if there is one."""


class RevokedApiKeyError(InvalidApiKeyError):
    """The request's token matches a revoked key, which cannot authenticate."""

    code = "api_key_revoked"


class InsufficientScopeError(OcrdError):
    """The API key is valid but lacks the scope the operation requires."""

    code = "insufficient_scope"


class ApiKeyNotFoundError(OcrdError):
    """No API key has the requested ID."""

    code = "api_key_not_found"


class ApiKeyConflictError(OcrdError):
    """A key management operation conflicts with the key's current state."""

    def __init__(self, code: ApiKeyConflictCode, message: str) -> None:
        super().__init__(message)
        self.code: ApiKeyConflictCode = code


class LimitAboveMaximumError(OcrdError):
    """A per-key limit override is above the maximum the operator set."""

    code = "limit_above_maximum"


class RateLimitedError(OcrdError):
    """An API key, or a client without one, has sent more requests than its rate allows."""

    code = "rate_limited"

    def __init__(self, message: str, *, retry_after: int) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        """Seconds until the next request is allowed."""


class TooManyJobsError(OcrdError):
    """The API key has as many unfinished jobs as it may have."""

    code = "too_many_concurrent_jobs"


class StorageQuotaError(OcrdError):
    """The API key's files on the server would take up more than its quota."""

    code = "storage_quota_exceeded"


class UploadNotFoundError(OcrdError):
    """The caller has no upload session with the requested ID, or it expired."""

    code = "upload_not_found"


class UploadConflictError(OcrdError):
    """An upload operation conflicts with the upload session's current state."""

    def __init__(self, code: UploadConflictCode, message: str) -> None:
        super().__init__(message)
        self.code: UploadConflictCode = code


class UploadVerificationError(OcrdError):
    """The content sent for an upload is not the content the client declared."""

    def __init__(self, code: UploadVerificationCode, message: str) -> None:
        super().__init__(message)
        self.code: UploadVerificationCode = code


class SourceNotFoundError(OcrdError):
    """The caller has no source document with the requested ID."""

    code = "source_not_found"


class SourceInUseError(OcrdError):
    """The source has jobs, so it cannot be deleted without them."""

    code = "source_in_use"


class IdempotencyKeyReusedError(OcrdError):
    """The API key has used the idempotency key for a different submission."""

    code = "idempotency_key_reused"


class JobNotFoundError(OcrdError):
    """The caller has no job with the requested ID."""

    code = "job_not_found"


class JobFinishedError(OcrdError):
    """The job has already finished, so it cannot be cancelled."""

    code = "job_finished"


class ArtifactNotFoundError(OcrdError):
    """The job has no artifact with the requested ID."""

    code = "artifact_not_found"


class QueueUnavailableError(OcrdError):
    """The job queue cannot be reached (an operator problem)."""

    code = "queue_unavailable"


SERVICE_FAULTS: Mapping[type[OcrdError], str] = {
    EngineUnavailableError: "The OCR engine is unavailable or failed.",
    EngineContractError: "The OCR engine returned an invalid result.",
    OfficeConverterUnavailableError: "Word documents cannot be converted at the moment.",
    PdfRendererUnavailableError: "Reflowed PDFs cannot be made at the moment.",
    ConfigurationError: "The service is not set up correctly.",
}
"""Errors that say nothing about the document, and what clients get to read about them. Their own
messages are for the operator, and can hold paths and settings."""
