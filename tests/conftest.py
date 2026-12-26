"""Fixtures shared by the HTTP contract tests and the migration tests."""

import asyncio
import contextlib
import logging
import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta

import pytest
from api_helpers import BOOTSTRAP, bearer, create_key


@pytest.fixture
def empty_database_url(tmp_path):
    """A fresh SQLite database, or the empty test database in ``OCRD_TEST_DATABASE_URL``.

    Set ``OCRD_TEST_DATABASE_URL=postgresql+psycopg://...`` to run against PostgreSQL;
    its service tables and migration history are dropped after each test.
    """
    url = os.environ.get("OCRD_TEST_DATABASE_URL")
    if not url:
        yield f"sqlite:///{(tmp_path / 'ocrd.db').as_posix()}"
        return
    from sqlalchemy import text

    from ocrd_v2.database import connect, service_metadata

    yield url
    engine = connect(url)
    with engine.begin() as conn:
        service_metadata().drop_all(conn)
        conn.execute(text("DROP TABLE IF EXISTS alembic_version"))
    engine.dispose()


@pytest.fixture
def database_url(empty_database_url):
    """The test database, upgraded to the latest schema as an operator would before starting."""
    from ocrd_v2.database import upgrade_database

    upgrade_database(empty_database_url)
    return empty_database_url


@pytest.fixture
def clean_environ(monkeypatch):
    """No OCRD_ service settings in the environment, and none left behind by the test."""
    saved = dict(os.environ)
    for name in (
        "OCRD_DATABASE_URL", "OCRD_REDIS_URL", "OCRD_STORAGE_BACKEND", "OCRD_STORAGE_DIR",
        "OCRD_BOOTSTRAP_ADMIN_KEY", "OCRD_WEBHOOK_ALLOWED_NETWORKS", "OCRD_ENVIRONMENT",
        "CACHE_TTL_DAYS",
        "OCRD_OFFICE_CONVERSION", "OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_PROTOCOL",
        "OCRD_WEB_API_URL", "OCRD_WEB_API_KEY", "OCRD_WEB_ADMIN_USERNAME",
        "OCRD_WEB_ADMIN_PASSWORD", "OCRD_WEB_COOKIE_SECURE",
        "OCRD_MCP_API_URL", "OCRD_MCP_MAX_INLINE_BYTES",
        "OCRD_DATABASE_PASSWORD", "OCRD_DATABASE_PASSWORD_FILE", "OCRD_BOOTSTRAP_ADMIN_KEY_FILE",
        "OCRD_WEB_API_KEY_FILE", "OCRD_WEB_ADMIN_PASSWORD_FILE",
    ):
        monkeypatch.delenv(name, raising=False)
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def storage_dir(tmp_path):
    return tmp_path / "storage"


@pytest.fixture
def settings(database_url, storage_dir):
    from ocrd_v2.api import ApiSettings

    return ApiSettings(
        database_url=database_url,
        redis_url="redis://unused.invalid",  # ``client`` uses ``redis_client`` instead
        storage=storage_dir,
        bootstrap_admin_key=BOOTSTRAP,
    )


@pytest.fixture
def redis_client():
    """An in-memory Redis, or the empty test database in ``OCRD_TEST_REDIS_URL``.

    Set ``OCRD_TEST_REDIS_URL=redis://...`` to run against Redis or Valkey; that
    database is flushed after each test.
    """
    url = os.environ.get("OCRD_TEST_REDIS_URL")
    if not url:
        import fakeredis

        yield fakeredis.FakeRedis()
        return
    import redis

    with redis.Redis.from_url(url) as connection:
        assert connection.dbsize() == 0, "OCRD_TEST_REDIS_URL must name an empty database"
        yield connection
        connection.flushdb()


@pytest.fixture
def queue(redis_client):
    from ocrd_v2.job_queue import RedisJobQueue

    return RedisJobQueue(redis_client)


@pytest.fixture
def client(settings, queue, redis_client):
    from fastapi.testclient import TestClient

    from ocrd_v2.api import create_app
    from ocrd_v2.rate_limiter import RateLimiter

    app = create_app(settings, queue=queue, rate_limiter=RateLimiter(redis_client))
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def app_headers(client):
    return bearer(create_key(client, "invoice-app", ["parse", "read"])["token"])


