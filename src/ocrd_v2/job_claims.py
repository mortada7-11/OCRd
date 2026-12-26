"""How workers take jobs and move them through their stages.

A worker claims a job's current stage for a limited time and renews the claim while it
works. If the worker dies, the claim expires and :meth:`JobClaims.recover` queues the
stage again. A worker whose claim was taken over can no longer change the job. A stage
that is to be tried again later is claimed by nobody until then. A job that lost the
engine or LibreOffice waits outside the queue until a worker sees that it is back, or has
seen for too long that it is not.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, Connection, Row, and_, case, func, literal, or_, select
from sqlalchemy.engine import Engine

from .api_keys import api_keys_table
from .artifacts import ArtifactKind
from .database import LONG_AGO, UtcDateTime
from .job_queue import JobQueue, Stage, announce
from .job_records import (
    Artifact,
    FailedOutput,
    Failure,
    JobStatus,
    PageReport,
    artifact_values,
    artifacts_table,
    jobs_table,
)
from .result_reuse import objects_in_use, set_current_pipeline
from .storage import StorageBackend, checkpoint_prefix, page_bundle_key, parsed_document_key
from .telemetry import metrics
from .telemetry.health import Dependency
from .uploads import Source, fetch_source
from .webhooks import record_webhook_delivery

CLAIM_SECONDS = 60.0
"""How long a claim lasts unless renewed."""
UNQUEUED_SECONDS = 30.0
"""How long a job may wait outside the queue before :meth:`JobClaims.recover` queues it.
Long enough for a worker to claim a job it has just taken from the queue."""
MAX_ATTEMPTS = 3
"""How often a stage is started before the worker gives up. A document that crashes the
worker or keeps hitting an unexpected error must not be retried forever."""
MIN_WAIT_SECONDS = 30.0
"""How long a job that lost the engine or LibreOffice waits at least, in case it only seems
to be back."""
MAX_WAIT_SECONDS = 3600.0
"""How long a job may wait for them, all its waits together, before it fails."""
MAX_UNSEEN_SECONDS = 120.0
"""How much of the time since a worker last saw an outage can count as part of it. Workers look
much more often. After a longer gap none was running, and the outage may have ended meanwhile."""
MAX_ENGINE_LOSSES = 3
"""How often the engine may go down while it reads a document. One that brings it down must not
do so again and again, because each time interrupts all other jobs on that server."""


class ClaimLostError(Exception):
    """The job was taken over by another worker, cancelled or deleted, or it has expired.

    Either way, this worker must stop.
    """


@dataclass(frozen=True, slots=True)
class Claim:
    """One worker's hold on a job's current stage, and what the stage needs to know."""

    job_id: str
    stage: Stage
    token: str
    attempt: int
    """1 the first time the stage is started."""
    source: Source
    outputs: tuple[ArtifactKind, ...]
    pending_outputs: tuple[ArtifactKind, ...]
    """The outputs that are neither exported nor failed yet, in export order."""
    language_hints: tuple[str, ...]
    pdfa: bool
    max_pages: int | None
    """The page limit of the key that submitted the job, if one was recorded."""
    pages_attempt: int | None
    """The attempt whose page bundle to use; None until the job is ingested."""
    document_attempt: int | None
    """The attempt whose canonical document to use; None until the job is parsed."""
    pages_done: int
    """How many pages earlier attempts at parsing the job have read."""
    ingest_release: str | None
    """The release that ingested the document; None until then, or if it was not recorded."""
    expires_at: datetime
    """When the job is deleted, and its artifacts with it."""
    key_prefix: str
    """The non-secret prefix of the key that owns the job."""
    traceparent: str | None
    """The trace of the request that submitted the job; None in jobs from before tracing."""
    created_at: datetime
    queued_at: datetime
    """When the job began to wait for this stage."""
    claimed_at: datetime
    engine_losses: int
    """How often the engine has gone down while it read this document."""
    overdue: Dependency | None = None
    """What the job has waited for too long. It is claimed only to be failed."""


class JobClaims:
    """Claims jobs for workers and records their progress and results.

    Every method that takes a :class:`Claim` raises :class:`ClaimLostError` once the
    claim has been taken over, or the job was cancelled or deleted, or has expired.
    """

    def __init__(
        self,
        engine: Engine,
        queue: JobQueue,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._engine = engine
        self._queue = queue
        self._clock = clock

    def announce_pipeline(self, version: str | None) -> None:
        """Record what this worker parses documents with; None if that is not known.

        Only results of the last pipeline announced are reused. Workers repeat this, so when an
        old and a new version have run side by side, the one that stays has the last word.
        """
        with self._engine.begin() as conn:
            set_current_pipeline(conn, version)

    def claim(self, job_id: str, stage: Stage) -> Claim | None:
        """Claim the job's ``stage``, or None if it is claimed, done or gone.

        The queue can hold a job twice, so None is normal.
        """
        return self._claim(job_id, stage, jobs_table.c.waiting_for.is_(None))

    def claim_overdue(self) -> list[Claim]:
        """Claim the jobs that have waited too long for something, for the caller to fail.

        Any worker can do this: :meth:`note_outage` has recorded how long the outages were.
        """
        claims = []
        for row in self._waiting():
            if row.waited_seconds >= MAX_WAIT_SECONDS:
                claim = self._claim(row.id, Stage(row.stage), jobs_table.c.waiting_for.is_not(None))
                if claim is not None:
                    claims.append(replace(claim, overdue=Dependency(row.waiting_for)))
        return claims

    def _claim(
        self, job_id: str, stage: Stage, condition: ColumnElement[bool]
    ) -> Claim | None:
        now = self._clock()
        token = secrets.token_hex(16)
        jobs = jobs_table.c
        with self._engine.begin() as conn:
            claimed = conn.execute(
                jobs_table.update()
                .where(
                    jobs.id == job_id,
                    jobs.stage == stage.value,
                    jobs.finished_at.is_(None),
                    jobs.expires_at > now,  # garbage collection may not have deleted it yet
                    or_(jobs.claim_expires_at.is_(None), jobs.claim_expires_at <= now),
                    condition,
                )
                .values(
                    status=JobStatus.RUNNING.value,
                    started_at=func.coalesce(jobs.started_at, literal(now, UtcDateTime())),
                    claim_token=token,
                    claim_expires_at=_expiry(now),
                    attempts=jobs.attempts + 1,
                )
            )
            if claimed.rowcount == 0:
                return None
            row = conn.execute(select(jobs_table).where(jobs.id == job_id)).one()
            source = fetch_source(conn, row.source_id)
            key_prefix = conn.execute(
                select(api_keys_table.c.prefix).where(api_keys_table.c.id == row.key_id)
            ).scalar_one()
        return Claim(
            job_id=job_id,
            stage=stage,
            token=token,
            attempt=row.attempts,
            source=source,
            outputs=tuple(ArtifactKind(output) for output in row.outputs),
            pending_outputs=_pending_outputs(row),
            language_hints=tuple(row.language_hints),
            pdfa=row.pdfa,
            max_pages=row.max_pages,
            pages_attempt=row.pages_attempt,
            document_attempt=row.document_attempt,
            pages_done=row.pages_done,
            ingest_release=row.ingest_release,
            expires_at=row.expires_at,
            key_prefix=key_prefix,
            traceparent=row.traceparent,
            created_at=row.created_at,
            queued_at=row.queued_at,
            claimed_at=now,
            engine_losses=row.engine_losses,
        )

    def renew(self, claim: Claim) -> None:
        """Keep the claim for another :data:`CLAIM_SECONDS`."""
        with self._engine.begin() as conn:
            self._update(conn, claim, claim_expires_at=_expiry(self._clock()))

    def report_progress(self, claim: Claim, pages_done: int) -> None:
        """Record how many of the job's pages have been read.

        The number never goes back, not even when an attempt has to read pages again.
        """
        before = jobs_table.c.pages_done
        with self._engine.begin() as conn:
            furthest = case((before < pages_done, pages_done), else_=before)
            self._update(conn, claim, pages_done=furthest)

    def finish_ingest(self, claim: Claim, *, pages_total: int, release: str) -> None:
        """Hand the job, which this ``release`` has ingested, over to the parse stage."""
        self._requeue(
            claim,
            Stage.PARSE,
            attempts=0,
            pages_total=pages_total,
            pages_attempt=claim.attempt,
            ingest_release=release,
        )

    def finish_parse(
        self,
        claim: Claim,
        *,
        warnings: Sequence[str],
        page_reports: Sequence[PageReport],
        pipeline_version: str | None,
    ) -> None:
        """Hand the job over to the export stage.

        Its result can be reused while ``pipeline_version`` is the one last announced, and
        never if that is None.
        """
        self._requeue(
            claim,
            Stage.EXPORT,
            attempts=0,
            document_attempt=claim.attempt,
            pipeline_version=pipeline_version,
            warnings=list(warnings),
            page_reports=[report.as_json() for report in page_reports],
        )

    def forbid_reuse(self, claim: Claim) -> None:
        """Never reuse the job's result, because no single pipeline version made it."""
        with self._engine.begin() as conn:
            self._update(conn, claim, pipeline_version=None)

    def pending_outputs(self, claim: Claim) -> tuple[ArtifactKind, ...]:
        """The outputs that are still to be exported now, in export order."""
        with self._engine.connect() as conn:
            return _pending_outputs(self._claimed_row(conn, claim))

    def record_artifacts(
        self, claim: Claim, output: ArtifactKind, artifacts: Sequence[Artifact]
    ) -> None:
        """Record an output's artifacts, before their files are stored.

        That way no file is stored that could not be found and deleted with the job. An
        earlier attempt may have recorded others: those expire, and garbage collection deletes
        their files before their rows.
        """
        columns = artifacts_table.c
        with self._engine.begin() as conn:
            self._update(conn, claim, claim_token=claim.token)  # keeps the claim until the end
            conn.execute(
                artifacts_table.update()
                .where(columns.job_id == claim.job_id, columns.kind == output.value)
                .values(expires_at=LONG_AGO)
            )
            for artifact in artifacts:
                values = artifact_values(artifact)
                again = conn.execute(
                    artifacts_table.update().where(columns.id == artifact.id).values(**values)
                )
                if again.rowcount == 0:
                    conn.execute(artifacts_table.insert().values(id=artifact.id, **values))

    def record_export(self, claim: Claim, output: ArtifactKind) -> None:
        """Keep an output, whose artifacts are stored now, whatever happens to the others.

        Clients see them when the job finishes.
        """
        with self._engine.begin() as conn:
            exported = self._claimed_row(conn, claim).exported_outputs
            self._update(conn, claim, exported_outputs=[*exported, output.value])

    def record_failed_output(self, claim: Claim, failed: FailedOutput) -> None:
        """Give one output up; the others can still be exported."""
        artifacts = artifacts_table.c
        with self._engine.begin() as conn:
            failures = self._claimed_row(conn, claim).failed_outputs
            self._update(conn, claim, failed_outputs=[*failures, failed.as_json()])
            # An earlier attempt may have stored some files; garbage collection deletes them.
            conn.execute(
                artifacts_table.update()
                .where(artifacts.job_id == claim.job_id, artifacts.kind == failed.output.value)
                .values(expires_at=LONG_AGO)
            )
        metrics.output_failed(failed.output.value, failed.error.code)

    def is_withdrawn(self, job_id: str) -> bool:
        """Whether the job was cancelled or deleted, or has expired: nobody needs its results."""
        jobs = jobs_table.c
        with self._engine.connect() as conn:
            row = conn.execute(
                select(jobs.status, jobs.expires_at).where(jobs.id == job_id)
            ).first()
        return (
            row is None
            or row.status == JobStatus.CANCELLED.value
            or row.expires_at <= self._clock()
        )

    def has_ended(self, job_id: str) -> bool:
        """Whether the job has its final status or is gone: nobody needs its work objects."""
        with self._engine.connect() as conn:
            unfinished = conn.scalar(
                select(jobs_table.c.id).where(
                    jobs_table.c.id == job_id, jobs_table.c.finished_at.is_(None)
                )
            )
        return unfinished is None

    def unused_artifacts(self, artifacts: Sequence[Artifact]) -> list[Artifact]:
        """Those of a withdrawn job whose files no other job has come to share.

        That happens when another worker completed the job, and its result was reused, before
        the job was deleted.
        """
        with self._engine.connect() as conn:
            object_ids = [artifact.object_id for artifact in artifacts]
            in_use = objects_in_use(conn, object_ids, self._clock())
        return [artifact for artifact in artifacts if artifact.object_id not in in_use]

    def finish_export(self, claim: Claim) -> JobStatus:
        """Finish the job, publish its artifacts and return its final status.

        It has failed if outputs failed and nothing else was produced. Otherwise it is
        partially completed if an output failed or a page could not be read.
        """
        with self._engine.begin() as conn:
            row = self._claimed_row(conn, claim)
            produced = conn.execute(
                select(artifacts_table.c.id)
                .where(
                    artifacts_table.c.job_id == claim.job_id,
                    artifacts_table.c.expires_at > self._clock(),
                )
                .limit(1)
            ).first()
            error = None
            if row.failed_outputs and produced is None:
                status = JobStatus.FAILED
                error = row.failed_outputs[0]["error"]
            elif row.failed_outputs or any(report["error"] for report in row.page_reports):
                status = JobStatus.PARTIALLY_COMPLETED
            else:
                status = JobStatus.COMPLETED
            finished_at = self._finish(conn, claim, status, error=error)
        metrics.job_finished(status.value, claim.created_at, finished_at)
        if error is not None:
            metrics.job_failed(claim.stage.value, error["code"])
        return status

    def fail(
        self,
        claim: Claim,
        error: Failure,
        *,
        warnings: Sequence[str] = (),
        page_reports: Sequence[PageReport] = (),
    ) -> None:
        """Finish the job as failed, before anything was exported."""
        with self._engine.begin() as conn:
            finished_at = self._finish(
                conn,
                claim,
                JobStatus.FAILED,
                error=error.as_json(),
                warnings=list(warnings),
                page_reports=[report.as_json() for report in page_reports],
            )
        metrics.job_finished(JobStatus.FAILED.value, claim.created_at, finished_at)
        metrics.job_failed(claim.stage.value, error.code)

    def forget_work(self, job_id: str) -> None:
        """Record that the work objects of a job that has ended are deleted."""
        with self._engine.begin() as conn:
            forget_work(conn, job_id)

    def hand_back(self, claim: Claim) -> None:
        """Queue the stage again at once, as if this attempt had not been made."""
        self._requeue(claim, claim.stage, attempts=claim.attempt - 1)

    def continue_export(self, claim: Claim) -> None:
        """Queue the export of the remaining outputs, with all attempts available again."""
        self._requeue(claim, Stage.EXPORT, attempts=0)

    def retry_later(self, claim: Claim, *, seconds: float) -> None:
        """Let nobody claim the stage for ``seconds``; then :meth:`recover` queues it."""
        with self._engine.begin() as conn:
            until = self._clock() + timedelta(seconds=seconds)
            self._update(conn, claim, claim_token=None, claim_expires_at=until)

    def wait_for(self, claim: Claim, dependency: Dependency) -> None:
        """Let the job wait until ``dependency`` is back, as if this attempt had not been made.

        :meth:`resume` then queues the stage again, or :meth:`claim_overdue` ends the wait.
        """
        engine_lost = dependency is Dependency.ENGINE
        with self._engine.begin() as conn:
            now = self._clock()
            self._update(
                conn,
                claim,
                claim_token=None,
                claim_expires_at=now + timedelta(seconds=MIN_WAIT_SECONDS),
                attempts=claim.attempt - 1,
                queued_at=now,
                waiting_for=dependency.value,
                outage_seen_at=now,
                engine_losses=claim.engine_losses + engine_lost,
            )

    def resume(self, available: Collection[Dependency]) -> None:
        """Queue the jobs that waited for something that is now ``available``."""
        jobs = jobs_table.c
        for row in self._waiting():
            if row.waiting_for not in available:
                continue
            now = self._clock()
            with self._engine.begin() as conn:
                resumed = conn.execute(
                    jobs_table.update()
                    .where(jobs.id == row.id, *_is_waiting(now))
                    .values(
                        waiting_for=None,
                        outage_seen_at=None,
                        claim_token=None,
                        claim_expires_at=None,
                        queued_at=now,
                    )
                )
            if resumed.rowcount:  # else another worker was faster, or the job has ended
                announce(self._queue, Stage(row.stage), row.id)

    def note_outage(self, unavailable: Collection[Dependency]) -> None:
        """Record that the jobs that wait for something ``unavailable`` still have to.

        Only outages that workers saw count towards :data:`MAX_WAIT_SECONDS`: a job must not
        fail because nobody was there to see that it could go on.
        """
        jobs = jobs_table.c
        for row in self._waiting():
            if row.waiting_for not in unavailable:
                continue
            now = self._clock()
            # An older release does not record it, and another host's clock can be ahead.
            unseen = max(0.0, (now - (row.outage_seen_at or now)).total_seconds())
            with self._engine.begin() as conn:
                conn.execute(
                    jobs_table.update()
                    .where(
                        jobs.id == row.id,
                        # Else another worker was faster.
                        jobs.outage_seen_at.is_not_distinct_from(row.outage_seen_at),
                        *_is_waiting(now),
                    )
                    .values(
                        outage_seen_at=now,
                        waited_seconds=row.waited_seconds + min(unseen, MAX_UNSEEN_SECONDS),
                    )
                )

    def _waiting(self) -> Sequence[Row[Any]]:
        """The jobs that wait for something, have done so for a moment, and nobody holds."""
        jobs = jobs_table.c
        with self._engine.connect() as conn:
            return conn.execute(
                select(
                    jobs.id,
                    jobs.stage,
                    jobs.waiting_for,
                    jobs.outage_seen_at,
                    jobs.waited_seconds,
                )
                .where(*_is_waiting(self._clock()))
                .order_by(jobs.queued_at)
            ).all()

    def recover(self) -> None:
        """Queue the unfinished jobs that no worker holds and that the queue has lost.

        These are the jobs of workers that died, jobs that could not be queued, and jobs
        whose time to be tried again has come.
        """
        now = self._clock()
        unqueued_since = now - timedelta(seconds=UNQUEUED_SECONDS)
        jobs = jobs_table.c
        with self._engine.connect() as conn:
            rows = conn.execute(
                select(jobs.id, jobs.stage)
                .where(
                    jobs.finished_at.is_(None),
                    jobs.expires_at > now,
                    jobs.waiting_for.is_(None),
                    or_(
                        jobs.claim_expires_at <= now,
                        and_(jobs.claim_expires_at.is_(None), jobs.queued_at <= unqueued_since),
                    ),
                )
                .order_by(jobs.queued_at)
            ).all()
        lost = [(Stage(row.stage), row.id) for row in rows]
        waiting = {stage: self._queue.waiting(stage) for stage in {stage for stage, _ in lost}}
        for stage, job_id in lost:
            if job_id not in waiting[stage]:
                announce(self._queue, stage, job_id)

    def _held(self, claim: Claim) -> tuple[ColumnElement[bool], ...]:
        """The conditions that only the claimed job meets, and only while the claim holds."""
        jobs = jobs_table.c
        return (
            jobs.id == claim.job_id,
            jobs.claim_token == claim.token,
            jobs.expires_at > self._clock(),
        )

    def _update(self, conn: Connection, claim: Claim, **values: Any) -> None:
        """Change the claimed job, or raise :class:`ClaimLostError`."""
        updated = conn.execute(
            jobs_table.update().where(*self._held(claim)).values(**values)
        )
        if updated.rowcount == 0:
            raise ClaimLostError(claim.job_id)

    def _claimed_row(self, conn: Connection, claim: Claim) -> Row[Any]:
        """The claimed job, or raise :class:`ClaimLostError`."""
        row = conn.execute(
            select(jobs_table).where(*self._held(claim))
        ).first()
        if row is None:
            raise ClaimLostError(claim.job_id)
        return row

    def _requeue(self, claim: Claim, stage: Stage, **values: Any) -> None:
        with self._engine.begin() as conn:
            self._update(
                conn,
                claim,
                stage=stage.value,
                claim_token=None,
                claim_expires_at=None,
                queued_at=self._clock(),
                **values,
            )
        announce(self._queue, stage, claim.job_id)

    def _finish(
        self, conn: Connection, claim: Claim, status: JobStatus, **values: Any
    ) -> datetime:
        """Record the job's end, for the caller to commit, and return when it was."""
        now = self._clock()
        self._update(
            conn,
            claim,
            status=status.value,
            claim_token=None,
            claim_expires_at=None,
            finished_at=now,
            waiting_for=None,
            **values,
        )
        record_webhook_delivery(conn, claim.job_id, now)
        return now


