"""Parsing jobs and their artifacts, as the API key that owns them sees them.

``JobService`` submits jobs and reads them back. The workers' side, which moves a job
through its stages, is ``ocrd_v2.job_claims``.
"""

from __future__ import annotations

import logging
import re
import secrets
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import BinaryIO

from sqlalchemy import Connection, func, select
from sqlalchemy.engine import Engine

from .api_keys import ApiKey, Scope, lock_key
from .artifacts import ArtifactKind
from .database import Clock, utc_now
from .errors import (
    ArtifactNotFoundError,
    IdempotencyKeyReusedError,
    JobNotFoundError,
    ObjectNotFoundError,
    SourceNotFoundError,
    StorageQuotaError,
    TooManyJobsError,
)
from .job_queue import JobQueue, Stage, announce
from .job_records import (
    MAX_IDEMPOTENCY_KEY_LENGTH,
    Artifact,
    Job,
    JobStatus,
    Webhook,
    artifacts_table,
    jobs_table,
    row_to_artifact,
    row_to_job,
    select_jobs,
)
from .limits import format_bytes
from .pagination import cursor_pattern, fetch_page
from .result_reuse import find_result, reuse_key
from .storage import PresignedRequest, StorageBackend
from .telemetry import metrics
from .telemetry.metrics import CacheOutcome
from .telemetry.names import Attribute, Span
from .telemetry.tracing import current_traceparent, set_attributes, span
from .uploads import (
    TRANSFER_TIME,
    UPLOAD_LIFETIME,
    delete_expired_uploads,
    fetch_owned_source,
    fetch_source,
    sources_table,
    uploads_table,
)
from .webhooks import record_webhook_delivery

_log = logging.getLogger(__name__)

JOB_ID_PATTERN = r"^job_[0-9a-f]{32}$"
_JOB_ID = re.compile(JOB_ID_PATTERN)
IDEMPOTENCY_KEY_PATTERN = rf"^[!-~]{{1,{MAX_IDEMPOTENCY_KEY_LENGTH}}}$"
"""Visible ASCII characters, which every HTTP client can send in a header."""
_IDEMPOTENCY_KEY = re.compile(IDEMPOTENCY_KEY_PATTERN)
CURSOR_PATTERN = cursor_pattern("job")
MIN_PRESIGNED_DOWNLOAD_SECONDS = 60
MAX_PRESIGNED_DOWNLOAD_SECONDS = 300


@dataclass(frozen=True, slots=True)
class JobPage:
    """Part of a job list, and the cursor of the next part if there is one."""

    jobs: list[Job]
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class _Request:
    """What a submission asks for, in one form for every way of saying the same.

    Without the webhook's secret, which is forgotten before the job is.
    """

    source_id: str
    outputs: tuple[ArtifactKind, ...]
    language_hints: tuple[str, ...]
    pdfa: bool
    webhook_url: str | None = field(repr=False)


def check_pdfa(pdfa: bool, outputs: Collection[ArtifactKind]) -> None:
    """Raise ``ValueError`` if PDF/A is asked for without the output it applies to."""
    if pdfa and ArtifactKind.PDF_SEARCHABLE not in outputs:
        raise ValueError(
            "`pdfa` applies to the searchable PDF; add `pdf_searchable` to `outputs`"
        )


