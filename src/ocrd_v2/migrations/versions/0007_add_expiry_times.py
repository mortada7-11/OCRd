"""Add expiry times to sources, jobs and artifacts.

What is already there gets the longest time allowed, seven days from when its source was
created. Older documents are therefore deleted soon after the upgrade.

Revision ID: 0007
Revises: 0006
"""

from datetime import UTC, timedelta

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

_TABLES = ("sources", "jobs", "artifacts")


def upgrade() -> None:
    for name in _TABLES:
        op.add_column(name, sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
    _fill()
    for name in _TABLES:
        with op.batch_alter_table(name) as table:
            table.alter_column(
                "expires_at", existing_type=sa.DateTime(timezone=True), nullable=False
            )
        op.create_index(f"ix_{name}_expires_at", name, ["expires_at"])


def _fill() -> None:
    def time(name: str) -> sa.ColumnClause:
        return sa.column(name, sa.DateTime(timezone=True))

    sources = sa.table("sources", sa.column("id"), time("created_at"), time("expires_at"))
    jobs = sa.table("jobs", sa.column("id"), sa.column("source_id"), time("expires_at"))
    artifacts = sa.table("artifacts", sa.column("job_id"), time("expires_at"))
    conn = op.get_bind()
    for source_id, created in conn.execute(sa.select(sources.c.id, sources.c.created_at)).all():
        if created.tzinfo is not None:
            # In the session's time zone, seven days are an hour more or less when clocks change.
            created = created.astimezone(UTC)
        expires = {"expires_at": created + timedelta(days=7)}
        conn.execute(sources.update().where(sources.c.id == source_id).values(expires))
    # All at once: jobs cannot be looked up by their source yet, so each source would read them all.
    of_the_source = sa.select(sources.c.expires_at).where(sources.c.id == jobs.c.source_id)
    conn.execute(jobs.update().values(expires_at=of_the_source.scalar_subquery()))
    of_the_job = sa.select(jobs.c.expires_at).where(jobs.c.id == artifacts.c.job_id)
    conn.execute(artifacts.update().values(expires_at=of_the_job.scalar_subquery()))
