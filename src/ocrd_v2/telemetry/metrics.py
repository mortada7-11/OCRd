"""The service's Prometheus metrics: every name and label, and the functions that record them.

Labels hold only values from short, fixed lists. An ID, a key prefix or anything a client chose
would create a new time series for each value; the logs have those.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from enum import StrEnum

from opentelemetry import trace
from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    Info,
    ProcessCollector,
    disable_created_metrics,
)
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.openmetrics.exposition import CONTENT_TYPE_LATEST, generate_latest
from prometheus_client.registry import Collector

from .. import __version__
from ..canonical import CanonicalDocument
from ..errors import SERVICE_FAULTS
from ..office_containers import OFFICE_FORMATS

CONTENT_TYPE = CONTENT_TYPE_LATEST

disable_created_metrics()  # they would double the number of series

REGISTRY = CollectorRegistry()
"""Everything that this process counts."""

_REQUEST_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60)
_WORK_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600, 1800, 3600)
_JOB_BUCKETS = (1, 2.5, 5, 10, 30, 60, 120, 300, 600, 1800, 3600, 7200, 21600, 86400)


class GcKind(StrEnum):
    """What retention and garbage collection delete."""

    UPLOAD = "upload"
    """An upload that was never finalized."""
    SOURCE = "source"
    JOB = "job"
    ARTIFACT = "artifact"
    FILE = "file"
    """A stored file that nothing owned any more."""


class StageOutcome(StrEnum):
    """How a worker's attempt at a stage ended."""

    COMPLETED = "completed"
    FAILED = "failed"
    """The job failed."""
    RETRIED = "retried"
    """An unexpected error; the stage is tried again."""
    WAITING = "waiting"
    """The engine or LibreOffice went down; the stage is tried again once it is back."""
    HANDED_BACK = "handed_back"
    """The worker was stopped."""
    CANCELLED = "cancelled"
    """The job was cancelled or deleted, or it expired."""
    LOST = "lost"
    """Another worker took over."""


class CacheOutcome(StrEnum):
    """Whether a new job could reuse the result of an earlier one."""

    HIT = "hit"
    MISS = "miss"


class ToolOutcome(StrEnum):
    """How a call of an MCP tool ended."""

    OK = "ok"
    INVALID_ARGUMENTS = "invalid_arguments"
    """The MCP server refused the call itself, also because there is no such tool."""
    REFUSED = "refused"
    """The API refused it, for example because of the key's scopes or limits."""
    API_FAILED = "api_failed"
    """The API failed, or could not be reached."""
    INTERNAL_ERROR = "internal_error"
    """The MCP server failed."""
    CANCELLED = "cancelled"
    """The client went away, or the server was stopped."""


UNKNOWN_TOOL = "unknown"
"""The tool of calls that name one that does not exist: clients can send any name."""


# --- HTTP ---

_http_requests = Counter(
    "ocrd_http_requests",
    "HTTP requests answered, by status code, or aborted if an error cut the answer off. Health"
    " probes and scrapes are not counted.",
    ["method", "route", "status"],
    registry=REGISTRY,
)
_http_duration = Histogram(
    "ocrd_http_request_duration_seconds",
    "Time to answer an HTTP request, including sending the body.",
    ["method", "route"],
    buckets=_REQUEST_BUCKETS,
    registry=REGISTRY,
)

# --- MCP ---

_tool_duration = Histogram(
    "ocrd_mcp_tool_call_duration_seconds",
    "Time the MCP server took for a tool call, with its requests to the API, by outcome.",
    ["tool", "outcome"],
    buckets=_REQUEST_BUCKETS,
    registry=REGISTRY,
)

# --- jobs ---