class JobService:
    """Submits jobs and reads them and their artifacts, for the key that owns them.

    Admin keys can read every job. For any other key, a job it does not own does not
    exist: the methods raise :class:`JobNotFoundError`. ``ttl`` is how long a job is kept.
    """

    def __init__(
        self,
        engine: Engine,
        storage: StorageBackend,
        queue: JobQueue,
        *,
        ttl: timedelta,
        clock: Clock = utc_now,
    ) -> None:
        self._engine = engine
        self._storage = storage
        self._queue = queue
        self._ttl = ttl
        self._clock = clock

    @span(Span.JOB_SUBMIT)
    def submit(
        self,
        key: ApiKey,
        *,
        source_id: str,
        outputs: Collection[ArtifactKind],
        language_hints: Sequence[str] = (),
        pdfa: bool = False,
        webhook: Webhook | None = None,
        idempotency_key: str | None = None,
    ) -> Job:
        """Record a job owned by ``key`` and queue it.

        The job is kept, and runs later, even if the queue is down. If an identical one has
        completed, whichever key owns it, the job is completed at once with the same result,
        which expires when it would have without this job.

        If ``key`` has a job with this ``idempotency_key``, that job is returned as it is now,
        even a cancelled one, and nothing else happens. The document may have been uploaded
        again for the retry.

        Raises :class:`IdempotencyKeyReusedError` if that job is for another request,
        :class:`SourceNotFoundError`, :class:`TooManyJobsError` or :class:`StorageQuotaError`
        when the key is at a limit, or ``ValueError`` as :func:`check_pdfa` does and for a
        malformed ``idempotency_key``.
        """
        check_pdfa(pdfa, outputs)
        if idempotency_key is not None and _IDEMPOTENCY_KEY.fullmatch(idempotency_key) is None:
            raise ValueError("an idempotency key is 1 to 255 visible ASCII characters")
        request = _Request(
            source_id=source_id,
            outputs=tuple(kind for kind in ArtifactKind if kind in outputs),
            language_hints=tuple(dict.fromkeys(language_hints)),
            pdfa=pdfa,
            webhook_url=None if webhook is None else webhook.url,
        )
        now = self._clock()
        delete_expired_uploads(self._engine, self._storage, now, key.id)
        with self._engine.begin() as conn:
            lock_key(conn, key.id)  # so that simultaneous submissions count each other
            if idempotency_key is not None:
                original = _fetch_original(conn, key, idempotency_key, now)
                if original is not None:
                    if _is_same_document(conn, key, source_id, original.source_id, now):
                        request = replace(request, source_id=original.source_id)
                    _check_same_request(original, idempotency_key, request)
                    set_attributes({Attribute.JOB_ID: original.id})
                    return original
            source = fetch_owned_source(conn, key, source_id, now)
            same_work = reuse_key(
                source,
                outputs=request.outputs,
                language_hints=request.language_hints,
                pdfa=request.pdfa,
            )
            result = find_result(conn, same_work, key.limits.pages_per_document, now)
            if result is None:
                _check_concurrent_jobs(conn, key, now)
            # The size of a new result is not known yet, and a reused one is no reason to be
            # stricter: a client cannot know which it will be.
            check_storage_quota(conn, key, 1, now)
            job = Job(
                id=f"job_{secrets.token_hex(16)}",
                key_id=key.id,
                source_id=request.source_id,
                filename=source.filename,
                outputs=request.outputs,
                language_hints=request.language_hints,
                pdfa=request.pdfa,
                webhook_url=request.webhook_url,
                status=JobStatus.QUEUED,
                stage=Stage.INGEST,
                waiting_for=None,
                pages_total=None,
                pages_done=0,
                error=None,
                warnings=(),
                page_reports=(),
                failed_outputs=(),
                created_at=now,
                started_at=None,
                finished_at=None,
                expires_at=min(now + self._ttl, source.expires_at),
            )
            if result is not None:
                job = result.applied_to(job, now)
            set_attributes({Attribute.JOB_ID: job.id})
            conn.execute(
                jobs_table.insert().values(
                    id=job.id,
                    key_id=job.key_id,
                    source_id=job.source_id,
                    outputs=[kind.value for kind in job.outputs],
                    language_hints=list(job.language_hints),
                    pdfa=job.pdfa,
                    idempotency_key=idempotency_key,
                    max_pages=key.limits.pages_per_document,
                    webhook_url=job.webhook_url,
                    webhook_secret=None if webhook is None else webhook.secret,
                    traceparent=current_traceparent(),
                    status=job.status.value,
                    stage=job.stage.value,
                    pages_total=job.pages_total,
                    pages_done=job.pages_done,
                    warnings=list(job.warnings),
                    page_reports=[report.as_json() for report in job.page_reports],
                    exported_outputs=[] if result is None else [kind.value for kind in job.outputs],
                    failed_outputs=[],
                    reuse_key=same_work,
                    pipeline_version=None if result is None else result.pipeline_version,
                    attempts=0,
                    queued_at=now,
                    created_at=now,
                    started_at=job.started_at,
                    finished_at=job.finished_at,
                    expires_at=job.expires_at,
                )
            )
            if result is not None:
                result.share_files(conn, job.id)
                record_webhook_delivery(conn, job.id, now)
        metrics.job_submitted()
        if result is None:
            metrics.result_looked_up(CacheOutcome.MISS)
            _log.info("Job submitted", extra={"job_id": job.id})
            announce(self._queue, job.stage, job.id)
        else:
            metrics.result_looked_up(CacheOutcome.HIT)
            metrics.job_finished(job.status.value, job.created_at, job.created_at)
            _log.info("Job submitted and completed with an earlier result", extra={"job_id": job.id})
        return job

    def get(self, key: ApiKey, job_id: str) -> Job:
        """The job, if ``key`` owns it or is an admin key."""
        with self._engine.connect() as conn:
            return fetch_owned_job(conn, key, job_id, self._clock())

    def list(self, key: ApiKey, *, limit: int, cursor: str | None = None) -> JobPage:
        """The key's jobs, or every job for an admin key, newest first.

        ``cursor`` is the ``next_cursor`` of the previous page.
        """
        columns = jobs_table.c
        query = select_jobs().where(columns.expires_at > self._clock())
        if not key.has_scope(Scope.ADMIN):
            query = query.where(columns.key_id == key.id)
        with self._engine.connect() as conn:
            rows, next_cursor = fetch_page(
                conn, query, columns.created_at, columns.id, limit=limit, cursor=cursor
            )
        return JobPage([row_to_job(row) for row in rows], next_cursor)

    def artifacts(self, key: ApiKey, job_id: str) -> Sequence[Artifact]:
        """The job's artifacts, by kind and file name; none until it has finished."""
        job = self.get(key, job_id)
        if job.finished_at is None:  # some may already be recorded
            return []
        with self._engine.connect() as conn:
            rows = conn.execute(
                select(artifacts_table).where(
                    artifacts_table.c.job_id == job.id,
                    artifacts_table.c.expires_at > self._clock(),
                )
            ).all()
        order = {kind: position for position, kind in enumerate(ArtifactKind)}
        # The file can be kept for longer than the job, for others that share it.
        artifacts = [
            replace(artifact, expires_at=min(artifact.expires_at, job.expires_at))
            for artifact in map(row_to_artifact, rows)
        ]
        return sorted(artifacts, key=lambda artifact: (order[artifact.kind], artifact.filename))

    def open_artifact(
        self, key: ApiKey, job_id: str, artifact_id: str
    ) -> tuple[Artifact, BinaryIO]:
        """An artifact and its content, for the caller to close.

        Raises :class:`ArtifactNotFoundError` as well as :class:`JobNotFoundError`.
        """
        artifact = self._artifact(key, job_id, artifact_id)
        try:
            return artifact, self._storage.get(artifact.object_key)
        except ObjectNotFoundError:
            self._artifact(key, job_id, artifact_id)  # raises if it was deleted meanwhile
            raise

    def presign_artifact(
        self, key: ApiKey, job_id: str, artifact_id: str, *, seconds: int
    ) -> PresignedRequest:
        """A request that downloads an artifact without the API, as an attachment.

        ``seconds`` is from :data:`MIN_PRESIGNED_DOWNLOAD_SECONDS` to
        :data:`MAX_PRESIGNED_DOWNLOAD_SECONDS`. The request works for less time if the
        artifact expires sooner.
        Raises what :meth:`open_artifact` raises, or :class:`PresigningUnavailableError`.
        """
        if not MIN_PRESIGNED_DOWNLOAD_SECONDS <= seconds <= MAX_PRESIGNED_DOWNLOAD_SECONDS:
            raise ValueError(f"a download cannot be presigned for {seconds} seconds")
        artifact = self._artifact(key, job_id, artifact_id)
        seconds_left = int((artifact.expires_at - self._clock()).total_seconds())
        if seconds_left < 1:  # storage counts in whole seconds
            raise ArtifactNotFoundError(f"The artifact with ID {artifact_id!r} has expired.")
        return self._storage.presign_get(
            artifact.object_key,
            content_type=artifact.content_type,
            content_disposition=artifact.content_disposition,
            seconds=min(seconds, seconds_left),
        )

    def _artifact(self, key: ApiKey, job_id: str, artifact_id: str) -> Artifact:
        for artifact in self.artifacts(key, job_id):
            if artifact.id == artifact_id:
                return artifact
        raise ArtifactNotFoundError(f"Job {job_id!r} has no artifact with ID {artifact_id!r}.")


