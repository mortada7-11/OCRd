"""Add when a job's outage was last seen, how often it lost its engine, and what ingested it.

Jobs that are already ingested do not record the release, so their results are not reused.

Revision ID: 0010
Revises: 0009
"""

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("outage_seen_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "jobs", sa.Column("engine_losses", sa.Integer(), server_default=sa.text("0"), nullable=False)
    )
    op.add_column("jobs", sa.Column("ingest_release", sa.String(50), nullable=True))