def _is_waiting(now: datetime) -> tuple[ColumnElement[bool], ...]:
    """The conditions that a job meets while it waits for something and nobody holds it."""
    jobs = jobs_table.c
    return (
        jobs.waiting_for.is_not(None),
        jobs.finished_at.is_(None),
        jobs.expires_at > now,
        jobs.claim_expires_at <= now,
    )


def delete_work(storage: StorageBackend, job_id: str) -> None:
    """Delete what the stages of a job passed on, and its checkpoints."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        for key_of in (page_bundle_key, parsed_document_key):
            storage.delete(key_of(job_id, attempt))
    storage.delete_all(checkpoint_prefix(job_id))


def forget_work(conn: Connection, job_id: str) -> None:
    """Clear what says that stages of the job have run: nothing they passed on is left.

    Garbage collection deletes the work objects of every job that has ended and still says so.
    """
    conn.execute(
        jobs_table.update()
        .where(jobs_table.c.id == job_id, jobs_table.c.finished_at.is_not(None))
        .values(attempts=0, pages_attempt=None, document_attempt=None)
    )


def _pending_outputs(row: Row[Any]) -> tuple[ArtifactKind, ...]:
    done = {*row.exported_outputs, *(failed["output"] for failed in row.failed_outputs)}
    return tuple(ArtifactKind(output) for output in row.outputs if output not in done)


def _expiry(now: datetime) -> datetime:
    return now + timedelta(seconds=CLAIM_SECONDS)