class Clock:
    """The workers' clock, which a test can move forward.

    It ignores changes to the system clock, which WSL sets back by seconds now and then.
    """

    def __init__(self) -> None:
        self.offset = timedelta(0)
        self._start = datetime.now(UTC) - timedelta(seconds=time.monotonic())

    def __call__(self) -> datetime:
        return self._start + timedelta(seconds=time.monotonic()) + self.offset

    def advance(self, **duration) -> None:
        self.offset += timedelta(**duration)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def new_worker(client, database_url, storage_dir, queue, clock):
    """Start a worker the way a separate process would, on the API's database, storage and queue."""
    from ocrd_v2 import FixtureEngine, IngestLimits
    from ocrd_v2.database import open_database
    from ocrd_v2.job_claims import JobClaims
    from ocrd_v2.storage import LocalStorage
    from ocrd_v2.worker import CPU_STAGES, GPU_STAGES, Worker

    databases = []

    def new_worker(stages=CPU_STAGES + GPU_STAGES, engine=None, storage=None, **options) -> Worker:
        database = open_database(database_url)
        databases.append(database)
        storage = storage or LocalStorage(storage_dir)
        claims = JobClaims(database, queue, clock=clock)
        engine = engine or FixtureEngine()
        options = {"limits": IngestLimits()} | options
        return Worker(claims, storage, queue, stages=stages, engine=engine, **options)

    yield new_worker
    for database in databases:
        database.dispose()


@pytest.fixture
def look_often(monkeypatch):
    """Let running workers look every 10 ms at their dependencies and at the jobs nobody holds."""
    for name in ("_POLL_SECONDS", "_CHECK_SECONDS", "_OUTAGE_SECONDS"):
        monkeypatch.setattr(f"ocrd_v2.dependency_watch.{name}", 0.01)
    for name in ("_POLL_SECONDS", "_OUTAGE_SECONDS", "_RECOVER_SECONDS"):
        monkeypatch.setattr(f"ocrd_v2.worker.{name}", 0.01)


@pytest.fixture(scope="session")
def s3_endpoint(tmp_path_factory):
    """The URL of a real S3-compatible server; skips the test when there is none."""
    from s3_server import running_server

    with running_server(tmp_path_factory.mktemp("rustfs")) as endpoint_url:
        yield endpoint_url


@pytest.fixture
def s3_settings(s3_endpoint, monkeypatch):
    """Settings for an empty bucket, with the credentials in the environment."""
    from s3_server import ACCESS_KEY, SECRET_KEY, new_bucket

    from ocrd_v2.s3_storage import S3Settings

    monkeypatch.setenv("AWS_ACCESS_KEY_ID", ACCESS_KEY)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", SECRET_KEY)
    with new_bucket(s3_endpoint) as bucket:
        yield S3Settings(bucket=bucket, endpoint_url=s3_endpoint, path_style=True)


@pytest.fixture(params=["local", "s3"])
def storage_settings(request, storage_dir):
    return storage_dir if request.param == "local" else request.getfixturevalue("s3_settings")


@pytest.fixture
def stored(storage_settings, request):
    """List the keys of everything in storage."""
    if storage_settings == request.getfixturevalue("storage_dir"):
        return lambda: sorted(
            path.relative_to(storage_settings).as_posix()
            for path in storage_settings.rglob("*")
            if path.is_file()
        )
    from s3_server import s3_client

    client = s3_client(storage_settings.endpoint_url)

    def stored() -> list[str]:
        reply = client.list_objects_v2(Bucket=storage_settings.bucket)
        return [item["Key"] for item in reply.get("Contents", [])]

    return stored


@pytest.fixture
def worker_environ(clean_environ, monkeypatch, database_url, storage_dir):
    """The settings of ``ocrd-v2 worker``, in the environment."""
    monkeypatch.setenv("OCRD_DATABASE_URL", database_url)
    monkeypatch.setenv("OCRD_REDIS_URL", "redis://unused.invalid")
    monkeypatch.setenv("OCRD_STORAGE_DIR", str(storage_dir))
    # Not every machine that runs the tests has LibreOffice.
    monkeypatch.setenv("OCRD_OFFICE_CONVERSION", "optional")


@pytest.fixture(scope="session")
def span_exporter():
    """Collects every finished span. A process can set only one tracer provider."""
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    provider = trace.get_tracer_provider()
    if not isinstance(provider, TracerProvider):
        provider = TracerProvider()
        trace.set_tracer_provider(provider)
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return exporter


@pytest.fixture
def spans(span_exporter):
    """The spans that finish during the test."""
    span_exporter.clear()
    return span_exporter


@pytest.fixture
def log_lines():
    """The structured log lines written during the test, as the service formats them."""
    from ocrd_v2.telemetry.logs import JsonFormatter

    lines: list[str] = []

    class Handler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(self.format(record))

    handler = Handler()
    handler.setFormatter(JsonFormatter("ocrd-test", "testing"))
    root, package = logging.getLogger(), logging.getLogger("ocrd_v2")
    level = package.level
    root.addHandler(handler)
    package.setLevel(logging.INFO)
    yield lines
    root.removeHandler(handler)
    package.setLevel(level)


