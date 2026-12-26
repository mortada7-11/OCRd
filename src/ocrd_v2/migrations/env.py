"""Alembic environment: runs the migrations in ``versions/``.

``upgrade_database`` passes the connection to use. The ``alembic`` command, which
developers use to write a migration, passes none and gets ``OCRD_DATABASE_URL``.
"""

from typing import Any, Literal

from alembic import context
from sqlalchemy import Connection

from ocrd_v2.database import (
    UtcDateTime,
    database_url_from_env,
    migration_connection,
    service_metadata,
)


def _render_item(type_: str, obj: Any, autogen_context: Any) -> str | Literal[False]:
    """Write our column type as the plain SQLAlchemy type, so migrations never import service code."""
    if type_ == "type" and isinstance(obj, UtcDateTime):
        return "sa.DateTime(timezone=True)"
    return False


def _run(connection: Connection) -> None:
    context.configure(
        connection=connection, target_metadata=service_metadata(), render_item=_render_item
    )
    with context.begin_transaction():
        context.run_migrations()


_connection = context.config.attributes.get("connection")
if _connection is not None:
    _run(_connection)
else:
    with migration_connection(database_url_from_env()) as _connection:
        _run(_connection)
