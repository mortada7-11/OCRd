"""HTTP contract tests for retention: expiry, cancelling, deleting and garbage collection."""

import hashlib
import io
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from api_helpers import (
    BOOTSTRAP,
    bearer,
    create_key,
    error_of,
    get_job,
    png,
    scan,
    start_job,
    submit,
    tiff,
    upload_source,
)
from engine_spies import GoesDown, WatchingEngine
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from ocrd_v2 import OfficeConverterUnavailableError
from ocrd_v2.api import ApiSettings, create_app
from ocrd_v2.artifacts import ArtifactFile, ArtifactKind
from ocrd_v2.cli import main
from ocrd_v2.database import open_database, service_metadata
from ocrd_v2.errors import ConfigurationError, EngineContractError
from ocrd_v2.job_records import jobs_table
from ocrd_v2.office_ingest import OfficeConversion
from ocrd_v2.rate_limiter import RateLimiter
from ocrd_v2.retention import GarbageCollector, Retention
from ocrd_v2.storage import (
    STORED_PREFIXES,
    LocalStorage,
    Swept,
    artifact_key,
    checkpoint_key,
    page_bundle_key,
    parsed_document_key,
    quarantine_key,
)
from ocrd_v2.telemetry import metrics
from ocrd_v2.telemetry.health import Dependency, Readiness
from ocrd_v2.webhook_delivery import WebhookDeliverer, WebhookSender
from ocrd_v2.webhooks import WebhookOutbox
from ocrd_v2.worker import CPU_STAGES

ADMIN = bearer(BOOTSTRAP)
WEEK = timedelta(days=7)
WEBHOOK = {"url": "https://app.example/hooks/ocr", "secret": "whsec_" + "c2VjcmV0" * 4}


@pytest.fixture
def start_api(settings, queue, redis_client, clock):
    """Start the API on the clock that the workers use, with some settings changed."""
    clients = []

    def start_api(**changes) -> TestClient:
        app = create_app(
            replace(settings, **changes),
            queue=queue,
            rate_limiter=RateLimiter(redis_client),
            clock=clock,
        )
        clients.append(TestClient(app).__enter__())
        return clients[-1]

    yield start_api
    for client in clients:
        client.__exit__(None, None, None)


@pytest.fixture
def client(start_api):
    return start_api()


@pytest.fixture
def app_headers(client):
    return bearer(create_key(client, "invoice-app", ["parse", "read", "delete"])["token"])


@pytest.fixture
def database(client, database_url):
    """A connection to the service's database, as another process has it."""
    database = open_database(database_url)
    yield database
    database.dispose()


@pytest.fixture
def retention(database, storage_dir, clock):
    """What a CPU worker collects garbage with."""
    return Retention(database, LocalStorage(storage_dir), clock=clock)


def stored(storage_dir) -> set[str]:
    """The kind of every stored object, i.e. its key without the ID."""
    return {
        path.relative_to(storage_dir).parent.as_posix()
        for path in storage_dir.rglob("*")
        if path.is_file()
    }


def records(database) -> dict[str, int]:
    """How many rows each table has, without the empty ones and what is never deleted."""
    kept = ("api_keys", "pipeline")
    tables = [table for table in service_metadata().sorted_tables if table.name not in kept]
    with database.connect() as conn:
        counts = {
            table.name: conn.scalar(select(func.count()).select_from(table)) for table in tables
        }
    return {name: count for name, count in counts.items() if count}


def times(item: dict) -> tuple[datetime, datetime]:
    """When something the API returned was created, and when it expires."""
    return datetime.fromisoformat(item["created_at"]), datetime.fromisoformat(item["expires_at"])