def fetch_owned_job(conn: Connection, key: ApiKey, job_id: str, now: datetime) -> Job:
    """The job, if ``key`` owns it or is an admin key.

    Raises :class:`JobNotFoundError`, also if the job has expired.
    """
    row = None
    if _JOB_ID.fullmatch(job_id) is not None:  # PostgreSQL refuses NUL in a query
        query = select_jobs().where(
            jobs_table.c.id == job_id, jobs_table.c.expires_at > now
        )
        row = conn.execute(query).first()
    if row is None or not key.can_access(row.key_id):
        raise JobNotFoundError(f"No job has ID {job_id!r}. Jobs are deleted when they expire.")
    return row_to_job(row)


def _fetch_original(
    conn: Connection, key: ApiKey, idempotency_key: str, now: datetime
) -> Job | None:
    """The job that ``key`` submitted with this idempotency key, unless it is gone.

    The caller has locked the API key, so a simultaneous submission is seen here or waits.
    """
    jobs = jobs_table.c
    query = select_jobs().where(
        jobs.key_id == key.id, jobs.idempotency_key == idempotency_key, jobs.expires_at > now
    )
    row = conn.execute(query).first()
    return None if row is None else row_to_job(row)


def _is_same_document(
    conn: Connection, key: ApiKey, source_id: str, original_id: str, now: datetime
) -> bool:
    """Whether a retry names the original's source, or one with the same content and name."""
    if source_id == original_id:
        return True
    try:
        source = fetch_owned_source(conn, key, source_id, now)
    except SourceNotFoundError:
        return False
    original = fetch_source(conn, original_id)
    return (source.sha256, source.filename) == (original.sha256, original.filename)


