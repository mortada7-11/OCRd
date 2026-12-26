"""Add what a job waits for, and how long it has waited.

Revision ID: 0008
Revises: 0007
"""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("waiting_for", sa.String(20), nullable=True))
    op.add_column(
        "jobs", sa.Column("waited_seconds", sa.Float(), server_default=sa.text("0"), nullable=False)
    )