def declare(client, headers, content: bytes) -> dict:
    declared = {"size_bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}
    response = client.post("/v1/uploads", json=declared, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def upload(client, headers, content: bytes) -> dict:
    """Upload and finalize ``content``, and return the source document."""
    path = f"/v1/uploads/{declare(client, headers, content)['id']}"
    assert client.put(f"{path}/content", content=content, headers=headers).status_code == 204
    response = client.post(f"{path}/finalize", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def artifacts_of(client, headers, job_id: str) -> list[dict]:
    response = client.get(f"/v1/jobs/{job_id}/artifacts", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["artifacts"]


# --- expiry times ---------------------------------------------------------------------


def test_a_document_and_its_results_expire_after_seven_days(client, app_headers, new_worker):
    source = upload(client, app_headers, png())
    created, expires = times(source)
    assert expires - created == WEEK

    job = submit(client, app_headers, source["id"], ["txt", "json"]).json()
    new_worker().run_pending()

    # A job does not outlast its source, so parsing a document again never extends its stay.
    assert job["expires_at"] == source["expires_at"]
    assert get_job(client, app_headers, job["id"])["expires_at"] == source["expires_at"]
    artifacts = artifacts_of(client, app_headers, job["id"])
    assert [artifact["expires_at"] for artifact in artifacts] == [source["expires_at"]] * 2


def test_an_upload_says_until_when_it_can_be_finalized(client, app_headers):
    created, expires = times(declare(client, app_headers, png()))

    assert expires - created == timedelta(hours=24)


def test_the_operator_can_keep_documents_for_less_time(start_api):
    client = start_api(cache_ttl_days=2)
    headers = bearer(create_key(client, "app", ["parse"])["token"])

    created, expires = times(upload(client, headers, png()))

    assert expires - created == timedelta(days=2)


def test_an_expiry_time_never_changes(start_api, clock, new_worker):
    short = start_api(cache_ttl_days=2)
    headers = bearer(create_key(short, "app", ["parse", "read"])["token"])
    old = submit(short, headers, upload_source(short, headers, png())).json()

    long = start_api(cache_ttl_days=7)
    clock.advance(days=1)
    again = submit(long, headers, old["source_id"]).json()
    new_worker().run_pending()

    assert get_job(long, headers, old["id"])["expires_at"] == old["expires_at"]
    assert again["expires_at"] == old["expires_at"]
    assert artifacts_of(long, headers, again["id"])[0]["expires_at"] == old["expires_at"]


def test_a_shorter_time_applies_to_new_jobs_for_documents_already_there(start_api):
    before = start_api(cache_ttl_days=7)
    headers = bearer(create_key(before, "app", ["parse"])["token"])
    source_id = upload_source(before, headers, png())

    created, expires = times(submit(start_api(cache_ttl_days=1), headers, source_id).json())

    assert expires - created == timedelta(days=1)


def environ(**values: str) -> dict[str, str]:
    required = {
        "OCRD_DATABASE_URL": "sqlite://",
        "OCRD_REDIS_URL": "redis://unused.invalid",
        "OCRD_STORAGE_DIR": "data",
    }
    return required | values


def test_a_document_outlasts_a_job_that_expires_before_it(
    start_api, clock, retention, storage_dir
):
    """Its upload said until when it can be parsed, before the operator chose a shorter time."""
    long = start_api(cache_ttl_days=7)
    headers = bearer(create_key(long, "app", ["parse", "read", "delete"])["token"])
    source = upload(long, headers, png())
    short = start_api(cache_ttl_days=1)
    submit(short, headers, source["id"])

    clock.advance(days=2)
    collected = retention.collect_garbage()

    assert (collected.jobs, collected.sources) == (1, 0)
    again = submit(short, headers, source["id"])
    assert again.status_code == 202
    clock.advance(days=5)
    assert retention.collect_garbage().sources == 1
    assert stored(storage_dir) == set()


def test_the_retention_setting_defaults_to_the_maximum():
    assert ApiSettings.from_env(environ()).cache_ttl_days == 7
    assert ApiSettings.from_env(environ(CACHE_TTL_DAYS="")).cache_ttl_days == 7
    assert ApiSettings.from_env(environ(CACHE_TTL_DAYS="3")).cache_ttl_days == 3


@pytest.mark.parametrize("value", ["8", "365", "0", "-1", "1.5", "a week"])
def test_an_invalid_retention_setting_stops_startup(value):
    with pytest.raises(ConfigurationError, match="CACHE_TTL_DAYS"):
        ApiSettings.from_env(environ(CACHE_TTL_DAYS=value))


def test_settings_made_in_code_cannot_exceed_the_maximum_either(settings):
    with pytest.raises(ConfigurationError, match="CACHE_TTL_DAYS"):
        replace(settings, cache_ttl_days=8)


def test_what_has_expired_is_gone_even_before_it_is_deleted(
    client, app_headers, new_worker, clock, storage_dir
):
    content = png()
    path = f"/v1/uploads/{declare(client, app_headers, content)['id']}"
    client.put(f"{path}/content", content=content, headers=app_headers)
    source_id = client.post(f"{path}/finalize", headers=app_headers).json()["id"]
    job_id = submit(client, app_headers, source_id).json()["id"]
    new_worker().run_pending()
    (artifact,) = artifacts_of(client, app_headers, job_id)
    url = f"/v1/jobs/{job_id}"

    clock.advance(days=6, hours=23)
    assert client.get(url, headers=app_headers).status_code == 200
    clock.advance(hours=1)

    for headers in (app_headers, ADMIN):
        for response in (
            client.get(url, headers=headers),
            client.get(f"{url}/artifacts", headers=headers),
            client.get(f"{url}/artifacts/{artifact['id']}/content", headers=headers),
            client.post(f"{url}/cancel", headers=headers),
            client.delete(url, headers=headers),
        ):
            assert error_of(response, 404)["code"] == "job_not_found"
        assert client.get("/v1/jobs", headers=headers).json()["jobs"] == []
        refused = submit(client, headers, source_id)
        assert error_of(refused, 404)["code"] == "source_not_found"
        finalized = client.post(f"{path}/finalize", headers=headers)
        assert error_of(finalized, 404)["code"] == "upload_not_found"
    assert stored(storage_dir) == {"documents/source", "artifacts/txt"}


def test_an_expired_job_never_runs(client, app_headers, new_worker, clock, database):
    job_id = start_job(client, app_headers, webhook=WEBHOOK)
    clock.advance(days=7)
    read = []

    worker = new_worker(engine=WatchingEngine(read.append))
    worker.run_pending()

    assert read == []
    outbox = WebhookOutbox(database, clock=clock)
    assert outbox.claim_due() is None
    with database.connect() as conn:
        status = select(jobs_table.c.status).where(jobs_table.c.id == job_id)
        assert conn.scalar(status) == "queued"


def test_a_job_that_expires_while_it_runs_stops_before_garbage_collection(
    client, app_headers, new_worker, clock, database, storage_dir
):
    start_job(client, app_headers, tiff(scan(), scan(), scan()), webhook=WEBHOOK)
    read = []

    def expire(index: int) -> None:
        read.append(index)
        clock.advance(days=7)

    new_worker(engine=WatchingEngine(expire)).run_pending()

    assert read == [0]
    assert "artifacts/txt" not in stored(storage_dir)
    assert WebhookOutbox(database, clock=clock).claim_due() is None


def test_an_expired_job_is_not_announced(client, app_headers, new_worker, clock, database):
    start_job(client, app_headers, webhook=WEBHOOK)
    new_worker().run_pending()
    log = "/v1/webhook-deliveries"
    assert len(client.get(log, headers=app_headers).json()["deliveries"]) == 1

    clock.advance(days=7)

    for headers in (app_headers, ADMIN):
        assert client.get(log, headers=headers).json()["deliveries"] == []
    assert WebhookOutbox(database, clock=clock).claim_due() is None


def test_an_expired_job_makes_room_for_another(client, clock):
    created = create_key(client, "app", ["parse", "read"])
    headers, path = bearer(created["token"]), f"/v1/admin/keys/{created['key']['id']}"
    client.patch(path, json={"limit_overrides": {"concurrent_jobs": 1}}, headers=ADMIN)
    start_job(client, headers)
    source_id = upload_source(client, headers, png())
    assert submit(client, headers, source_id).status_code == 429

    clock.advance(days=7)

    assert submit(client, headers, upload_source(client, headers, png())).status_code == 202


# --- deleting a job -------------------------------------------------------------------


def delete(client, headers, job_id: str):
    return client.delete(f"/v1/jobs/{job_id}", headers=headers)


def test_deleting_a_job_deletes_everything_about_it(
    client, app_headers, new_worker, storage_dir, database
):
    outputs = ["txt", "markdown", "json", "pdf_searchable", "figures"]
    job_id = start_job(client, app_headers, outputs=outputs, webhook=WEBHOOK)
    new_worker().run_pending()
    assert len(artifacts_of(client, app_headers, job_id)) == 5

    response = delete(client, app_headers, job_id)

    assert (response.status_code, response.content) == (204, b"")
    assert error_of(delete(client, app_headers, job_id), 404)["code"] == "job_not_found"
    assert client.get("/v1/jobs", headers=app_headers).json()["jobs"] == []
    log = client.get("/v1/webhook-deliveries", headers=app_headers).json()
    assert log["deliveries"] == []
    assert stored(storage_dir) == set()
    assert records(database) == {}


def test_a_source_is_deleted_with_its_last_job(client, app_headers, new_worker, storage_dir):
    source_id = upload_source(client, app_headers, png())
    first, second = (submit(client, app_headers, source_id).json()["id"] for _ in range(2))
    new_worker().run_pending()

    assert delete(client, app_headers, first).status_code == 204

    assert get_job(client, app_headers, second)["status"] == "completed"
    (artifact,) = artifacts_of(client, app_headers, second)
    url = f"/v1/jobs/{second}/artifacts/{artifact['id']}/content"
    assert client.get(url, headers=app_headers).status_code == 200
    third = submit(client, app_headers, source_id).json()["id"]

    assert delete(client, app_headers, second).status_code == 204
    assert delete(client, app_headers, third).status_code == 204

    assert stored(storage_dir) == set()
    assert error_of(submit(client, app_headers, source_id), 404)["code"] == "source_not_found"


@pytest.mark.parametrize("action", ["cancel", "delete"])
def test_ending_a_job_needs_the_delete_scope_and_its_ownership(client, app_headers, action):
    job_id = start_job(client, app_headers)

    def end(headers):
        if action == "delete":
            return delete(client, headers, job_id)
        return client.post(f"/v1/jobs/{job_id}/cancel", headers=headers)

    user = bearer(create_key(client, "user", ["parse", "read"])["token"])
    stranger = bearer(create_key(client, "stranger", ["parse", "read", "delete"])["token"])
    assert error_of(end({}), 401)["code"] == "invalid_api_key"
    assert error_of(end(user), 403)["code"] == "insufficient_scope"
    assert error_of(end(stranger), 404)["code"] == "job_not_found"
    assert get_job(client, app_headers, job_id)["status"] == "queued"

    assert end(ADMIN).status_code == (204 if action == "delete" else 200)


def test_a_document_submitted_while_its_last_job_is_deleted_is_kept_or_refused(
    client, app_headers, new_worker, storage_dir, database
):
    """Never accepted and then deleted. SQLite has no row locks, so it may fail instead."""
    refusals = {404} if database.dialect.name == "postgresql" else {404, 500}
    with ThreadPoolExecutor(2) as pool:
        for _ in range(15):
            source_id = upload_source(client, app_headers, png())
            last = submit(client, app_headers, source_id).json()["id"]
            deleted = pool.submit(delete, client, app_headers, last)
            submitted = submit(client, app_headers, source_id)
            assert deleted.result().status_code == 204
            if submitted.status_code == 202:
                new_worker().run_pending()
                job = get_job(client, app_headers, submitted.json()["id"])
                assert job["status"] == "completed"
                delete(client, app_headers, job["id"])
            else:
                assert submitted.status_code in refusals


def test_deleting_an_unknown_job_is_not_found(client, app_headers):
    for job_id in ("job_missing", "job_" + "0" * 32, "job_%00"):  # PostgreSQL rejects NUL
        assert error_of(delete(client, app_headers, job_id), 404)["code"] == "job_not_found"


class HookedStorage(LocalStorage):
    """Local storage that runs ``hook`` once, just before the first write under ``prefix``."""

    def __init__(self, root, prefix: str, hook) -> None:
        super().__init__(root)
        self.prefix, self.hook = prefix, hook

    def put(self, key, content):
        if self.hook is not None and key.startswith(self.prefix):
            hook, self.hook = self.hook, None
            hook()
        super().put(key, content)


STAGE_RESULTS = [
    "work/pages/", "work/checkpoints/", "work/document/", "artifacts/txt/", "artifacts/figures/"
]


@pytest.mark.parametrize("prefix", STAGE_RESULTS)
def test_deleting_a_running_job_leaves_nothing_behind(
    client, app_headers, new_worker, storage_dir, database, prefix
):
    """Even though its worker is about to store a result."""
    job_id = start_job(client, app_headers, outputs=["txt", "figures"])
    answers = []
    storage = HookedStorage(
        storage_dir, prefix, lambda: answers.append(delete(client, app_headers, job_id))
    )

    new_worker(storage=storage).run_pending()

    assert [answer.status_code for answer in answers] == [204]
    assert stored(storage_dir) == set()
    assert records(database) == {}


def test_deleting_jobs_frees_the_storage_quota(client, new_worker):
    created = create_key(client, "app", ["parse", "read", "delete"])
    headers, path = bearer(created["token"]), f"/v1/admin/keys/{created['key']['id']}"
    job_id = start_job(client, headers)
    new_worker().run_pending()
    limits = {"limit_overrides": {"storage_bytes": len(png())}}
    assert client.patch(path, json=limits, headers=ADMIN).status_code == 200
    declared = {"size_bytes": len(png()), "sha256": "0" * 64}
    refused = error_of(client.post("/v1/uploads", json=declared, headers=headers), 409)
    assert refused["code"] == "storage_quota_exceeded"
    assert "delete jobs" in refused["message"]

    assert delete(client, headers, job_id).status_code == 204

    assert client.post("/v1/uploads", json=declared, headers=headers).status_code == 201


def fail_to_delete(self, key) -> None:
    raise OSError("storage is down")


def test_a_deleted_job_whose_files_cannot_be_deleted_yet_is_gone_at_once(
    client, app_headers, new_worker, storage_dir, retention, database, monkeypatch
):
    job_id = start_job(client, app_headers, webhook=WEBHOOK)
    new_worker().run_pending()

    with monkeypatch.context() as broken:
        broken.setattr(LocalStorage, "delete", fail_to_delete)
        assert delete(client, app_headers, job_id).status_code == 204
        assert client.get(f"/v1/jobs/{job_id}", headers=app_headers).status_code == 404
        retention.collect_garbage()
    assert stored(storage_dir) == {"documents/source", "artifacts/txt"}

    retention.collect_garbage()

    assert stored(storage_dir) == set()
    assert records(database) == {}


def test_deleting_a_job_erases_its_signing_secret_also_during_an_outage(
    client, app_headers, database, monkeypatch
):
    job_id = start_job(client, app_headers, webhook=WEBHOOK)
    secrets = select(jobs_table.c.webhook_secret)
    with database.connect() as conn:
        assert conn.scalars(secrets).all() == [WEBHOOK["secret"]]
    monkeypatch.setattr(LocalStorage, "delete", fail_to_delete)

    assert delete(client, app_headers, job_id).status_code == 204

    with database.connect() as conn:
        assert conn.scalars(secrets).all() == [None]


def test_a_deleted_job_frees_the_storage_quota_although_its_files_are_still_there(
    client, new_worker, storage_dir, monkeypatch
):
    created = create_key(client, "app", ["parse", "read", "delete"])
    headers, path = bearer(created["token"]), f"/v1/admin/keys/{created['key']['id']}"
    job_id = start_job(client, headers)
    new_worker().run_pending()
    limits = {"limit_overrides": {"storage_bytes": len(png())}}
    assert client.patch(path, json=limits, headers=ADMIN).status_code == 200
    declared = {"size_bytes": len(png()), "sha256": "0" * 64}
    assert client.post("/v1/uploads", json=declared, headers=headers).status_code == 409
    monkeypatch.setattr(LocalStorage, "delete", fail_to_delete)

    assert delete(client, headers, job_id).status_code == 204

    assert {"documents/source", "artifacts/txt"} <= stored(storage_dir)
    assert client.post("/v1/uploads", json=declared, headers=headers).status_code == 201


def test_a_download_overtaken_by_a_delete_is_not_found(
    client, app_headers, new_worker, monkeypatch
):
    job_id = start_job(client, app_headers)
    new_worker().run_pending()
    (artifact,) = artifacts_of(client, app_headers, job_id)
    get_object = LocalStorage.get

    def delete_first(self, key):
        delete(client, app_headers, job_id)
        return get_object(self, key)

    monkeypatch.setattr(LocalStorage, "get", delete_first)

    url = f"/v1/jobs/{job_id}/artifacts/{artifact['id']}/content"
    assert error_of(client.get(url, headers=app_headers), 404)["code"] == "job_not_found"


# --- cancelling a job -----------------------------------------------------------------


def cancel(client, headers, job_id: str) -> dict:
    response = client.post(f"/v1/jobs/{job_id}/cancel", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_a_queued_job_that_is_cancelled_never_runs(client, app_headers, new_worker, storage_dir):
    job_id = start_job(client, app_headers)

    job = cancel(client, app_headers, job_id)

    assert (job["status"], job["error"]) == ("cancelled", None)
    assert job["finished_at"] >= job["created_at"]
    new_worker().run_pending()
    assert get_job(client, app_headers, job_id) == job
    assert artifacts_of(client, app_headers, job_id) == []
    assert stored(storage_dir) == {"documents/source"}
    # The document is still there to be parsed again.
    again = submit(client, app_headers, job["source_id"]).json()["id"]
    new_worker().run_pending()
    assert get_job(client, app_headers, again)["status"] == "completed"


def test_a_running_job_that_is_cancelled_stops_after_the_current_page(
    client, app_headers, new_worker, storage_dir
):
    job_id = start_job(client, app_headers, tiff(scan(), scan(), scan(), scan()))
    read = []

    def cancel_on_the_second_page(index: int) -> None:
        read.append(index)
        if index == 1:
            cancel(client, app_headers, job_id)

    new_worker(engine=WatchingEngine(cancel_on_the_second_page)).run_pending()

    assert read == [0, 1]
    job = get_job(client, app_headers, job_id)
    assert (job["status"], job["stage"]) == ("cancelled", "parse")
    assert job["progress"] == {"pages_total": 4, "pages_done": 1}
    assert stored(storage_dir) == {"documents/source"}


@pytest.mark.parametrize("prefix", STAGE_RESULTS)
def test_a_job_cancelled_at_any_stage_keeps_no_results(
    client, app_headers, new_worker, storage_dir, database, prefix
):
    job_id = start_job(client, app_headers, outputs=["txt", "figures"])
    storage = HookedStorage(storage_dir, prefix, lambda: cancel(client, app_headers, job_id))

    new_worker(storage=storage).run_pending()

    assert get_job(client, app_headers, job_id)["status"] == "cancelled"
    assert artifacts_of(client, app_headers, job_id) == []
    assert stored(storage_dir) == {"documents/source"}
    assert records(database) == {"uploads": 1, "sources": 1, "jobs": 1}


def test_cancelling_again_changes_nothing(client, app_headers):
    job_id = start_job(client, app_headers)

    assert cancel(client, app_headers, job_id) == cancel(client, app_headers, job_id)


def test_a_finished_job_cannot_be_cancelled(client, app_headers, new_worker):
    job_id = start_job(client, app_headers)
    new_worker().run_pending()
    finished = get_job(client, app_headers, job_id)

    error = error_of(client.post(f"/v1/jobs/{job_id}/cancel", headers=app_headers), 409)

    assert error["code"] == "job_finished"
    assert "completed" in error["message"]
    assert get_job(client, app_headers, job_id) == finished
    assert len(artifacts_of(client, app_headers, job_id)) == 1


def test_cancelling_makes_room_for_another_job(client):
    created = create_key(client, "app", ["parse", "read", "delete"])
    headers, path = bearer(created["token"]), f"/v1/admin/keys/{created['key']['id']}"
    client.patch(path, json={"limit_overrides": {"concurrent_jobs": 1}}, headers=ADMIN)
    source_id = upload_source(client, headers, png())
    job_id = submit(client, headers, source_id).json()["id"]
    assert submit(client, headers, source_id).status_code == 429

    cancel(client, headers, job_id)

    assert submit(client, headers, source_id).status_code == 202


def test_a_cancelled_job_is_announced_and_a_deleted_one_is_not(client, app_headers, database):
    cancelled = start_job(client, app_headers, webhook=WEBHOOK)
    deleted = start_job(client, app_headers, webhook=WEBHOOK)
    cancel(client, app_headers, cancelled)
    cancel(client, app_headers, deleted)
    delete(client, app_headers, deleted)

    log = client.get("/v1/webhook-deliveries", headers=app_headers).json()["deliveries"]

    assert [(item["job_id"], item["event"]) for item in log] == [(cancelled, "job.cancelled")]


def test_a_job_deleted_while_its_webhook_is_sent_leaves_no_log(
    client, app_headers, database, clock, monkeypatch
):
    job_id = start_job(client, app_headers, webhook=WEBHOOK)
    cancel(client, app_headers, job_id)
    send = WebhookSender.send

    def delete_first(self, delivery):
        assert delete(client, app_headers, job_id).status_code == 204
        return send(self, delivery)

    monkeypatch.setattr(WebhookSender, "send", delete_first)
    monkeypatch.setattr("socket.getaddrinfo", lambda *args, **options: [])

    WebhookDeliverer(WebhookOutbox(database, clock=clock), WebhookSender()).run_pending()

    assert records(database) == {}


# --- garbage collection -----------------------------------------------------------------


def test_expired_documents_and_results_are_deleted(
    client, app_headers, new_worker, storage_dir, database, retention, clock
):
    start_job(client, app_headers, outputs=["txt", "json"], webhook=WEBHOOK)
    start_job(client, app_headers, b"%PDF-1.7 damaged")
    new_worker().run_pending()
    upload_source(client, app_headers, png())  # never submitted
    clock.advance(days=1)
    kept = start_job(client, app_headers)
    new_worker().run_pending()
    clock.advance(days=5, hours=23)
    before = records(database)

    retention.collect_garbage()
    assert records(database) == before

    clock.advance(hours=1)
    collected = retention.collect_garbage()

    assert (collected.jobs, collected.sources) == (2, 3)
    assert get_job(client, app_headers, kept)["status"] == "completed"
    assert records(database) == {"uploads": 1, "sources": 1, "jobs": 1, "artifacts": 1}
    clock.advance(days=1)
    retention.collect_garbage()
    assert records(database) == {}
    assert stored(storage_dir) == set()


def test_a_job_that_expires_while_it_runs_is_stopped(
    client, app_headers, new_worker, storage_dir, database, retention, clock
):
    start_job(client, app_headers, tiff(scan(), scan(), scan()))
    read = []

    def expire(index: int) -> None:
        read.append(index)
        clock.advance(days=7)
        retention.collect_garbage()

    new_worker(engine=WatchingEngine(expire)).run_pending()

    assert read == [0]
    assert records(database) == {}
    assert stored(storage_dir) == set()


def test_abandoned_uploads_are_deleted_after_a_day(
    client, app_headers, storage_dir, database, retention, clock
):
    declare(client, app_headers, png())
    sent = declare(client, app_headers, png())["id"]
    client.put(f"/v1/uploads/{sent}/content", content=png(), headers=app_headers)
    finished = upload_source(client, app_headers, png())

    clock.advance(hours=24, minutes=1)  # a presigned URL could still store the content again
    retention.collect_garbage()
    assert records(database) == {"uploads": 3, "sources": 1}

    clock.advance(minutes=2)
    collected = retention.collect_garbage()

    assert collected.uploads == 2
    assert records(database) == {"uploads": 1, "sources": 1}
    assert stored(storage_dir) == {"documents/source"}
    assert submit(client, app_headers, finished).status_code == 202


def test_an_upload_whose_finalize_stopped_halfway_leaves_no_document(
    client, app_headers, storage_dir, retention, clock, monkeypatch
):
    upload_id = declare(client, app_headers, png())["id"]
    path = f"/v1/uploads/{upload_id}"
    client.put(f"{path}/content", content=png(), headers=app_headers)

    def crash(self, upload, source):
        raise OSError("the database is down")

    with monkeypatch.context() as broken, pytest.raises(OSError):
        broken.setattr("ocrd_v2.uploads.UploadService._record", crash)
        client.post(f"{path}/finalize", headers=app_headers)
    assert stored(storage_dir) == {"quarantine/uploads", "documents/source"}

    clock.advance(hours=25)
    retention.collect_garbage()

    assert stored(storage_dir) == set()


def test_content_sent_again_after_finalize_is_deleted_after_a_day(
    client, app_headers, storage_dir, retention, clock
):
    """A presigned URL works for two minutes, whatever happened to its upload."""
    upload_id = declare(client, app_headers, png())["id"]
    client.put(f"/v1/uploads/{upload_id}/content", content=png(), headers=app_headers)
    assert client.post(f"/v1/uploads/{upload_id}/finalize", headers=app_headers).status_code == 200
    LocalStorage(storage_dir).put(quarantine_key(upload_id), io.BytesIO(png()))

    retention.collect_garbage()
    assert stored(storage_dir) == {"quarantine/uploads", "documents/source"}
    clock.advance(hours=25)
    retention.collect_garbage()

    assert stored(storage_dir) == {"documents/source"}


def test_files_that_no_record_names_are_deleted_in_the_end(
    client, storage_dir, retention, clock
):
    """Such as the result of a worker that stopped responding, and went on after a delete."""
    keys = (
        page_bundle_key(f"job_{'0' * 32}", 1),
        parsed_document_key(f"job_{'0' * 32}", 1),
        checkpoint_key(f"job_{'0' * 32}", attempt=1, page=0),
        artifact_key("txt", f"art_{'0' * 32}"),
    )
    for key in keys:
        LocalStorage(storage_dir).put(key, io.BytesIO(b"orphan"))
    (storage_dir / ".partial" / "tmp1").write_bytes(b"half a file")

    clock.advance(days=6, hours=23)
    retention.collect_garbage()
    assert len(stored(storage_dir) - {".partial"}) == 4
    clock.advance(hours=2)
    retention.collect_garbage()

    assert stored(storage_dir) == set()


def test_the_files_of_others_are_kept(client, storage_dir, retention, clock):
    """The operator may have named a directory that was in use, such as a home directory."""
    names = ["Documents/taxes.pdf", "documents/source/notes.txt", "work/thesis.docx", ".partial/x"]
    for name in names:
        path = storage_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"mine")
    clock.advance(days=30)

    assert retention.collect_garbage().files == 0

    assert all((storage_dir / name).exists() for name in names)


def test_work_that_could_not_be_deleted_goes_with_the_job(
    client, app_headers, new_worker, storage_dir, monkeypatch
):
    job_id = start_job(client, app_headers)
    with monkeypatch.context() as broken:
        broken.setattr(LocalStorage, "delete", fail_to_delete)
        new_worker().run_pending()
    assert {"work/pages", "work/checkpoints", "work/document"} < stored(storage_dir)

    delete(client, app_headers, job_id)

    assert stored(storage_dir) == set()


def refuse_page(index: int) -> None:
    raise EngineContractError("not a page")


def assert_the_next_collection_deletes_the_work(retention, storage_dir, monkeypatch) -> None:
    """After a job was cancelled during an outage of the storage, which goes on for a while."""
    assert "work/pages" in stored(storage_dir)
    with monkeypatch.context() as broken:
        broken.setattr(LocalStorage, "delete", fail_to_delete)
        assert retention.collect_garbage().failed > 0
    assert "work/pages" in stored(storage_dir)

    assert retention.collect_garbage().failed == 0

    assert stored(storage_dir) == {"documents/source"}
    with monkeypatch.context() as broken:
        broken.setattr(LocalStorage, "delete", fail_to_delete)
        assert retention.collect_garbage().failed == 0  # there is nothing left to delete


@pytest.mark.parametrize("prefix", STAGE_RESULTS)
def test_work_of_a_running_job_cancelled_during_an_outage_is_deleted_later(
    client, app_headers, new_worker, storage_dir, retention, monkeypatch, prefix
):
    job_id = start_job(client, app_headers, outputs=["txt", "figures"])
    storage = HookedStorage(storage_dir, prefix, lambda: cancel(client, app_headers, job_id))
    with monkeypatch.context() as broken:
        broken.setattr(LocalStorage, "delete", fail_to_delete)
        new_worker(storage=storage).run_pending()

    assert_the_next_collection_deletes_the_work(retention, storage_dir, monkeypatch)
    assert get_job(client, app_headers, job_id)["status"] == "cancelled"


def test_work_of_a_waiting_job_cancelled_during_an_outage_is_deleted_later(
    client, app_headers, new_worker, storage_dir, retention, monkeypatch
):
    job_id = start_job(client, app_headers)
    new_worker(stages=CPU_STAGES).run_pending()  # it now waits for a GPU worker
    with monkeypatch.context() as broken:
        broken.setattr(LocalStorage, "delete", fail_to_delete)
        cancel(client, app_headers, job_id)

    assert_the_next_collection_deletes_the_work(retention, storage_dir, monkeypatch)


def test_work_of_a_job_cancelled_while_it_waits_for_its_engine_is_deleted_later(
    client, app_headers, new_worker, storage_dir, retention, monkeypatch
):
    """The wait gave its attempt back, so no attempt of this stage is counted."""
    engine = GoesDown()
    job_id = start_job(client, app_headers)
    new_worker(engine=engine, readiness=engine.readiness).run_pending()
    assert get_job(client, app_headers, job_id)["waiting_for"] == "engine"
    with monkeypatch.context() as broken:
        broken.setattr(LocalStorage, "delete", fail_to_delete)
        cancel(client, app_headers, job_id)

    assert_the_next_collection_deletes_the_work(retention, storage_dir, monkeypatch)


def test_work_of_a_job_cancelled_while_it_waits_for_libreoffice_is_deleted_later(
    client, app_headers, new_worker, storage_dir, retention, clock, monkeypatch
):
    """An earlier attempt stored the pages, but did not get as far as handing them over."""
    fixtures = Path(__file__).resolve().parent / "fixtures" / "ingestion"

    class Converter:
        up = True

        def convert(self, data, mime):
            if not self.up:
                raise OfficeConverterUnavailableError("down")
            return OfficeConversion((fixtures / "born-digital-fr-ar.pdf").read_bytes(), None)

    class FailsAfterStoringPages(LocalStorage):
        def put(self, key, content):
            super().put(key, content)
            if key.startswith("work/pages/"):
                raise OSError("storage is down")

    converter = Converter()
    options = {
        "office_converter": converter,
        "readiness": Readiness({Dependency.OFFICE_CONVERTER: lambda: None}),
    }
    job_id = start_job(client, app_headers, (fixtures / "office-fr-ar.docx").read_bytes())
    new_worker(storage=FailsAfterStoringPages(storage_dir), **options).run_pending()
    converter.up = False
    clock.advance(seconds=31)
    new_worker(**options).run_pending()
    assert get_job(client, app_headers, job_id)["waiting_for"] == "office_converter"
    with monkeypatch.context() as broken:
        broken.setattr(LocalStorage, "delete", fail_to_delete)
        cancel(client, app_headers, job_id)

    assert_the_next_collection_deletes_the_work(retention, storage_dir, monkeypatch)


@pytest.mark.parametrize(
    ("content", "engine", "status"),
    [(png(), None, "completed"), (png(), WatchingEngine(refuse_page), "failed")],
    ids=["completed", "failed"],
)
def test_work_of_a_job_that_ended_during_an_outage_is_deleted_later(
    client, app_headers, new_worker, storage_dir, retention, monkeypatch, content, engine, status
):
    job_id = start_job(client, app_headers, content)
    with monkeypatch.context() as broken:
        broken.setattr(LocalStorage, "delete", fail_to_delete)
        new_worker(engine=engine).run_pending()
        assert retention.collect_garbage().failed > 0
    assert "work/pages" in stored(storage_dir)

    assert retention.collect_garbage().failed == 0

    assert {kind for kind in stored(storage_dir) if kind.startswith("work/")} == set()
    job = get_job(client, app_headers, job_id)
    assert job["status"] == status
    assert len(artifacts_of(client, app_headers, job_id)) == (status == "completed")


def test_a_collection_does_not_look_for_work_that_is_already_deleted(
    client, app_headers, new_worker, retention, monkeypatch
):
    start_job(client, app_headers)
    start_job(client, app_headers, b"%PDF-1.7 damaged")
    new_worker().run_pending()
    monkeypatch.setattr(LocalStorage, "delete", fail_to_delete)

    assert retention.collect_garbage().failed == 0


def test_a_copy_left_in_quarantine_goes_with_the_document(
    client, app_headers, storage_dir, monkeypatch
):
    with monkeypatch.context() as broken:
        broken.setattr(LocalStorage, "delete", fail_to_delete)
        job_id = start_job(client, app_headers)
    assert stored(storage_dir) == {"quarantine/uploads", "documents/source"}

    delete(client, app_headers, job_id)

    assert stored(storage_dir) == set()


def test_an_output_that_was_given_up_leaves_no_files(
    client, app_headers, new_worker, storage_dir, retention, clock
):
    """Storing the artifact kills the worker every time, once the file is there."""

    class Crash(BaseException):
        pass

    class CrashingStorage(LocalStorage):
        def put(self, key, content):
            super().put(key, content)
            if key.startswith("artifacts/json/"):
                raise Crash

    job_id = start_job(client, app_headers, outputs=["txt", "json"])
    for _ in range(3):
        with pytest.raises(Crash):
            new_worker(storage=CrashingStorage(storage_dir)).run_pending()
        clock.advance(seconds=61)
    new_worker().run_pending()
    job = get_job(client, app_headers, job_id)
    assert (job["status"], job["failed_outputs"][0]["output"]) == ("partially_completed", "json")
    assert [item["kind"] for item in artifacts_of(client, app_headers, job_id)] == ["txt"]

    retention.collect_garbage()

    assert stored(storage_dir) == {"documents/source", "artifacts/txt"}


def test_files_of_an_earlier_attempt_that_the_last_one_did_not_make_are_deleted(
    client, app_headers, new_worker, storage_dir, retention, database, clock, monkeypatch
):
    """Such as those of an attempt made before the service was upgraded."""

    class Crash(BaseException):
        pass

    class CrashingStorage(LocalStorage):
        def put(self, key, content):
            super().put(key, content)
            if key.startswith("artifacts/figures/"):
                raise Crash

    def export_as(*names: str) -> None:
        files = [ArtifactFile(ArtifactKind.FIGURES, name, "image/png", b"x") for name in names]
        monkeypatch.setattr("ocrd_v2.worker.export_artifact", lambda *args, **options: files)

    job_id = start_job(client, app_headers, outputs=["figures"])
    export_as("old.png", "both.png")
    with pytest.raises(Crash):
        new_worker(storage=CrashingStorage(storage_dir)).run_pending()
    clock.advance(seconds=61)
    export_as("both.png", "new.png")
    new_worker().run_pending()

    def names() -> list[str]:
        return sorted(item["filename"] for item in artifacts_of(client, app_headers, job_id))

    assert names() == ["both.png", "new.png"]
    assert len(list((storage_dir / "artifacts/figures").iterdir())) == 3
    assert retention.collect_garbage().artifacts == 1
    assert names() == ["both.png", "new.png"]
    assert len(list((storage_dir / "artifacts/figures").iterdir())) == 2


def test_one_file_that_cannot_be_deleted_does_not_hold_up_the_others(
    client, app_headers, new_worker, storage_dir, retention, database, clock, monkeypatch
):
    jobs = [start_job(client, app_headers) for _ in range(3)]
    new_worker().run_pending()
    (stuck,) = artifacts_of(client, app_headers, jobs[0])
    clock.advance(days=7)
    delete_object = LocalStorage.delete

    def fail_for_one(self, key) -> None:
        if stuck["id"] in key:
            raise PermissionError("the file is open")
        delete_object(self, key)

    with monkeypatch.context() as broken:
        broken.setattr(LocalStorage, "delete", fail_for_one)
        broken.setattr(LocalStorage, "sweep", lambda self, prefix, stored_before: Swept(0, 0))
        assert retention.collect_garbage().jobs == 2
    assert stored(storage_dir) == {"artifacts/txt"}

    assert retention.collect_garbage().jobs == 1
    assert records(database) == {}


def test_simultaneous_collectors_do_not_get_in_each_others_way(
    client, app_headers, new_worker, storage_dir, retention, database, clock
):
    for _ in range(5):
        start_job(client, app_headers, webhook=WEBHOOK)
    new_worker().run_pending()
    clock.advance(days=8)

    with ThreadPoolExecutor(3) as pool:
        list(pool.map(lambda _: retention.collect_garbage(), range(3)))
    retention.collect_garbage()

    assert records(database) == {}
    assert stored(storage_dir) == set()


def sweeps_measured() -> float:
    labels = {"operation": "sweep", "backend": "local"}
    name = "ocrd_storage_operation_duration_seconds_count"
    return metrics.REGISTRY.get_sample_value(name, labels) or 0


def test_cpu_workers_collect_garbage_from_the_start(
    client, app_headers, clock, worker_environ, signal_handlers, monkeypatch, queue, storage_dir,
    database,
):
    monkeypatch.setattr("ocrd_v2.job_queue.RedisJobQueue.from_url", lambda url: queue)
    before = sweeps_measured()
    clock.advance(days=-8)  # so the job has expired for the worker, which uses the real time
    start_job(client, app_headers)

    def interrupt_when_deleted() -> None:
        deadline = time.monotonic() + 30
        while records(database) and time.monotonic() < deadline:
            time.sleep(0.05)
        signal.raise_signal(signal.SIGINT)

    watcher = threading.Thread(target=interrupt_when_deleted)
    watcher.start()
    assert main(["worker", "--role", "cpu", "--http-port", "0"]) == 0
    watcher.join()

    assert records(database) == {}
    assert stored(storage_dir) == set()
    assert sweeps_measured() == before + len(STORED_PREFIXES)  # one for each kind of object


def test_garbage_is_collected_again_and_again_even_after_a_failure(
    client, app_headers, clock, retention, database, monkeypatch
):
    monkeypatch.setattr("ocrd_v2.retention._COLLECT_SECONDS", 0.05)
    monkeypatch.setattr("ocrd_v2.retention._OUTAGE_SECONDS", 0.05)
    collect, collections = retention.collect_garbage, []

    def fail_at_first():
        collections.append(None)
        if len(collections) == 1:
            raise OSError("the database is down")
        return collect()

    monkeypatch.setattr(Retention, "collect_garbage", lambda self: fail_at_first())

    def wait_until(condition) -> None:
        deadline = time.monotonic() + 30
        while not condition():
            assert time.monotonic() < deadline
            time.sleep(0.02)

    with GarbageCollector(retention).running():
        wait_until(lambda: len(collections) >= 3)
        start_job(client, app_headers)
        clock.advance(days=8)
        wait_until(lambda: records(database) == {})


def test_openapi_documents_cancelling_and_deleting(client):
    paths = client.get("/openapi.json").json()["paths"]
    cancelling = paths["/v1/jobs/{job_id}/cancel"]["post"]
    deleting = paths["/v1/jobs/{job_id}"]["delete"]

    for operation in (cancelling, deleting):
        assert operation["security"] == [{"ApiKey": ["delete"]}]
        assert "`delete`" in operation["description"]
        assert {"401", "403", "422"} <= set(operation["responses"])
        assert "`job_not_found`" in operation["responses"]["404"]["description"]
    assert "`job_finished`" in cancelling["responses"]["409"]["description"]
    assert "204" in deleting["responses"]