_jobs_submitted = Counter("ocrd_jobs_submitted", "Jobs accepted.", registry=REGISTRY)
_jobs_finished = Counter(
    "ocrd_jobs_finished",
    "Jobs finished, by final status, or deleted or expired before they had one.",
    ["status"],
    registry=REGISTRY,
)
_result_cache = Counter(
    "ocrd_result_cache",
    "New jobs that reused the result of an identical one (hit), or had to be run (miss).",
    ["outcome"],
    registry=REGISTRY,
)
_job_failures = Counter(
    "ocrd_job_failures",
    "Failed jobs, by the stage they failed in, whose fault it is (service or document) and the"
    " error code.",
    ["stage", "fault", "reason"],
    registry=REGISTRY,
)
_output_failures = Counter(
    "ocrd_output_failures",
    "Outputs that were given up, whether or not their job failed too, by whose fault it is"
    " (service or document) and the error code.",
    ["output", "fault", "reason"],
    registry=REGISTRY,
)
_job_duration = Histogram(
    "ocrd_job_duration_seconds",
    "Time from a job's submission to its end.",
    ["status"],
    buckets=_JOB_BUCKETS,
    registry=REGISTRY,
)
_queue_wait = Histogram(
    "ocrd_queue_wait_seconds",
    "Time a job waited for a worker to start a stage. Later attempts are not counted.",
    ["stage"],
    buckets=_JOB_BUCKETS,
    registry=REGISTRY,
)
_stage_duration = Histogram(
    "ocrd_stage_duration_seconds",
    "Time a worker spent on one attempt at a stage.",
    ["stage", "outcome"],
    buckets=_WORK_BUCKETS,
    registry=REGISTRY,
)
_stages_running = Gauge(
    "ocrd_stages_running",
    "Stages that a worker is running now.",
    ["stage"],
    registry=REGISTRY,
)

# --- documents ---

_pages = Counter(
    "ocrd_pages_processed",
    "Pages of parsed documents, by file type, language and how they were read (ocr, native,"
    " blank or failed).",
    ["mime", "language", "outcome"],
    registry=REGISTRY,
)
_page_duration = Histogram(
    "ocrd_page_ocr_duration_seconds",
    "Time the engine took for one page: ok, or the error code.",
    ["engine", "outcome"],
    buckets=_WORK_BUCKETS,
    registry=REGISTRY,
)
_conversion_duration = Histogram(
    "ocrd_office_conversion_duration_seconds",
    "Time LibreOffice took to convert a Word document: ok, or the error code.",
    ["outcome"],
    buckets=_WORK_BUCKETS,
    registry=REGISTRY,
)
_export_duration = Histogram(
    "ocrd_export_duration_seconds",
    "Time to produce one output, without storing it: ok, or the error code.",
    ["output", "outcome"],
    buckets=_WORK_BUCKETS,
    registry=REGISTRY,
)

# --- storage, limits, webhooks, retention, dependencies ---

_storage_duration = Histogram(
    "ocrd_storage_operation_duration_seconds",
    "Time a storage operation took. A get ends when the object is opened, not when it is read.",
    ["operation", "backend"],
    buckets=_REQUEST_BUCKETS,
    registry=REGISTRY,
)
_storage_errors = Counter(
    "ocrd_storage_errors",
    "Storage operations that failed, including gets whose object could not be read to the end. A"
    " missing object is not a failure.",
    ["operation", "backend"],
    registry=REGISTRY,
)
_limit_rejections = Counter(
    "ocrd_limit_rejections",
    "Requests and documents refused at a limit, by error code, from clients with a valid key or"
    " anonymous ones.",
    ["limit", "caller"],
    registry=REGISTRY,
)
_webhook_attempts = Counter(
    "ocrd_webhook_attempts",
    "Attempts to deliver a webhook: delivered, or why not.",
    ["outcome"],
    registry=REGISTRY,
)
_webhook_deliveries = Counter(
    "ocrd_webhook_deliveries",
    "Webhooks that need no more attempts, by final status.",
    ["status"],
    registry=REGISTRY,
)
_gc_deleted = Counter(
    "ocrd_gc_deleted",
    "Things deleted because they expired, on request, or because nothing owned them.",
    ["kind"],
    registry=REGISTRY,
)
_gc_failures = Counter(
    "ocrd_gc_failures",
    "Attempts to delete something that failed. Each is repeated by a later garbage collection.",
    ["kind"],
    registry=REGISTRY,
)
_dependency_up = Gauge(
    "ocrd_dependency_up",
    "Whether a dependency was available when readiness was last checked.",
    ["dependency"],
    registry=REGISTRY,
)
Info("ocrd_build", "The running version of OCRd.", registry=REGISTRY).info(
    {"version": __version__}
)
ProcessCollector(registry=REGISTRY)