@pytest.fixture
def signal_handlers():
    """Put back the signal handlers that ``ocrd-v2 worker`` replaces."""
    saved = {number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM)}
    yield
    for number, handler in saved.items():
        signal.signal(number, handler)


@pytest.fixture
def web_key(client):
    """The admin API key that the web UI holds."""
    return create_key(client, "web-ui", ["admin"])


@pytest.fixture
def api_transport(client):
    """Requests to the API of ``client``, as if it ran in another process."""
    import httpx2

    class SeparateProcess(httpx2.ASGITransport):
        """Runs each request in a task, so that the API's trace and log fields stay its own."""

        async def handle_async_request(self, request):
            return await asyncio.create_task(super().handle_async_request(request))

    # As over a network, an error in the API is an answer to its client.
    return SeparateProcess(app=client.app, raise_app_exceptions=False)


@pytest.fixture
def new_web(api_transport, web_key, clock):
    """Open the web UI in a browser of its own. The UI calls the API of ``client``.

    ``transport`` replaces that API, and ``app`` is a UI that is already running.
    ``raise_server_exceptions=False`` shows the browser what the UI answers when it crashes.
    """
    from fastapi.testclient import TestClient
    from web_helpers import ORIGIN, PASSWORD

    from ocrd_v2.web import WebSettings, create_app

    with contextlib.ExitStack() as running:

        def new_web(
            *,
            app=None,
            transport=None,
            base_url=ORIGIN,
            client=("testclient", 1),
            raise_server_exceptions=True,
            **options,
        ) -> TestClient:
            if app is not None:
                return TestClient(app, base_url=base_url, client=client, follow_redirects=False)
            options = {
                "api_url": "http://api.test",
                "api_key": web_key["token"],
                "admin_password": PASSWORD,
            } | options
            app = create_app(WebSettings(**options), transport=transport or api_transport, clock=clock)
            browser = TestClient(
                app,
                base_url=base_url,
                client=client,
                follow_redirects=False,
                raise_server_exceptions=raise_server_exceptions,
            )
            return running.enter_context(browser)

        yield new_web


@pytest.fixture
def web(new_web):
    return new_web()


@pytest.fixture
def admin(web):
    """The web UI, signed in."""
    from web_helpers import sign_in

    assert sign_in(web).status_code == 303
    return web


@pytest.fixture
def portal():
    """Runs the MCP server and its agents in an event loop of their own."""
    from anyio.from_thread import start_blocking_portal

    with start_blocking_portal() as portal:
        yield portal


@pytest.fixture
def new_mcp(api_transport, portal):
    """Start an MCP server in front of the API of ``client``, or of ``transport``."""
    from ocrd_v2.mcp_server import McpSettings, create_app

    with contextlib.ExitStack() as running:

        def new_mcp(*, transport=None, **settings):
            settings = {"api_url": "http://api.test"} | settings
            app = create_app(McpSettings(**settings), transport=transport or api_transport)
            lifespan = portal.wrap_async_context_manager(app.router.lifespan_context(app))
            running.enter_context(lifespan)
            return app

        yield new_mcp


@pytest.fixture
def new_agent(client, portal, new_mcp):
    """Connect an agent whose API key has these scopes, or with this token."""
    from mcp_helpers import Agent

    apps = []

    def new_agent(*scopes: str, token=None, app=None, mode="auto") -> Agent:
        if app is None:
            apps[:] = apps or [new_mcp()]
            app = apps[0]
        key_id = None
        if token is None:
            issued = create_key(client, "agent", list(scopes))
            token, key_id = issued["token"], issued["key"]["id"]
        return Agent(portal, app, token, key_id, mode)

    return new_agent


@pytest.fixture
def agent(new_agent):
    return new_agent("parse", "read", "delete")


@pytest.fixture
def service_process(clean_environ, tmp_path):
    """Start ``ocrd-v2 <command>`` with these settings: its URL, process and log file."""
    from telemetry_helpers import fetch, free_port

    processes = []

    def service_process(command: str, **environ: str):
        port, log = free_port(), tmp_path / "stderr"  # a pipe that nobody reads would fill up
        with log.open("wb") as stderr:
            process = subprocess.Popen(
                [sys.executable, "-m", "ocrd_v2", command, "--port", str(port)],
                env=os.environ | environ, stdout=subprocess.PIPE, stderr=stderr, text=True,
            )  # fmt: skip
        processes.append(process)
        url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 30
        while True:
            try:
                assert fetch(f"{url}/healthz")[0] == 200
                return url, process, log
            except OSError:
                assert time.monotonic() < deadline and process.poll() is None
                time.sleep(0.1)

    yield service_process
    for process in processes:
        process.kill()
        process.communicate()
