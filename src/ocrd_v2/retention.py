"""How jobs and documents leave the service: cancelled, deleted, or expired.

Something that is deleted first expires in the database, which hides it from clients and
takes it away from workers. Then its files are deleted, and its rows last. If a file cannot
be deleted, the rows stay, and the next garbage collection tries again.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import astuple, dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Connection, Select, exists, or_, select
from sqlalchemy.engine import Engine

from .api_keys import ApiKey
from .database import LONG_AGO, Clock, utc_now
from .errors import JobFinishedError, SourceInUseError
from .job_claims import delete_work, forget_work
from .job_records import Job, JobStatus, artifacts_table, jobs_table
from .jobs import fetch_owned_job
from .result_reuse import objects_in_use
from .storage import (
    MAX_RETENTION_DAYS,
    QUARANTINE_PREFIX,
    STORED_PREFIXES,
    StorageBackend,
    Swept,
    artifact_key,
    quarantine_key,
    source_key,
)
from .telemetry import metrics
from .telemetry.metrics import GcKind
from .telemetry.names import Span
from .telemetry.tracing import span
from .uploads import (
    DELETE_EXPIRED_AFTER,
    ExpiredUpload,
    delete_expired_upload,
    expired_uploads,
    fetch_owned_source,
    hold_presigned_upload,
    sources_table,
    uploads_table,
)
from .webhooks import delete_webhook_delivery, record_webhook_delivery

_log = logging.getLogger(__name__)

_COLLECT_SECONDS = 3600.0
_OUTAGE_SECONDS = 300.0
"""How long to wait after a collection that could not reach the database or the storage."""
_STOP_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class Collected:
    """How much one garbage collection deleted."""

    jobs: int
    sources: int
    uploads: int
    """Uploads that were never finalized."""
    artifacts: int
    """Artifacts of jobs that are kept: cancelled ones, or those that gave an output up."""
    files: int
    """Files that belonged to nothing any more."""
    failed: int
    """Things of any kind that could not be deleted. The next collection tries again."""

    def __bool__(self) -> bool:
        return any(astuple(self))


class Retention:
    """Cancels and deletes jobs and deletes sources for the keys that own them, and deletes what
    has expired."""

    def __init__(self, engine: Engine, storage: StorageBackend, *, clock: Clock = utc_now) -> None:
        self._engine = engine
        self._storage = storage
        self._clock = clock

    def cancel(self, key: ApiKey, job_id: str) -> Job:
        """Stop the job and drop its results. Its source stays, and can be parsed again.

        Cancelling a cancelled job changes nothing. Raises :class:`JobNotFoundError`, or
        :class:`JobFinishedError` if the job ended in another way.
        """
        now = self._clock()
        with self._engine.begin() as conn:
            fetch_owned_job(conn, key, job_id, now)
            cancelled = conn.execute(
                jobs_table.update()
                .where(jobs_table.c.id == job_id, jobs_table.c.finished_at.is_(None))
                .values(
                    status=JobStatus.CANCELLED.value,
                    waiting_for=None,
                    claim_token=None,
                    claim_expires_at=None,
                    finished_at=now,
                )
            )
            if cancelled.rowcount:
                conn.execute(
                    artifacts_table.update()
                    .where(artifacts_table.c.job_id == job_id)
                    .values(expires_at=LONG_AGO)
                )
                record_webhook_delivery(conn, job_id, now)
            job = fetch_owned_job(conn, key, job_id, now)
        if cancelled.rowcount:
            metrics.job_finished(JobStatus.CANCELLED.value, job.created_at, now)
            _log.info("Job cancelled", extra={"job_id": job_id})
        if job.status is not JobStatus.CANCELLED:
            raise JobFinishedError(
                f"Job {job_id!r} has already finished: it is {job.status.value}."
                " Delete it if its results are not needed."
            )
        self._attempt(GcKind.ARTIFACT, self._delete_results, job_id, what="the results of job")
        return job

    def delete(self, key: ApiKey, job_id: str) -> None:
        """Delete the job, its artifacts and, if no other job uses it, its source.

        A running job is stopped. The job is gone at once, even if its files cannot be
        deleted yet; garbage collection then deletes them later.
        Raises :class:`JobNotFoundError`.
        """
        with self._engine.connect() as conn:
            job = fetch_owned_job(conn, key, job_id, self._clock())
        self._expire(job_id, "deleted", with_source=True)
        _log.info("Job deleted", extra={"job_id": job_id})
        if self._attempt(GcKind.JOB, self._delete_job, job_id):
            self._attempt(GcKind.SOURCE, self._delete_expired_source, job.source_id)

    def delete_source(self, key: ApiKey, source_id: str) -> None:
        """Delete a source that has no jobs. One that has goes with its last job.

        The source is gone at once, even if its file cannot be deleted yet, as in :meth:`delete`.
        Raises :class:`SourceNotFoundError` or :class:`SourceInUseError`.
        """
        now = self._clock()
        with self._engine.connect() as conn:
            fetch_owned_source(conn, key, source_id, now)
        with self._engine.begin() as conn:
            _lock_source(conn, source_id)
            expired = _expire_unused_source(conn, source_id, now)
        if not expired:
            with self._engine.connect() as conn:
                fetch_owned_source(conn, key, source_id, now)  # raises if it was deleted meanwhile
            raise SourceInUseError(
                f"Source {source_id!r} has jobs. Delete them instead: it is deleted with the last"
                " one."
            )
        self._attempt(GcKind.SOURCE, self._delete_expired_source, source_id)

    @span(Span.RETENTION_COLLECT)
    def collect_garbage(self) -> Collected:
        """Delete everything that has expired, and files that belong to nothing.

        What cannot be deleted is logged, and left for the next time.
        """
        now = self._clock()
        jobs, sources, artifacts = jobs_table.c, sources_table.c, artifacts_table.c
        with self._engine.connect() as conn:
            uploads = expired_uploads(conn, now)
        deleted_uploads = self._delete_each(GcKind.UPLOAD, self._delete_upload, uploads)
        deleted_jobs = self._delete_each(
            GcKind.JOB,
            self._expire_and_delete_job,
            self._ids(select(jobs.id).where(jobs.expires_at <= now)),
        )
        deleted_sources = self._delete_each(  # after their jobs, which refer to them
            GcKind.SOURCE,
            self._delete_expired_source,
            self._ids(select(sources.id).where(sources.expires_at <= now)),
        )
        deleted_artifacts = self._delete_each(
            GcKind.ARTIFACT,
            self._delete_artifact,
            self._ids(select(artifacts.id).where(artifacts.expires_at <= now)),
        )
        deleted_work = self._delete_each(
            GcKind.FILE,
            self._delete_leftover_work,
            self._ids(
                select(jobs.id).where(
                    jobs.finished_at.is_not(None),
                    or_(jobs.attempts > 0, jobs.pages_attempt.is_not(None)),
                )
            ),
            what="the work objects of job",
        )
        files = self._sweep(now)
        everything = (
            deleted_uploads,
            deleted_jobs,
            deleted_sources,
            deleted_artifacts,
            deleted_work,
            files,
        )
        collected = Collected(
            jobs=deleted_jobs.deleted,
            sources=deleted_sources.deleted,
            uploads=deleted_uploads.deleted,
            artifacts=deleted_artifacts.deleted,
            files=files.deleted,
            failed=sum(swept.failed for swept in everything),
        )
        if collected.failed == 0:
            metrics.gc_succeeded(self._clock())
        return collected

    def _ids(self, query: Select[Any]) -> Sequence[tuple[str]]:
        with self._engine.connect() as conn:
            return [(row[0],) for row in conn.execute(query)]

    def _delete_each(
        self,
        kind: GcKind,
        delete: Callable[..., bool],
        items: Iterable[tuple[str, ...]],
        *,
        what: str | None = None,
    ) -> Swept:
        """Call ``delete`` for each item, whose own ID comes first."""
        results = [self._attempt(kind, delete, *ids, what=what) for ids in items]
        return Swept(deleted=results.count(True), failed=results.count(None))

    def _attempt(
        self, kind: GcKind, delete: Callable[..., bool], *ids: str, what: str | None = None
    ) -> bool | None:
        """Whether ``delete`` deleted something; None if it failed, to be tried again later."""
        try:
            return delete(*ids)
        except Exception:
            _log.warning("Could not delete %s %s yet", what or kind.value, ids[0], exc_info=True)
            metrics.gc_failed(kind)
            return None

    def _expire(self, job_id: str, unfinished: str, *, with_source: bool) -> None:
        """Let the job expire now, and ``with_source`` its source too if no other job needs it.

        No worker can change the job afterwards, so what it has stored is known. It is not
        announced any more either, so its signing secret is erased.
        ``unfinished`` is what a job that had no final status is counted as.
        """
        now = self._clock()
        jobs = jobs_table.c
        with self._engine.begin() as conn:
            job = conn.execute(
                select(jobs.source_id, jobs.created_at).where(jobs.id == job_id)
            ).first()
            if job is None:
                return  # someone else has deleted it
            _lock_source(conn, job.source_id)
            ended = conn.execute(
                jobs_table.update()
                .where(jobs.id == job_id, jobs.finished_at.is_(None))
                .values(finished_at=now)
            )
            conn.execute(
                jobs_table.update()
                .where(jobs.id == job_id)
                .values(
                    claim_token=None,
                    claim_expires_at=None,
                    webhook_secret=None,
                    expires_at=LONG_AGO,
                )
            )
            conn.execute(  # so that the job no longer counts as one that needs their files
                artifacts_table.update()
                .where(artifacts_table.c.job_id == job_id)
                .values(expires_at=LONG_AGO)
            )
            if with_source:
                _expire_unused_source(conn, job.source_id, now)
        if ended.rowcount:
            metrics.job_finished(unfinished, job.created_at, now)

    def _expire_and_delete_job(self, job_id: str) -> bool:
        """Delete a job whose time is over. Its source stays until its own expiry time."""
        self._expire(job_id, "expired", with_source=False)
        return self._delete_job(job_id)

    def _delete_job(self, job_id: str) -> bool:
        """Delete an expired job. False if someone else already has."""
        with self._engine.begin() as conn:  # first, so that it is not announced any more
            delete_webhook_delivery(conn, job_id)
        self._delete_results(job_id)
        with self._engine.begin() as conn:
            deleted = conn.execute(jobs_table.delete().where(jobs_table.c.id == job_id))
        return _count_deleted(GcKind.JOB, deleted.rowcount)

    def _delete_results(self, job_id: str) -> bool:
        """Delete the artifacts of a job that has ended, and what its stages passed on."""
        artifacts = artifacts_table.c
        for (artifact_id,) in self._ids(select(artifacts.id).where(artifacts.job_id == job_id)):
            self._delete_artifact(artifact_id)
        delete_work(self._storage, job_id)
        return True

    def _delete_leftover_work(self, job_id: str) -> bool:
        """Delete what the stages of a job that has ended passed on, if that may still be there.

        Whoever ended the job could not delete it, or a worker added to it after a cancellation.
        Always False: storage does not say whether anything was still there to be counted.
        """
        delete_work(self._storage, job_id)
        with self._engine.begin() as conn:
            forget_work(conn, job_id)
        return False

    def _delete_artifact(self, artifact_id: str) -> bool:
        """Delete an expired artifact, and its file unless another job still shares that."""
        artifacts = artifacts_table.c
        with self._engine.connect() as conn:
            artifact = conn.execute(
                select(artifacts.kind, artifacts.object_id).where(artifacts.id == artifact_id)
            ).first()
            if artifact is None:
                return False
            shared = objects_in_use(conn, [artifact.object_id], self._clock())
        if not shared:
            self._storage.delete(artifact_key(artifact.kind, artifact.object_id))
        with self._engine.begin() as conn:
            deleted = conn.execute(artifacts_table.delete().where(artifacts.id == artifact_id))
        return _count_deleted(GcKind.ARTIFACT, deleted.rowcount)

    def _delete_expired_source(self, source_id: str) -> bool:
        """Delete the source if it has expired, with the upload it came from.

        Its rows stay while a job that could not be deleted still refers to them.
        """
        sources, uploads = sources_table.c, uploads_table.c
        expired = select(sources.id).where(
            sources.id == source_id, sources.expires_at <= self._clock()
        )
        with self._engine.connect() as conn:
            if conn.scalar(expired) is None:
                return False
            upload_id = conn.scalar(select(uploads.id).where(uploads.source_id == source_id))
        self._storage.delete(source_key(source_id))
        if upload_id is not None:  # its deletion may have failed when the upload was finalized
            self._storage.delete(quarantine_key(upload_id))
        in_use = exists().where(jobs_table.c.source_id == source_id)
        with self._engine.begin() as conn:
            deleted = conn.execute(sources_table.delete().where(sources.id == source_id, ~in_use))
            if deleted.rowcount:
                hold_presigned_upload(conn, source_id, self._clock())
                conn.execute(
                    uploads_table.delete().where(
                        uploads.source_id == source_id, uploads.finalized_at.is_not(None)
                    )
                )
        return _count_deleted(GcKind.SOURCE, deleted.rowcount)

    def _delete_upload(self, upload_id: str, source_id: str) -> bool:
        upload = ExpiredUpload(upload_id, source_id)
        return delete_expired_upload(self._engine, self._storage, upload)

    def _sweep(self, now: datetime) -> Swept:
        """Delete the service's files that are too old to belong to anything.

        For example what a worker stored after it had stopped responding and its job was
        deleted, or content that a presigned URL stored again after the upload was finalized.
        """
        deleted = failed = 0
        for prefix in STORED_PREFIXES:
            in_quarantine = prefix == QUARANTINE_PREFIX
            age = DELETE_EXPIRED_AFTER if in_quarantine else timedelta(days=MAX_RETENTION_DAYS)
            swept = self._storage.sweep(prefix, now - age)
            metrics.gc_deleted(GcKind.FILE, swept.deleted)
            metrics.gc_failed(GcKind.FILE, swept.failed)
            deleted += swept.deleted
            failed += swept.failed
        return Swept(deleted, failed)


def _lock_source(conn: Connection, source_id: str) -> None:
    """Keep the source from getting a new job: a submission needs this lock too."""
    sources = sources_table.c
    conn.execute(select(sources.id).where(sources.id == source_id).with_for_update())


def _expire_unused_source(conn: Connection, source_id: str, now: datetime) -> bool:
    """Let the source, which the caller has locked, expire now. False if a job needs it."""
    jobs, sources = jobs_table.c, sources_table.c
    in_use = exists().where(jobs.source_id == source_id, jobs.expires_at > now)
    expired = conn.execute(
        sources_table.update()
        .where(sources.id == source_id, ~in_use)
        .values(expires_at=LONG_AGO)
    )
    return expired.rowcount > 0


def _count_deleted(kind: GcKind, rows: int) -> bool:
    """Count what was deleted once that is committed. False if someone else had deleted it."""
    metrics.gc_deleted(kind, rows)
    return rows > 0


class GarbageCollector:
    """Collects garbage at once and then every hour."""

    def __init__(self, retention: Retention) -> None:
        self._retention = retention
        self._stopping = threading.Event()

    @contextmanager
    def running(self) -> Iterator[None]:
        """Collect from a background thread while the block runs.

        Leaving the block may interrupt a collection; the next one completes it.
        """
        thread = threading.Thread(target=self._run, name="garbage-collector", daemon=True)
        thread.start()
        try:
            yield
        finally:
            self._stopping.set()
            thread.join(_STOP_SECONDS)

    def _run(self) -> None:
        wait = 0.0
        while not self._stopping.wait(wait):
            try:
                collected = self._retention.collect_garbage()
            except Exception:
                _log.exception("Garbage could not be collected; trying again")
                wait = _OUTAGE_SECONDS
                continue
            wait = _COLLECT_SECONDS
            if collected:
                _log.info(
                    "Deleted %d jobs, %d sources, %d unfinished uploads, %d artifacts of other"
                    " jobs and %d stray files; %d could not be deleted",
                    collected.jobs,
                    collected.sources,
                    collected.uploads,
                    collected.artifacts,
                    collected.files,
                    collected.failed,
                )