_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
_MIMES = frozenset({"application/pdf", "image/tiff", "image/jpeg", "image/png", *OFFICE_FORMATS})
_LANGUAGES = frozenset({"ara", "eng", "fra"})
_KEY_LIMITS = (
    "rate_limited",
    "too_many_concurrent_jobs",
    "storage_quota_exceeded",
    "file_too_large",
    "too_many_pages",
)
_SERVICE_FAULTS = frozenset({"internal_error", *(error.code for error in SERVICE_FAULTS)})

# Series that exist from the start, so that a rate sees the first event and a dashboard shows 0.
_jobs_submitted.inc(0)
for _status in ("completed", "partially_completed", "failed", "cancelled", "deleted", "expired"):
    _jobs_finished.labels(_status)
for _outcome in CacheOutcome:
    _result_cache.labels(_outcome.value)
for _limit in _KEY_LIMITS:
    _limit_rejections.labels(_limit, "key")
_limit_rejections.labels("rate_limited", "anonymous")
for _status in ("delivered", "failed"):
    _webhook_deliveries.labels(_status)
for _kind in GcKind:
    _gc_deleted.labels(_kind.value)
    _gc_failures.labels(_kind.value)


ABORTED = "aborted"
"""The status of an answer that an error cut off, which the client got only a part of."""


def http_method(method: str) -> str:
    """``method``, or ``other``: clients can send any word."""
    return method if method in _METHODS else "other"


def http_request(method: str, route: str, status: str, seconds: float) -> None:
    _http_requests.labels(method, route, status).inc(exemplar=_exemplar())
    _http_duration.labels(method, route).observe(seconds, _exemplar())


def tool_offered(tool: str) -> None:
    """Report an MCP tool, as 0 before its first call."""
    _tool_duration.labels(tool, ToolOutcome.OK.value)


def tool_called(tool: str, outcome: ToolOutcome, seconds: float) -> None:
    """Count and time a call of ``tool``, which must exist or be :data:`UNKNOWN_TOOL`."""
    _tool_duration.labels(tool, outcome.value).observe(seconds, _exemplar())


def job_submitted() -> None:
    _jobs_submitted.inc(exemplar=_exemplar())


def result_looked_up(outcome: CacheOutcome) -> None:
    _result_cache.labels(outcome.value).inc(exemplar=_exemplar())


def job_finished(status: str, created_at: datetime, finished_at: datetime) -> None:
    """Count a job that reached its final ``status``.

    Whoever finishes a job calls this once it is committed. A job that is deleted, or that
    expires, before it has a final status is counted as ``deleted`` or ``expired``.
    """
    _jobs_finished.labels(status).inc(exemplar=_exemplar())
    seconds = max(0.0, (finished_at - created_at).total_seconds())
    _job_duration.labels(status).observe(seconds, _exemplar())


def job_failed(stage: str, code: str) -> None:
    """Count why a job failed, besides :func:`job_finished`."""
    _job_failures.labels(stage, _fault(code), code).inc(exemplar=_exemplar())


def output_failed(output: str, code: str) -> None:
    """Count why an output was given up. Its job goes on with the others."""
    _output_failures.labels(output, _fault(code), code).inc(exemplar=_exemplar())


def _fault(code: str) -> str:
    return "service" if code in _SERVICE_FAULTS else "document"


def queue_wait(stage: str, seconds: float) -> None:
    _queue_wait.labels(stage).observe(max(0.0, seconds), _exemplar())


def worker_started(stages: Iterable[str]) -> None:
    """Report the ``stages`` that this process runs, as 0 before the first of them ends."""
    for stage in stages:
        _stage_duration.labels(stage, StageOutcome.COMPLETED.value)
        _stages_running.labels(stage)


@contextmanager
def stage_running(stage: str) -> Iterator[None]:
    """Count a stage as running while the block runs."""
    with _stages_running.labels(stage).track_inprogress():
        yield


def stage_attempt(stage: str, outcome: StageOutcome, seconds: float) -> None:
    _stage_duration.labels(stage, outcome.value).observe(seconds, _exemplar())


