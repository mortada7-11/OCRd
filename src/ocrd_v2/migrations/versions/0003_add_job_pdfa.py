"""Add the PDF/A option to jobs; the jobs already there did not ask for it.

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "jobs", sa.Column("pdfa", sa.Boolean(), server_default=sa.false(), nullable=False)
    )
