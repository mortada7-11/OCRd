"""Jobs and artifacts as the database records them: their tables, and the types of their rows.

What can be done with them is elsewhere: ``ocrd_v2.jobs`` serves clients, ``ocrd_v2.job_claims``
the workers, ``ocrd_v2.result_reuse`` shares results, and ``ocrd_v2.retention`` deletes.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    Float,
    ForeignKey,
    Index,
    Integer,
    Row,
    Select,
    String,
    Table,
    false,
    select,
    text,
)

from .artifacts import ArtifactKind
from .database import UtcDateTime, metadata
from .job_queue import Stage
from .storage import artifact_key
from .telemetry.health import Dependency
from .uploads import sources_table

MAX_WEBHOOK_URL_LENGTH = 2000
MAX_IDEMPOTENCY_KEY_LENGTH = 255
_WEBHOOK_SECRET = re.compile(r"whsec_([A-Za-z0-9+/]+={0,2})")
_WEBHOOK_KEY_BYTES = range(24, 65)
"""The key sizes that the Standard Webhooks specification allows."""


class JobStatus(StrEnum):
    """Where a job is. All but the first two are final."""

    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    PARTIALLY_COMPLETED = "partially_completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


jobs_table = Table(
    "jobs",
    metadata,
    Column("id", String(40), primary_key=True),
    Column("key_id", String(32), ForeignKey("api_keys.id"), nullable=False),
    Column("source_id", String(40), ForeignKey("sources.id"), nullable=False, index=True),
    Column("outputs", JSON(), nullable=False),
    Column("language_hints", JSON(), nullable=False),
    Column("pdfa", Boolean(), server_default=false(), nullable=False),
    # Chosen by the client. Not unique: it can be used again once its job has expired.
    Column("idempotency_key", String(MAX_IDEMPOTENCY_KEY_LENGTH), nullable=True),
    # The page limit of the key that submitted the job; null in jobs from before key limits.
    Column("max_pages", BigInteger(), nullable=True),
    Column("webhook_url", String(MAX_WEBHOOK_URL_LENGTH), nullable=True),
    # Erased once the webhook is delivered or given up, or the job is deleted.
    Column("webhook_secret", String(100), nullable=True),
    # The span that submitted the job, as a W3C traceparent, for the workers to continue.
    Column("traceparent", String(55), nullable=True),
    Column("status", String(20), nullable=False),
    Column("stage", String(10), nullable=False),
    Column("pages_total", Integer(), nullable=True),
    Column("pages_done", Integer(), nullable=False),
    Column("error", JSON(none_as_null=True), nullable=True),
    Column("warnings", JSON(), nullable=False),
    Column("page_reports", JSON(), nullable=False),
    # The outputs that are exported so far, and those that could not be.
    Column("exported_outputs", JSON(), nullable=False),
    Column("failed_outputs", JSON(), nullable=False),
    # Identifies the document and options, and what turned them into the result: completed jobs
    # with the same two have the same result. The version is null until the job is parsed, and
    # stays so if several releases had a part in it.
    Column("reuse_key", String(64), nullable=True, index=True),
    Column("pipeline_version", String(200), nullable=True),
    Column("ingest_release", String(50), nullable=True),
    # Which attempt's work objects the next stages use. Once a job has ended and its work objects
    # are deleted, these two and `attempts` are cleared.
    Column("pages_attempt", Integer(), nullable=True),
    Column("document_attempt", Integer(), nullable=True),
    # Which worker holds the current stage, until when, and how often it was started.
    Column("claim_token", String(32), nullable=True),
    Column("claim_expires_at", UtcDateTime(), nullable=True),
    Column("attempts", Integer(), nullable=False),
    Column("queued_at", UtcDateTime(), nullable=False),
    # What went down while the stage ran, if the job waits for it since `queued_at`; when a
    # worker last saw that it is down; and for how long workers saw that, in all such waits.
    Column("waiting_for", String(20), nullable=True),
    Column("outage_seen_at", UtcDateTime(), nullable=True),
    Column("waited_seconds", Float(), server_default=text("0"), nullable=False),
    # How often the engine went down while it read this document.
    Column("engine_losses", Integer(), server_default=text("0"), nullable=False),
    Column("created_at", UtcDateTime(), nullable=False),
    Column("started_at", UtcDateTime(), nullable=True),
    Column("finished_at", UtcDateTime(), nullable=True),
    Column("expires_at", UtcDateTime(), nullable=False, index=True),
    Index("ix_jobs_key_id_created_at", "key_id", "created_at"),
    Index("ix_jobs_created_at", "created_at"),
    Index("ix_jobs_key_id_idempotency_key", "key_id", "idempotency_key"),
)

artifacts_table = Table(
    "artifacts",
    metadata,
    Column("id", String(40), primary_key=True),
    Column("job_id", String(40), ForeignKey("jobs.id"), nullable=False, index=True),
    # The ID in the key of the stored file. Jobs that reuse a result have artifacts of their own
    # with the object of the original, which is the first artifact's own ID.
    Column("object_id", String(40), nullable=False, index=True),
    Column("kind", String(20), nullable=False),
    Column("filename", String(255), nullable=False),
    Column("content_type", String(100), nullable=False),
    Column("size_bytes", BigInteger(), nullable=False),
    Column("sha256", String(64), nullable=False),
    # When the file was made and when it must be gone, the same for every artifact that shares
    # it. An artifact that is given up, or whose job has ended early, has expired long ago.
    Column("created_at", UtcDateTime(), nullable=False),
    Column("expires_at", UtcDateTime(), nullable=False, index=True),
)


@dataclass(frozen=True, slots=True)
class Webhook:
    """Where to announce that a job has finished, and the secret that signs the announcement.

    Applications put tokens in URLs, so the ``repr`` omits both. Raises ``ValueError`` if
    either is unusable.
    """

    url: str = field(repr=False)
    secret: str = field(repr=False)
    """``whsec_`` and the base64 of 24 to 64 random bytes."""

    def __post_init__(self) -> None:
        check_webhook_url(self.url)
        signing_key(self.secret)


def check_webhook_url(url: str) -> None:
    """Raise ``ValueError`` if webhooks cannot be delivered to ``url``."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("The webhook URL must be an absolute `http` or `https` URL.")
    if "@" in parts.netloc:
        raise ValueError("The webhook URL must not have a user name or password.")
    if len(url) > MAX_WEBHOOK_URL_LENGTH:
        raise ValueError(
            f"The webhook URL must be at most {MAX_WEBHOOK_URL_LENGTH} characters long."
        )


