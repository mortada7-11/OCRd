"""Add an index for finding the jobs of a source, and until when a URL can store an upload.

URLs from before the upgrade are not recorded. They work for two minutes at most.

Revision ID: 0011
Revises: 0010
"""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_jobs_source_id", "jobs", ["source_id"])
    op.add_column("uploads", sa.Column("presigned_until", sa.DateTime(timezone=True), nullable=True))
