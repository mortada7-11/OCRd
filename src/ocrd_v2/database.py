"""Service metadata database: SQLAlchemy engine, declared tables and schema migrations.

The schema changes only through the Alembic migrations in ``migrations/versions/``,
which :func:`upgrade_database` applies.

PostgreSQL is the production database (``postgresql+psycopg://...``, from the
``postgres`` extra); SQLite works for development and tests.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import URL, Connection, Engine, MetaData, create_engine, event, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.pool import NullPool
from sqlalchemy.types import DateTime, TypeDecorator

from .errors import ConfigurationError
from .secret_settings import secret_from_env

metadata = MetaData()
"""Where service tables are declared; :func:`service_metadata` returns it with all of them."""


Clock = Callable[[], datetime]
"""Tells the time, in UTC. Tests replace it to move time forward."""


def utc_now() -> datetime:
    return datetime.now(UTC)


LONG_AGO = datetime(1970, 1, 1, tzinfo=UTC)
"""The expiry time of what is deleted early. Unlike the current time, it is also past for a
transaction that read the clock a moment ago, and for a host whose clock is behind."""


class UtcDateTime(TypeDecorator[datetime]):
    """A timezone-aware UTC timestamp, also on SQLite (which stores naive values)."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: object) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("timestamps must be timezone-aware")
        return value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect: object) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def database_url_from_env(environ: Mapping[str, str] | None = None) -> str:
    """``OCRD_DATABASE_URL``, with the password from ``OCRD_DATABASE_PASSWORD`` if that is set.

    Raises :class:`ConfigurationError` when the URL is unset, or if there are two passwords.
    """
    env = os.environ if environ is None else environ
    database_url = env.get("OCRD_DATABASE_URL", "").strip()
    if not database_url:
        raise ConfigurationError(
            "Set OCRD_DATABASE_URL, e.g. postgresql+psycopg://user:password@host/ocrd."
        )
    password = secret_from_env(env, "OCRD_DATABASE_PASSWORD")
    if not password:
        return database_url
    url = _parsed(database_url)
    if url.password is not None:
        raise ConfigurationError(
            "OCRD_DATABASE_URL already has a password; remove it there, or unset"
            " OCRD_DATABASE_PASSWORD and OCRD_DATABASE_PASSWORD_FILE."
        )
    return url.set(password=password).render_as_string(hide_password=False)


def _parsed(database_url: str) -> URL:
    """The parts of ``database_url``, unless its password would end up in the wrong ones.

    The errors of the parser are not repeated, because they can quote a part of the password. So
    can those of the driver, which name the host: the parser ends the password at the first ``@``.
    """
    try:
        url = make_url(database_url)
        after_username = database_url.partition("://")[2].partition(":")[2]
        address, _, options = after_username.partition("@")[2].partition("?")
        # The value of an option may have an @, such as the path of a certificate.
        usable = url.password is None or "@" not in address + options.partition("=")[0]
    except (ArgumentError, ValueError):  # the latter if the port is not a number
        usable = False
    if not usable:
        raise ConfigurationError(
            "OCRD_DATABASE_URL is not a usable database URL, such as"
            " postgresql+psycopg://user:password@host/ocrd. Percent-encode special characters in"
            " the password, for example @ as %40, or set OCRD_DATABASE_PASSWORD instead."
        )
    return url


_POSTGRESQL_TIMEOUTS = {
    "connect_timeout": 10,
    "keepalives_idle": 30,
    "keepalives_interval": 10,
    "keepalives_count": 3,
    "tcp_user_timeout": 60_000,  # milliseconds
}
"""How soon a server that has vanished is noticed. By default that takes many minutes, during
which whoever uses the connection hangs. A slow query is not affected."""