def signing_key(secret: str) -> bytes:
    """The HMAC key in a webhook's secret, or ``ValueError`` if it is malformed."""
    match = _WEBHOOK_SECRET.fullmatch(secret)
    try:
        key = b"" if match is None else base64.b64decode(match[1], validate=True)
    except ValueError:
        key = b""
    if len(key) not in _WEBHOOK_KEY_BYTES:
        raise ValueError(
            "The webhook secret must be `whsec_` followed by the base64 of 24 to 64 random bytes."
        )
    return key


@dataclass(frozen=True, slots=True)
class Failure:
    """Why something failed: a stable code and a message for the client."""

    code: str
    message: str

    def as_json(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}

    @classmethod
    def from_json(cls, data: Mapping[str, str]) -> Failure:
        return cls(code=data["code"], message=data["message"])


@dataclass(frozen=True, slots=True)
class PageReport:
    """What went wrong on one page; pages without warnings have no report."""

    page: int
    """1-based, like the page markers in the TXT artifact."""
    warnings: tuple[str, ...]
    error: Failure | None
    """Why the page could not be read, if it could not."""

    def as_json(self) -> dict[str, Any]:
        error = None if self.error is None else self.error.as_json()
        return {"page": self.page, "warnings": list(self.warnings), "error": error}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> PageReport:
        error = None if data["error"] is None else Failure.from_json(data["error"])
        return cls(page=data["page"], warnings=tuple(data["warnings"]), error=error)


@dataclass(frozen=True, slots=True)
class FailedOutput:
    """A requested output that could not be produced."""

    output: ArtifactKind
    error: Failure

    def as_json(self) -> dict[str, Any]:
        return {"output": self.output.value, "error": self.error.as_json()}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> FailedOutput:
        return cls(output=ArtifactKind(data["output"]), error=Failure.from_json(data["error"]))


