"""The names of spans, their attributes and log fields; ``metrics`` has those of metrics.

Dashboards, alerts and saved queries use them, so renaming one breaks an operator's setup.
``observability/telemetry.md`` documents them all.
"""

from __future__ import annotations

from enum import StrEnum

REQUEST_ID_HEADER = "X-Request-ID"
"""The response header with the ID of the request."""


class Span(StrEnum):
    """Span names. HTTP requests are the exception: theirs is the method and the route."""

    API_REQUEST = "api.request"
    """One request of the web UI or the MCP server to the API, until the answer begins."""
    TOOL_CALL = "tool.call"
    """One call of an MCP tool; ``ocrd.tool`` says which."""
    UPLOAD_CREATE = "upload.create"
    UPLOAD_STORE = "upload.store"
    UPLOAD_FINALIZE = "upload.finalize"
    JOB_SUBMIT = "job.submit"
    """The parent of everything below up to ``webhook.attempt``, in whatever process it runs."""
    JOB_QUEUE = "job.queue"
    """From when a job was queued for a stage until a worker took it."""
    JOB_INGEST = "job.ingest"
    JOB_PARSE = "job.parse"
    JOB_EXPORT = "job.export"
    OFFICE_CONVERT = "office.convert"
    """Converting a Word document to PDF with LibreOffice."""
    OCR_PAGE = "ocr.page"
    """One call of the engine port: layout and OCR of one page."""
    DOCUMENT_EXPORT = "document.export"
    """Producing one output; ``ocrd.output`` says which."""
    WEBHOOK_ATTEMPT = "webhook.attempt"
    RETENTION_COLLECT = "retention.collect"
    """One garbage collection. It belongs to no request and no job."""
    STORAGE_PUT = "storage.put"
    STORAGE_GET = "storage.get"
    """Until the object is opened, without reading it."""
    STORAGE_SIZE = "storage.size"
    STORAGE_EXISTS = "storage.exists"
    STORAGE_DELETE = "storage.delete"
    STORAGE_SWEEP = "storage.sweep"
    """Listing the objects under a prefix and deleting the old ones."""


class Attribute(StrEnum):
    """Span attributes. The HTTP ones and ``error.type`` are OpenTelemetry's own."""

    HTTP_METHOD = "http.request.method"
    HTTP_ROUTE = "http.route"
    HTTP_STATUS = "http.response.status_code"
    ERROR_TYPE = "error.type"
    """The error code of an expected error, or the class of any other."""
    REQUEST_ID = "ocrd.request_id"
    KEY_PREFIX = "ocrd.key_prefix"
    JOB_ID = "ocrd.job_id"
    STAGE = "ocrd.stage"
    ATTEMPT = "ocrd.attempt"
    OUTCOME = "ocrd.outcome"
    ENGINE = "ocrd.engine"
    PAGE = "ocrd.page"
    """1-based, as in the API."""
    MIME = "ocrd.mime"
    OUTPUT = "ocrd.output"
    STORAGE_BACKEND = "ocrd.storage.backend"
    TOOL = "ocrd.tool"


class LogField(StrEnum):
    """The keys of a log line. Fields that do not apply to a line are left out."""

    TIMESTAMP = "timestamp"
    LEVEL = "level"
    LOGGER = "logger"
    MESSAGE = "message"
    SERVICE = "service"
    VERSION = "version"
    ENV = "env"
    TRACE_ID = "trace_id"
    SPAN_ID = "span_id"
    EXCEPTION = "exception"
    SOURCE = "source"
    """Where in another library's code a message comes from that is withheld."""

    REQUEST_ID = "request_id"
    KEY_PREFIX = "key_prefix"
    """The key that sent the request or owns the job."""
    JOB_ID = "job_id"
    STAGE = "stage"
    ENGINE = "engine"

    METHOD = "method"
    ROUTE = "route"
    STATUS = "status"
    DURATION_MS = "duration_ms"
    ERROR_CODE = "error_code"
    SCOPE = "scope"
    """The scope that a refused request needed."""
    TARGET_KEY_ID = "target_key_id"
    TARGET_KEY_PREFIX = "target_key_prefix"
    """The key that was managed, or that a refused token claims to be."""
    SCOPES = "scopes"
    CHANGED = "changed"
    DELIVERY_ID = "delivery_id"
    ATTEMPT = "attempt"
    DEPENDENCY = "dependency"
    TOOL = "tool"
    OUTCOME = "outcome"
    """How the call of an MCP tool ended."""


CONTEXT_FIELDS = frozenset(LogField) - {
    LogField.TIMESTAMP,
    LogField.LEVEL,
    LogField.LOGGER,
    LogField.MESSAGE,
    LogField.SERVICE,
    LogField.VERSION,
    LogField.ENV,
    LogField.TRACE_ID,
    LogField.SPAN_ID,
    LogField.EXCEPTION,
    LogField.SOURCE,
}
"""The fields that code sets, with ``logs.bound`` or the ``extra`` of one message."""
