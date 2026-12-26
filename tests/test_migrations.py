"""Schema migrations: ``ocrd-v2 db upgrade`` and the commands that need an upgraded database."""

import hashlib
from datetime import UTC, datetime, timedelta

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from api_helpers import BOOTSTRAP, bearer, write_env_file
from fastapi.testclient import TestClient
from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    ForeignKey,
    MetaData,
    String,
    Table,
    inspect,
    select,
    text,
)

from ocrd_v2.api import ApiSettings, create_app
from ocrd_v2.cli import main
from ocrd_v2.database import connect, migration_connection, service_metadata
from ocrd_v2.errors import ConfigurationError


@pytest.fixture
def upgrade(empty_database_url, monkeypatch):
    """Run ``ocrd-v2 db upgrade`` on the test database and return its exit status."""
    monkeypatch.setenv("OCRD_DATABASE_URL", empty_database_url)
    return lambda: main(["db", "upgrade"])


@pytest.fixture
def database(empty_database_url):
    """An engine on the test database, to set up and inspect what the service left in it."""
    engine = connect(empty_database_url)
    yield engine
    engine.dispose()


def schema_differences(engine) -> list:
    """What Alembic would still change to make the database match the declared tables."""
    with engine.connect() as conn:
        return compare_metadata(MigrationContext.configure(conn), service_metadata())


def test_upgrading_an_empty_database_creates_the_declared_schema(upgrade, database):
    assert schema_differences(database) != []

    assert upgrade() == 0

    assert schema_differences(database) == []


def test_upgrade_reads_its_database_from_an_env_file(
    empty_database_url, database, tmp_path, clean_environ
):
    env_file = write_env_file(tmp_path / ".env", OCRD_DATABASE_URL=empty_database_url)

    assert main(["db", "upgrade", "--env-file", str(env_file)]) == 0

    assert schema_differences(database) == []


@pytest.fixture
def start_api(empty_database_url, storage_dir):
    """Create the API application on the test database, as ``ocrd-v2 serve`` does."""
    settings = ApiSettings(
        database_url=empty_database_url,
        redis_url="redis://unused.invalid",
        storage=storage_dir,
    )
    return lambda: create_app(settings)


def test_the_api_refuses_a_database_that_was_not_upgraded_and_leaves_it_alone(start_api, database):
    with pytest.raises(ConfigurationError, match="ocrd-v2 db upgrade"):
        start_api()

    assert inspect(database).get_table_names() == []


def test_create_admin_refuses_a_database_that_was_not_upgraded(
    empty_database_url, database, monkeypatch, capsys
):
    monkeypatch.setenv("OCRD_DATABASE_URL", empty_database_url)

    assert main(["keys", "create-admin"]) == 1

    assert "ocrd-v2 db upgrade" in capsys.readouterr().err
    assert inspect(database).get_table_names() == []