@dataclass(frozen=True, slots=True)
class Job:
    """A request to parse one source into the requested outputs."""

    id: str
    key_id: str
    source_id: str
    filename: str | None = field(repr=False)
    """The source's file name, a label only."""
    outputs: tuple[ArtifactKind, ...]
    language_hints: tuple[str, ...]
    pdfa: bool
    """Whether the searchable PDF is to be PDF/A-2b."""
    webhook_url: str | None = field(repr=False)
    status: JobStatus
    stage: Stage
    """The stage that is running or waiting to run, or the last one of a finished job."""
    waiting_for: Dependency | None
    """What went down while the stage ran: the stage starts again once it is available."""
    pages_total: int | None
    """None until the document has been ingested."""
    pages_done: int
    error: Failure | None
    warnings: tuple[str, ...]
    page_reports: tuple[PageReport, ...]
    failed_outputs: tuple[FailedOutput, ...]
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    expires_at: datetime
    """When the job and its artifacts are deleted: with its source, with the files of a result
    that it reuses, or sooner."""


@dataclass(frozen=True, slots=True)
class Artifact:
    """A stored output file of a finished job."""

    id: str
    job_id: str
    object_id: str
    """Names the stored file, which artifacts of other jobs can share."""
    kind: ArtifactKind
    filename: str
    content_type: str
    size_bytes: int
    sha256: str
    created_at: datetime
    expires_at: datetime

    @property
    def object_key(self) -> str:
        """Where the file is stored."""
        return artifact_key(self.kind, self.object_id)

    @property
    def content_disposition(self) -> str:
        """The header that makes a browser save the file instead of showing it."""
        # Exporters choose the names, from letters, digits, dots and hyphens.
        return f'attachment; filename="{self.filename}"'


def artifact_values(artifact: Artifact) -> dict[str, Any]:
    """The columns of an artifact, without its ID."""
    return {
        "job_id": artifact.job_id,
        "object_id": artifact.object_id,
        "kind": artifact.kind.value,
        "filename": artifact.filename,
        "content_type": artifact.content_type,
        "size_bytes": artifact.size_bytes,
        "sha256": artifact.sha256,
        "created_at": artifact.created_at,
        "expires_at": artifact.expires_at,
    }


def select_jobs() -> Select[Any]:
    """Jobs with the file names of their sources, as :func:`row_to_job` needs them."""
    return select(jobs_table, sources_table.c.filename.label("filename")).join(
        sources_table, sources_table.c.id == jobs_table.c.source_id
    )


def row_to_job(row: Row[tuple[Any, ...]]) -> Job:
    return Job(
        id=row.id,
        key_id=row.key_id,
        source_id=row.source_id,
        filename=row.filename,
        outputs=tuple(ArtifactKind(output) for output in row.outputs),
        language_hints=tuple(row.language_hints),
        pdfa=row.pdfa,
        webhook_url=row.webhook_url,
        status=JobStatus(row.status),
        stage=Stage(row.stage),
        waiting_for=None if row.waiting_for is None else Dependency(row.waiting_for),
        pages_total=row.pages_total,
        pages_done=row.pages_done,
        error=None if row.error is None else Failure.from_json(row.error),
        warnings=tuple(row.warnings),
        page_reports=tuple(PageReport.from_json(report) for report in row.page_reports),
        failed_outputs=tuple(FailedOutput.from_json(failed) for failed in row.failed_outputs),
        created_at=row.created_at,
        started_at=row.started_at,
        finished_at=row.finished_at,
        expires_at=row.expires_at,
    )


def row_to_artifact(row: Row[tuple[Any, ...]]) -> Artifact:
    return Artifact(
        id=row.id,
        job_id=row.job_id,
        object_id=row.object_id,
        kind=ArtifactKind(row.kind),
        filename=row.filename,
        content_type=row.content_type,
        size_bytes=row.size_bytes,
        sha256=row.sha256,
        created_at=row.created_at,
        expires_at=row.expires_at,
    )
