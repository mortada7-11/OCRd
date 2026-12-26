"""Add idempotency keys to jobs, and what is needed to share the results of identical ones.

Every artifact so far has a file of its own, named after it. Jobs so far do not record what
made their results, so those are never reused.

Revision ID: 0009
Revises: 0008
"""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("idempotency_key", sa.String(255), nullable=True))
    op.add_column("jobs", sa.Column("reuse_key", sa.String(64), nullable=True))
    op.add_column("jobs", sa.Column("pipeline_version", sa.String(200), nullable=True))
    op.create_index("ix_jobs_key_id_idempotency_key", "jobs", ["key_id", "idempotency_key"])
    op.create_index("ix_jobs_reuse_key", "jobs", ["reuse_key"])

    op.add_column("artifacts", sa.Column("object_id", sa.String(40), nullable=True))
    artifacts = sa.table("artifacts", sa.column("id"), sa.column("object_id"))
    op.execute(artifacts.update().values(object_id=artifacts.c.id))
    with op.batch_alter_table("artifacts") as table:
        table.alter_column("object_id", existing_type=sa.String(40), nullable=False)
    op.create_index("ix_artifacts_object_id", "artifacts", ["object_id"])

    pipeline = op.create_table(
        "pipeline",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("version", sa.String(200), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.bulk_insert(pipeline, [{"id": 1, "version": None}])