# The tables as releases without migrations created them at startup. This is a record
# of the past: do not change it when the schema changes.
UNVERSIONED = MetaData()
UNVERSIONED_KEYS = Table(
    "api_keys",
    UNVERSIONED,
    Column("id", String(32), primary_key=True),
    Column("name", String(200), nullable=False),
    Column("prefix", String(12), nullable=False, unique=True),
    Column("secret_hash", String(64), nullable=False),
    Column("scopes", String(100), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("rotated_at", DateTime(timezone=True), nullable=True),
    Column("revoked_at", DateTime(timezone=True), nullable=True),
)
UNVERSIONED_UPLOADS = Table(
    "uploads",
    UNVERSIONED,
    Column("id", String(40), primary_key=True),
    Column("key_id", String(32), ForeignKey("api_keys.id"), nullable=False),
    Column("source_id", String(40), nullable=False, unique=True),
    Column("filename", String(255), nullable=True),
    Column("size_bytes", BigInteger(), nullable=False),
    Column("sha256", String(64), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("finalized_at", DateTime(timezone=True), nullable=True),
)
UNVERSIONED_SOURCES = Table(
    "sources",
    UNVERSIONED,
    Column("id", String(40), primary_key=True),
    Column("key_id", String(32), ForeignKey("api_keys.id"), nullable=False),
    Column("filename", String(255), nullable=True),
    Column("mime", String(100), nullable=False),
    Column("size_bytes", BigInteger(), nullable=False),
    Column("sha256", String(64), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)


def store_key(engine) -> None:
    """Store the admin key whose token is ``BOOTSTRAP``."""
    with engine.begin() as conn:
        conn.execute(
            UNVERSIONED_KEYS.insert().values(
                id="key_0123456789abcdef",
                name="ops",
                prefix="0123456789ab",
                secret_hash=hashlib.sha256(BOOTSTRAP.encode()).hexdigest(),
                scopes="admin",
                created_at=datetime(2026, 12, 1, tzinfo=UTC),
            )
        )


def test_a_ticket_10_database_is_adopted_with_its_keys(upgrade, start_api, database):
    UNVERSIONED_KEYS.create(database)
    store_key(database)
    with pytest.raises(ConfigurationError, match="ocrd-v2 db upgrade"):
        start_api()

    assert upgrade() == 0

    assert schema_differences(database) == []
    with TestClient(start_api()) as client:
        response = client.get("/v1/admin/keys", headers=bearer(BOOTSTRAP))
    assert response.status_code == 200
    [key] = response.json()["keys"]
    assert (key["id"], key["name"], key["scopes"]) == ("key_0123456789abcdef", "ops", ["admin"])


def test_an_unversioned_database_with_uploads_is_adopted_with_its_rows(upgrade, database):
    UNVERSIONED.create_all(database)
    store_key(database)
    owned = {"key_id": "key_0123456789abcdef", "size_bytes": 3, "sha256": "a" * 64}
    owned |= {"created_at": datetime(2026, 12, 2, tzinfo=UTC)}
    with database.begin() as conn:
        conn.execute(UNVERSIONED_UPLOADS.insert().values(id="upl_1", source_id="src_1", **owned))
        conn.execute(UNVERSIONED_SOURCES.insert().values(id="src_1", mime="image/png", **owned))

    assert upgrade() == 0

    assert schema_differences(database) == []
    with database.connect() as conn:
        assert conn.scalars(select(UNVERSIONED_KEYS.c.name)).all() == ["ops"]
        assert conn.scalars(select(UNVERSIONED_UPLOADS.c.id)).all() == ["upl_1"]
        assert conn.scalars(select(UNVERSIONED_SOURCES.c.id)).all() == ["src_1"]


def upgrade_to(revision: str, database_url: str) -> None:
    """Bring the database to where an older version left it."""
    with migration_connection(database_url) as conn:
        config = Config()
        config.set_main_option("script_location", "ocrd_v2:migrations")
        config.attributes["connection"] = conn
        command.upgrade(config, revision)


def store_job(database, created_at: datetime) -> str:
    """Store a queued job for the key of :func:`store_key`, and return its ID."""
    owned = {"key_id": "key_0123456789abcdef", "created_at": created_at}
    source = {"id": "src_1", "mime": "image/png", "size_bytes": 3, "sha256": "a" * 64}
    job_id = "job_" + "1" * 32
    job = {"id": job_id, "source_id": "src_1", "status": "queued", "stage": "ingest"}
    job |= {"outputs": ["pdf_searchable"], "queued_at": created_at, "pages_done": 0, "attempts": 0}
    empty = ("language_hints", "warnings", "page_reports", "exported_outputs", "failed_outputs")
    job |= {name: [] for name in empty}
    # As the database has them now, not as this version declares them.
    tables = MetaData()
    tables.reflect(database, only=["sources", "jobs"])
    with database.begin() as conn:
        conn.execute(tables.tables["sources"].insert().values(**source, **owned))
        conn.execute(tables.tables["jobs"].insert().values(**job, **owned))
    return job_id


def test_jobs_from_before_the_pdfa_option_did_not_ask_for_it(
    upgrade, empty_database_url, start_api, database
):
    upgrade_to("0002", empty_database_url)
    store_key(database)
    job_id = store_job(database, datetime.now(UTC))

    assert upgrade() == 0

    assert schema_differences(database) == []
    with TestClient(start_api()) as client:
        response = client.get(f"/v1/jobs/{job_id}", headers=bearer(BOOTSTRAP))
    assert response.status_code == 200
    assert (response.json()["outputs"], response.json()["pdfa"]) == (["pdf_searchable"], False)


def test_what_was_there_before_expiry_times_expires_seven_days_after_its_source(
    upgrade, empty_database_url, database
):
    upgrade_to("0006", empty_database_url)
    store_key(database)
    created_at = datetime(2026, 12, 2, 10, 30, tzinfo=UTC)
    job_id = store_job(database, created_at)
    old = MetaData()
    old.reflect(database, only=["artifacts"])
    artifact = {"id": "art_1", "job_id": job_id, "kind": "txt", "filename": "document.txt"}
    artifact |= {"content_type": "text/plain", "size_bytes": 3, "sha256": "a" * 64}
    with database.begin() as conn:
        artifact["created_at"] = created_at + timedelta(days=2)
        conn.execute(old.tables["artifacts"].insert().values(**artifact))

    assert upgrade() == 0

    assert schema_differences(database) == []
    tables = service_metadata().tables
    with database.connect() as conn:
        for name in ("sources", "jobs", "artifacts"):
            expires_at = conn.scalars(select(tables[name].c.expires_at)).all()
            assert expires_at == [datetime(2026, 12, 9, 10, 30, tzinfo=UTC)]


def test_expiry_times_do_not_follow_the_clock_changes_of_the_database_session(
    upgrade, empty_database_url, database, monkeypatch
):
    if database.dialect.name != "postgresql":
        pytest.skip("only PostgreSQL has a session time zone")
    in_paris = "options=-ctimezone%3DEurope/Paris"
    monkeypatch.setenv("OCRD_DATABASE_URL", f"{empty_database_url}?{in_paris}")
    upgrade_to("0006", empty_database_url)
    store_key(database)
    store_job(database, datetime(2026, 10, 20, 10, 30, tzinfo=UTC))  # summer time ends on the 25th

    assert upgrade() == 0

    tables = service_metadata().tables
    with database.connect() as conn:
        for name in ("sources", "jobs"):
            expires_at = conn.scalars(select(tables[name].c.expires_at)).all()
            assert expires_at == [datetime(2026, 10, 27, 10, 30, tzinfo=UTC)]


def test_artifacts_from_before_shared_files_keep_their_own(upgrade, empty_database_url, database):
    upgrade_to("0007", empty_database_url)
    store_key(database)
    times = {"created_at": datetime.now(UTC), "expires_at": datetime.now(UTC) + timedelta(days=7)}
    old = MetaData()
    old.reflect(database, only=["sources", "jobs", "artifacts"])
    source = {"id": "src_1", "key_id": "key_0123456789abcdef", "mime": "image/png"}
    source |= {"size_bytes": 3, "sha256": "a" * 64}
    job = {"id": "job_1", "key_id": "key_0123456789abcdef", "source_id": "src_1"}
    job |= {"status": "completed", "stage": "export", "outputs": ["txt"], "pages_done": 1}
    job |= {"attempts": 0, "queued_at": times["created_at"]}
    empty = ("language_hints", "warnings", "page_reports", "exported_outputs", "failed_outputs")
    job |= {name: [] for name in empty}
    artifact = {"job_id": "job_1", "kind": "txt", "filename": "document.txt"}
    artifact |= {"content_type": "text/plain", "size_bytes": 3, "sha256": "a" * 64}
    with database.begin() as conn:
        conn.execute(old.tables["sources"].insert().values(**source, **times))
        conn.execute(old.tables["jobs"].insert().values(**job, **times))
        for artifact_id in ("art_1", "art_2"):
            conn.execute(old.tables["artifacts"].insert().values(id=artifact_id, **artifact, **times))

    assert upgrade() == 0

    assert schema_differences(database) == []
    artifacts = service_metadata().tables["artifacts"].c
    with database.connect() as conn:
        rows = conn.execute(select(artifacts.id, artifacts.object_id).order_by(artifacts.id)).all()
    assert [tuple(row) for row in rows] == [("art_1", "art_1"), ("art_2", "art_2")]


def test_a_job_that_waits_during_the_upgrade_keeps_its_waiting_time(
    upgrade, empty_database_url, database
):
    upgrade_to("0006", empty_database_url)
    store_key(database)
    store_job(database, datetime.now(UTC))
    upgrade_to("0009", empty_database_url)
    with database.begin() as conn:
        conn.execute(text("UPDATE jobs SET waiting_for = 'engine', waited_seconds = 60"))

    assert upgrade() == 0

    assert schema_differences(database) == []
    jobs = service_metadata().tables["jobs"].c
    with database.connect() as conn:
        row = conn.execute(select(jobs.outage_seen_at, jobs.waited_seconds, jobs.engine_losses)).one()
    assert tuple(row) == (None, 60, 0)


def test_upgrading_again_changes_nothing(upgrade, start_api, database):
    assert upgrade() == 0
    store_key(database)

    assert upgrade() == 0

    with TestClient(start_api()) as client:
        assert client.get("/v1/admin/keys", headers=bearer(BOOTSTRAP)).status_code == 200


def test_a_failed_migration_leaves_no_partial_changes(upgrade, empty_database_url, database):
    """Otherwise a retry would run into the changes the failed attempt left behind."""
    assert upgrade() == 0

    with pytest.raises(RuntimeError, match="halfway"):
        with migration_connection(empty_database_url) as conn:
            conn.execute(text("ALTER TABLE api_keys ADD COLUMN rate_limit INTEGER"))
            conn.execute(text("UPDATE alembic_version SET version_num = '0002'"))
            raise RuntimeError("halfway")

    assert schema_differences(database) == []
    assert upgrade() == 0


def test_a_migration_can_rebuild_a_table_that_other_rows_reference(
    upgrade, empty_database_url, database
):
    """SQLite can only change a constraint by copying the table and dropping the original."""
    assert upgrade() == 0
    store_key(database)
    with database.begin() as conn:
        conn.execute(
            UNVERSIONED_UPLOADS.insert().values(
                id="upl_1",
                key_id="key_0123456789abcdef",
                source_id="src_1",
                size_bytes=3,
                sha256="a" * 64,
                created_at=datetime(2026, 12, 2, tzinfo=UTC),
            )
        )

    with migration_connection(empty_database_url) as conn:
        operations = Operations(MigrationContext.configure(conn))
        with operations.batch_alter_table("api_keys") as batch:
            batch.create_check_constraint("named", "name <> ''")

    checks = inspect(database).get_check_constraints("api_keys")
    assert [check["name"] for check in checks] == ["named"]
    with database.connect() as conn:
        assert conn.scalars(select(UNVERSIONED_UPLOADS.c.key_id)).all() == ["key_0123456789abcdef"]
        assert conn.scalars(select(UNVERSIONED_KEYS.c.id)).all() == ["key_0123456789abcdef"]


def test_a_database_upgraded_by_a_newer_version_is_refused(upgrade, start_api, database, capsys):
    assert upgrade() == 0
    with database.begin() as conn:
        conn.execute(text("UPDATE alembic_version SET version_num = 'from-the-future'"))

    with pytest.raises(ConfigurationError, match="newer version of OCRd"):
        start_api()
    assert upgrade() == 1

    assert "newer version of OCRd" in capsys.readouterr().err