def connect(database_url: str | URL, *, pooled: bool = True) -> Engine:
    """An engine for ``database_url``, raising :class:`ConfigurationError` if it is unusable.

    Unless it is ``pooled``, it opens a new connection each time and closes it after use.
    Its errors do not quote query parameters, which hold signing secrets and key hashes.
    """
    url = _parsed(database_url) if isinstance(database_url, str) else database_url
    try:
        timeouts = _POSTGRESQL_TIMEOUTS if url.get_backend_name() == "postgresql" else {}
        # The operator can set others in the URL, which these would override.
        defaults = {name: value for name, value in timeouts.items() if name not in url.query}
        engine = create_engine(
            url,
            hide_parameters=True,
            connect_args=defaults,
            poolclass=None if pooled else NullPool,
        )
    except (ArgumentError, ImportError) as exc:
        raise ConfigurationError(f"OCRD_DATABASE_URL is not usable: {exc}") from None
    if engine.dialect.name == "sqlite":
        event.listen(engine, "connect", _sqlite_pragmas)
    return engine


def _sqlite_pragmas(dbapi_connection, connection_record) -> None:  # type: ignore[no-untyped-def]
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.close()


def service_metadata() -> MetaData:
    """The declared service tables: what the latest migration must produce."""
    # Importing the modules that declare tables registers them on ``metadata``.
    from . import api_keys, job_records, result_reuse, uploads, webhooks  # noqa: F401

    return metadata


@contextmanager
def migration_connection(database_url: str) -> Iterator[Connection]:
    """A connection for running migrations, in one transaction that a failure rolls back whole."""
    engine = connect(database_url)
    if engine.dialect.name == "sqlite":
        event.listen(engine, "connect", _sqlite_migration_mode)
        event.listen(engine, "begin", _sqlite_begin)
    try:
        with engine.begin() as conn:
            yield conn
    finally:
        engine.dispose()


def _sqlite_migration_mode(dbapi_connection, connection_record) -> None:  # type: ignore[no-untyped-def]
    # Python's driver would commit each schema change by itself; :func:`_sqlite_begin` takes over.
    dbapi_connection.isolation_level = None
    # Alembic changes constraints by rebuilding the table, which drops one that rows may
    # reference. SQLite ignores this setting inside a transaction, so it is made here.
    dbapi_connection.execute("PRAGMA foreign_keys=OFF")


def _sqlite_begin(conn: Connection) -> None:
    conn.exec_driver_sql("BEGIN IMMEDIATE")


def upgrade_database(database_url: str) -> None:
    """Apply every pending migration to the database at ``database_url``.

    Raises :class:`ConfigurationError` if a newer version already upgraded it further.
    """
    config = _alembic_config()
    with migration_connection(database_url) as conn:
        _refuse_newer_schema(_current_revision(conn), ScriptDirectory.from_config(config))
        config.attributes["connection"] = conn
        command.upgrade(config, "head")


def open_database(database_url: str) -> Engine:
    """An engine for ``database_url``, whose schema must be at the latest revision.

    Never changes the schema; raises :class:`ConfigurationError` if it needs
    :func:`upgrade_database`. The caller disposes of the engine.
    """
    engine = connect(database_url)
    try:
        with engine.connect() as conn:
            current = _current_revision(conn)
        script = ScriptDirectory.from_config(_alembic_config())
        _refuse_newer_schema(current, script)
        latest = script.get_current_head()
        if current != latest:
            raise ConfigurationError(
                f"The database schema is at revision {current or 'none'}, but this version of"
                f" OCRd needs {latest}. Run `ocrd-v2 db upgrade`."
            )
    except BaseException:
        engine.dispose()
        raise
    return engine


def _alembic_config() -> Config:
    config = Config()
    config.set_main_option("script_location", "ocrd_v2:migrations")
    return config


def _current_revision(conn: Connection) -> str | None:
    """The revision the database is at, or None if no migration has run on it."""
    return MigrationContext.configure(conn).get_current_revision()


def _refuse_newer_schema(current: str | None, script: ScriptDirectory) -> None:
    """Raise :class:`ConfigurationError` if this version has no migration ``current``.

    Alembic would fail too, but without saying that a newer version is involved.
    """
    if current is not None and current not in {known.revision for known in script.walk_revisions()}:
        raise ConfigurationError(
            f"The database schema is at revision {current}, which this version of OCRd does not"
            " know: a newer version of OCRd upgraded it. Install that version; `ocrd-v2 db"
            " upgrade` cannot go back."
        )