def _check_same_request(original: Job, idempotency_key: str, request: _Request) -> None:
    submitted = _Request(
        source_id=original.source_id,
        outputs=original.outputs,
        language_hints=original.language_hints,
        pdfa=original.pdfa,
        webhook_url=original.webhook_url,
    )
    if submitted != request:
        raise IdempotencyKeyReusedError(
            f"The idempotency key {idempotency_key!r} belongs to job {original.id!r}, which was"
            " submitted with another document, other options or another webhook URL. Use a new"
            " idempotency key for a new job."
        )


def _check_concurrent_jobs(conn: Connection, key: ApiKey, now: datetime) -> None:
    jobs = jobs_table.c
    unfinished = conn.scalar(
        select(func.count())
        .select_from(jobs_table)
        .where(jobs.key_id == key.id, jobs.finished_at.is_(None), jobs.expires_at > now)
    )
    limit = key.limits.concurrent_jobs
    if (unfinished or 0) >= limit:
        raise TooManyJobsError(
            f"This API key has {unfinished} unfinished jobs and may have {limit}. Submit the job"
            " again when one has finished, or ask an admin to raise the key's concurrent_jobs"
            " limit."
        )


def check_storage_quota(conn: Connection, key: ApiKey, new_bytes: int, now: datetime) -> None:
    """Raise :class:`StorageQuotaError` if the key has no room for ``new_bytes`` more."""
    used, quota = _stored_bytes(conn, key.id, now), key.limits.storage_bytes
    if used + new_bytes > quota:
        raise StorageQuotaError(
            f"This API key's files take up {format_bytes(used)} of its {format_bytes(quota)}"
            " storage quota, which leaves too little room. To make room, delete jobs that are no"
            " longer needed, which also deletes their documents, and documents without a job and"
            " unfinished uploads. Those uploads count until they are deleted or expire,"
            f" {UPLOAD_LIFETIME // timedelta(hours=1)} hours after they were created."
            f" Those with a presigned URL count for {TRANSFER_TIME // timedelta(minutes=1)} minutes"
            " after it has expired, even if they were deleted."
            " Otherwise, ask an admin to raise the key's storage_bytes limit."
        )


def _stored_bytes(conn: Connection, key_id: str, now: datetime) -> int:
    """The size of the key's files on the server: its uploads, sources and artifacts.

    Documents and artifacts that were deleted or have expired do not count, although their files
    may still be there: the key can do nothing about them. An upload counts until its content is
    deleted, which the key's next request tries again.

    A file that several of its jobs share counts once, and one that it shares with other keys
    counts in full for each of them.

    What the stages of a running job pass on is not counted: it is deleted when the job ends.
    """
    uploads = select(func.coalesce(func.sum(uploads_table.c.size_bytes), 0)).where(
        uploads_table.c.key_id == key_id,
        uploads_table.c.finalized_at.is_(None),  # a finalized one is a source
    )
    sources = select(func.coalesce(func.sum(sources_table.c.size_bytes), 0)).where(
        sources_table.c.key_id == key_id, sources_table.c.expires_at > now
    )
    files = (
        select(artifacts_table.c.object_id, artifacts_table.c.size_bytes)
        .join(jobs_table, jobs_table.c.id == artifacts_table.c.job_id)
        .where(jobs_table.c.key_id == key_id, artifacts_table.c.expires_at > now)
        .distinct()
        .subquery()
    )
    artifacts = select(func.coalesce(func.sum(files.c.size_bytes), 0))
    # One statement, so that a simultaneous finalize cannot make an upload count as a source too.
    total = uploads.scalar_subquery() + sources.scalar_subquery() + artifacts.scalar_subquery()
    return int(conn.execute(select(total)).scalar_one())
