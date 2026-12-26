"""Sharing the result of a completed job with later jobs for the same work.

A new job gets artifacts of its own that name the files of the original. ADR 0007 says why
the files are neither deleted too early nor kept for too long.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from sqlalchemy import Column, Connection, Integer, String, Table, select

from .artifacts import SHOW_FILENAME, ArtifactKind
from .database import metadata
from .job_queue import Stage
from .job_records import (
    Artifact,
    Job,
    JobStatus,
    artifact_values,
    artifacts_table,
    jobs_table,
    row_to_artifact,
    row_to_job,
    select_jobs,
)
from .uploads import Source

pipeline_table = Table(
    "pipeline",
    metadata,
    # The migration adds the only row, with ID 1.
    Column("id", Integer(), primary_key=True, autoincrement=False),
    # What the workers parse documents with now; null until one that can say so has started.
    Column("version", String(200), nullable=True),
)


def pipeline_version(release: str, engine_name: str, engine_version: str) -> str:
    """Changes whenever a document could give another result: with the release or the engine."""
    return f"{release}/{engine_name}/{engine_version}"


def set_current_pipeline(conn: Connection, version: str | None) -> None:
    """Let only results of this pipeline version be reused from now on, or none."""
    conn.execute(
        pipeline_table.update()
        .where(pipeline_table.c.version.is_distinct_from(version))
        .values(version=version)
    )


@dataclass(frozen=True, slots=True)
class Result:
    """What a completed job produced, for another job to reuse."""

    job: Job
    pipeline_version: str
    artifacts: tuple[Artifact, ...]

    def applied_to(self, job: Job, now: datetime) -> Job:
        """``job`` as if it had just finished with this result.

        It expires with the first of the files: sharing them never keeps them for longer.
        """
        return replace(
            job,
            status=JobStatus.COMPLETED,
            stage=Stage.EXPORT,
            pages_total=self.job.pages_total,
            pages_done=self.job.pages_done,
            warnings=self.job.warnings,
            page_reports=self.job.page_reports,
            started_at=now,
            finished_at=now,
            expires_at=min([job.expires_at, *(item.expires_at for item in self.artifacts)]),
        )

    def share_files(self, conn: Connection, job_id: str) -> None:
        """Give the job that reuses the result artifacts of its own, with the same files."""
        for artifact in self.artifacts:
            values = artifact_values(replace(artifact, job_id=job_id))
            conn.execute(
                artifacts_table.insert().values(id=f"art_{secrets.token_hex(16)}", **values)
            )


def reuse_key(
    source: Source,
    *,
    outputs: Sequence[ArtifactKind],
    language_hints: Sequence[str],
    pdfa: bool,
) -> str:
    """Identifies the document and everything about the job that its result depends on."""
    name = source.filename or ""
    if SHOW_FILENAME.isdisjoint(outputs):
        name = Path(name).suffix.lower()  # one that does not match the content gives a warning
    parts = [source.sha256, name, outputs, language_hints, pdfa]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def find_result(
    conn: Connection, reuse_key: str, max_pages: int, now: datetime
) -> Result | None:
    """The result of a completed job like this one, made by the pipeline that is in use now.

    Its job, and so its files, are not deleted before the transaction ends: deleting starts
    with an update of the job, which this lock holds up. By then the new artifacts are there
    for :func:`objects_in_use` to see. SQLite has no such locks, but the caller is already
    writing, so nobody else can.
    """
    jobs, artifacts = jobs_table.c, artifacts_table.c
    current = select(pipeline_table.c.version).scalar_subquery()
    donor = conn.scalar(
        select(jobs.id)
        .where(
            jobs.reuse_key == reuse_key,
            jobs.pipeline_version == current,
            jobs.status == JobStatus.COMPLETED.value,
            jobs.pages_total <= max_pages,
            jobs.expires_at > now,
        )
        .order_by(jobs.expires_at.desc())
        .limit(1)
        .with_for_update(read=True)
    )
    if donor is None:
        return None
    row = conn.execute(select_jobs().where(jobs.id == donor)).one()
    files = conn.execute(
        select(artifacts_table).where(artifacts.job_id == donor, artifacts.expires_at > now)
    )
    return Result(row_to_job(row), row.pipeline_version, tuple(map(row_to_artifact, files)))


def objects_in_use(conn: Connection, object_ids: Collection[str], now: datetime) -> set[str]:
    """Which of these stored files an artifact still needs.

    A file that is not among them can be deleted, if every artifact that the caller knows to
    have it had expired in the database before this transaction. No other can then get it:
    only a live artifact passes its file on (:func:`find_result`). When the last artifacts of
    a file expire simultaneously, at least one of the callers finds the file unused.
    """
    artifacts = artifacts_table.c
    query = select(artifacts.object_id).where(
        artifacts.object_id.in_(object_ids), artifacts.expires_at > now
    )
    return set(conn.scalars(query))