def pages_processed(document: CanonicalDocument, outcomes: Iterable[str]) -> None:
    """Count the pages of ``document``, whose ``outcomes`` are in page order."""
    mime = document.source.mime if document.source.mime in _MIMES else "other"
    for page, outcome in zip(document.pages, outcomes, strict=True):
        _pages.labels(mime, _language(page.languages), outcome).inc()


def page_read(engine: str, outcome: str, seconds: float) -> None:
    _page_duration.labels(engine, outcome).observe(seconds, _exemplar())


def office_conversion(outcome: str, seconds: float) -> None:
    _conversion_duration.labels(outcome).observe(seconds, _exemplar())


def output_exported(output: str, outcome: str, seconds: float) -> None:
    _export_duration.labels(output, outcome).observe(seconds, _exemplar())


def storage_operation(operation: str, backend: str, seconds: float, *, failed: bool) -> None:
    _storage_duration.labels(operation, backend).observe(seconds, _exemplar())
    if failed:
        storage_failed(operation, backend)


def storage_failed(operation: str, backend: str) -> None:
    _storage_errors.labels(operation, backend).inc(exemplar=_exemplar())


def limit_rejection(code: str, *, anonymous: bool = False) -> None:
    """Count a refusal if ``code`` is that of one of the limits of an API key."""
    if code in _KEY_LIMITS:
        caller = "anonymous" if anonymous else "key"
        _limit_rejections.labels(code, caller).inc(exemplar=_exemplar())


def webhook_attempt(outcome: str) -> None:
    _webhook_attempts.labels(outcome).inc(exemplar=_exemplar())


def webhook_settled(status: str) -> None:
    _webhook_deliveries.labels(status).inc(exemplar=_exemplar())


def gc_deleted(kind: GcKind, count: int = 1) -> None:
    _gc_deleted.labels(kind.value).inc(count)


def gc_failed(kind: GcKind, count: int = 1) -> None:
    _gc_failures.labels(kind.value).inc(count)


def gc_succeeded(at: datetime) -> None:
    """Record that a garbage collection deleted everything that it should."""
    _last_collection.at = at


def dependency_checked(dependency: str, available: bool) -> None:
    _dependency_up.labels(dependency).set(available)


class _LastCollectionCollector(Collector):
    """Reports the last successful garbage collection, once this process has made one.

    Other processes must not report 0: that would look like a collection in 1970.
    """

    at: datetime | None = None

    def collect(self) -> Iterable[GaugeMetricFamily]:
        if self.at is not None:
            yield GaugeMetricFamily(
                "ocrd_gc_last_success_timestamp_seconds",
                "When this process last collected garbage without a failure.",
                value=self.at.timestamp(),
            )


_last_collection = _LastCollectionCollector()
REGISTRY.register(_last_collection)


class QueueDepthCollector(Collector):
    """Reports how many jobs wait for each stage, asked at every scrape.

    Only the API has it: the queue is shared, so workers would repeat the same numbers.
    """

    def __init__(self, depths: Callable[[], Mapping[str, int]]) -> None:
        self._depths = depths

    def describe(self) -> Iterable[GaugeMetricFamily]:
        return ()  # so that registering it does not ask the queue

    def collect(self) -> Iterable[GaugeMetricFamily]:
        family = GaugeMetricFamily(
            "ocrd_queue_depth",
            "Jobs waiting for a worker, by stage, and cancelled ones that no worker came to yet.",
            labels=["stage"],
        )
        try:
            for stage, depth in self._depths().items():
                family.add_metric([stage], depth)
        except Exception:
            return  # unknown, which is not zero; readiness reports the outage
        yield family


def exposition(registry: Collector = REGISTRY) -> bytes:
    """The metrics in the OpenMetrics text format, the only one that has exemplars."""
    return generate_latest(registry)


def _language(languages: list[str]) -> str:
    if not languages:
        return "unknown"
    if len(languages) > 1:
        return "mixed"
    return languages[0] if languages[0] in _LANGUAGES else "other"


def _exemplar() -> dict[str, str] | None:
    """The current trace, if it is sampled and so can be looked up."""
    context = trace.get_current_span().get_span_context()
    if not (context.is_valid and context.trace_flags.sampled):
        return None
    return {"trace_id": f"{context.trace_id:032x}", "span_id": f"{context.span_id:016x}"}
