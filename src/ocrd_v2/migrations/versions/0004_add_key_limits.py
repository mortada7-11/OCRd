"""Add per-key limit overrides.

Revision ID: 0004
Revises: 0003
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("api_keys", sa.Column("requests_per_minute", sa.BigInteger(), nullable=True))
    op.add_column("api_keys", sa.Column("upload_bytes", sa.BigInteger(), nullable=True))
    op.add_column("api_keys", sa.Column("pages_per_document", sa.BigInteger(), nullable=True))
    op.add_column("api_keys", sa.Column("concurrent_jobs", sa.BigInteger(), nullable=True))
    op.add_column("api_keys", sa.Column("storage_bytes", sa.BigInteger(), nullable=True))
    op.add_column("jobs", sa.Column("max_pages", sa.BigInteger(), nullable=True))
