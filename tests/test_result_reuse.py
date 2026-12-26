"""HTTP contract tests for reuse: identical work is done once for the whole workspace."""

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from datetime import datetime, timedelta

import pytest
from api_helpers import (
    BOOTSTRAP,
    bearer,
    create_key,
    error_of,
    get_job,
    png,
    scan,
    submit,
    tiff,
    upload_source,
)
from engine_spies import RecordingEngine
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event

from ocrd_v2 import EngineUnavailableError, FixtureEngine
from ocrd_v2.api import create_app
from ocrd_v2.database import open_database
from ocrd_v2.job_queue import Stage
from ocrd_v2.rate_limiter import RateLimiter
from ocrd_v2.retention import Retention
from ocrd_v2.storage import LocalStorage
from ocrd_v2.telemetry import metrics
from ocrd_v2.worker import CPU_STAGES, GPU_STAGES

ADMIN = bearer(BOOTSTRAP)
WEBHOOK = {"url": "https://app.example/hooks/ocr", "secret": "whsec_" + "c2VjcmV0" * 4}


@pytest.fixture
def client(settings, queue, redis_client, clock):
    """The API, on the clock that the workers use. It answers 500 to a crash, as a server does."""
    app = create_app(settings, queue=queue, rate_limiter=RateLimiter(redis_client), clock=clock)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


@pytest.fixture
def new_key(client):
    """Issue an API key with every scope but admin, and return its headers."""

    def new_key(name: str = "app", **limits) -> dict[str, str]:
        created = create_key(client, name, ["parse", "read", "delete"])
        if limits:
            path = f"/v1/admin/keys/{created['key']['id']}"
            changed = client.patch(path, json={"limit_overrides": limits}, headers=ADMIN)
            assert changed.status_code == 200, changed.text
        return bearer(created["token"])

    return new_key


@pytest.fixture
def first(new_key):
    return new_key("first-app")


@pytest.fixture
def second(new_key):
    return new_key("second-app")


@pytest.fixture
def database(client, database_url):
    database = open_database(database_url)
    yield database
    database.dispose()


@pytest.fixture
def retention(database, storage_dir, clock):
    return Retention(database, LocalStorage(storage_dir), clock=clock)


@pytest.fixture
def engine():
    return RecordingEngine()


@pytest.fixture
def run(new_worker, engine):
    """Run the waiting jobs with ``engine``, which records the pages that it reads."""
    return lambda **options: new_worker(**{"engine": engine} | options).run_pending()


def start(client, headers, outputs=("txt",), *, content=None, filename="scan.png", **options):
    """Upload a document, submit a job for it and return the job as the API answered."""
    source_id = upload_source(client, headers, png() if content is None else content, filename)
    response = submit(client, headers, source_id, outputs, **options)
    assert response.status_code == 202, response.text
    return response.json()


def artifacts_of(client, headers, job_id: str) -> list[dict]:
    response = client.get(f"/v1/jobs/{job_id}/artifacts", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["artifacts"]


def download(client, headers, job_id: str, artifact_id: str):
    return client.get(f"/v1/jobs/{job_id}/artifacts/{artifact_id}/content", headers=headers)


def contents(client, headers, job_id: str) -> dict[str, bytes]:
    files = {}
    for artifact in artifacts_of(client, headers, job_id):
        response = download(client, headers, job_id, artifact["id"])
        assert response.status_code == 200, response.text
        files[artifact["filename"]] = response.content
    return files


def artifact_files(storage_dir) -> list[str]:
    """The kind of every stored artifact file, one entry per file."""
    root = storage_dir / "artifacts"
    return sorted(path.parent.name for path in root.rglob("*") if path.is_file())


def delete(client, headers, job_id: str) -> None:
    assert client.delete(f"/v1/jobs/{job_id}", headers=headers).status_code == 204


# --- what is reused ---------------------------------------------------------------------


def test_identical_work_of_another_key_is_done_once(
    client, first, second, run, engine, clock, storage_dir
):
    outputs = ["txt", "markdown", "json", "pdf_searchable", "figures"]
    original = start(client, first, outputs, content=tiff(scan(), scan()))
    run()
    assert engine.seen_pages == [0, 1]
    original = get_job(client, first, original["id"])
    clock.advance(days=2)

    reused = start(client, second, outputs, content=tiff(scan(), scan()))

    assert reused["status"] == "completed"
    assert reused["progress"] == {"pages_total": 2, "pages_done": 2}
    assert reused["finished_at"] >= reused["started_at"] >= reused["created_at"]
    assert reused["created_at"] > original["finished_at"]
    assert get_job(client, second, reused["id"]) == reused
    run()
    assert engine.seen_pages == [0, 1]

    # A job of its own, whose artifacts have their own IDs, on the original's files.
    assert reused["id"] != original["id"]
    assert reused["key_id"] != original["key_id"]
    assert reused["source_id"] != original["source_id"]
    theirs, own = artifacts_of(client, first, original["id"]), artifacts_of(client, second, reused["id"])
    assert {item["id"] for item in theirs}.isdisjoint(item["id"] for item in own)
    assert [item | {"id": ""} for item in theirs] == [item | {"id": ""} for item in own]
    assert contents(client, first, original["id"]) == contents(client, second, reused["id"])
    assert artifact_files(storage_dir) == sorted([*outputs, "figures"])  # one figure per page
    assert reused["expires_at"] == original["expires_at"]


def test_a_document_submitted_again_by_its_own_key_is_not_parsed_again(client, first, run, engine):
    job = start(client, first)
    run()

    again = submit(client, first, job["source_id"]).json()

    assert (again["status"], again["id"] != job["id"]) == ("completed", True)
    assert contents(client, first, again["id"]) == contents(client, first, job["id"])
    assert engine.seen_pages == [0]


def test_the_order_of_the_outputs_does_not_matter(client, first, second, run):
    start(client, first, ["txt", "json"])
    run()

    assert start(client, second, ["json", "txt", "json"])["status"] == "completed"


@pytest.mark.parametrize(
    "change",
    [
        {"content": png(scan(ink="Another"))},
        {"outputs": ["pdf_searchable", "txt"]},
        {"outputs": ["txt"], "pdfa": False},
        {"language_hints": ["ara"]},
        {"language_hints": ["ara", "fra"]},
        {"pdfa": False},
    ],
    ids=["content", "more-outputs", "other-outputs", "fewer-hints", "hint-order", "pdfa"],
)
def test_other_work_is_not_reused(client, first, second, run, change):
    request = {"outputs": ["pdf_searchable"], "language_hints": ["fra", "ara"], "pdfa": True}
    start(client, first, **request)
    run()

    assert start(client, second, **request | change)["status"] == "queued"


@pytest.mark.parametrize(
    ("outputs", "filename", "status"),
    [
        (["txt", "markdown", "figures"], "other.png", "completed"),
        (["txt"], "other.jpg", "queued"),  # a warning says that this is not a JPEG
        (["json"], "other.png", "queued"),
        (["pdf_searchable"], "other.png", "queued"),
    ],
)
def test_a_result_never_shows_the_file_name_of_another_key(
    client, first, second, run, outputs, filename, status
):
    """The JSON names the source, and so does the title of the searchable PDF."""
    start(client, first, outputs, filename="merger with Contoso.png")
    run()

    job = start(client, second, outputs, filename=filename)

    assert job["status"] == status
    assert job["filename"] == filename
    run()
    files = contents(client, second, job["id"])
    assert files
    assert all(b"Contoso" not in content for content in files.values())


def test_the_warnings_of_a_result_are_reused_with_it(client, first, second, run):
    content = tiff(scan(), scan(ink=""))
    original = start(client, first, content=content, filename="scan.jpg")
    run()
    original = get_job(client, first, original["id"])
    assert original["warnings"] and original["page_reports"]

    reused = start(client, second, content=content, filename="scan.jpg")

    assert reused["status"] == "completed"
    assert reused["warnings"] == original["warnings"]
    assert reused["page_reports"] == original["page_reports"]


class FailingEngine(RecordingEngine):
    """Cannot read the pages at some indices."""

    def __init__(self, *indices: int) -> None:
        super().__init__()
        self.indices = indices

    def parse(self, request):
        if request.pages[0].index in self.indices:
            raise EngineUnavailableError("down")
        return super().parse(request)


@pytest.mark.parametrize(
    ("indices", "status"), [([1], "partially_completed"), ([0, 1], "failed")]
)
def test_only_completed_results_are_reused(client, first, second, run, engine, indices, status):
    content = tiff(scan(), scan())
    job = start(client, first, content=content)
    assert start(client, second, content=content)["status"] == "queued"  # still waiting itself
    run(engine=FailingEngine(*indices))
    assert get_job(client, first, job["id"])["status"] == status

    again = start(client, second, content=content)

    assert again["status"] == "queued"
    run()
    assert get_job(client, second, again["id"])["status"] == "completed"
    assert engine.seen_pages == [0, 1]


def test_a_cancelled_job_is_not_reused(client, first, second, run):
    job = start(client, first)
    client.post(f"/v1/jobs/{job['id']}/cancel", headers=first)
    run()

    assert start(client, second)["status"] == "queued"


def test_a_result_with_more_pages_than_the_key_may_parse_is_not_reused(
    client, first, new_key, run
):
    content = tiff(scan(), scan())
    start(client, first, content=content)
    run()
    limited = new_key("limited", pages_per_document=1)

    job = start(client, limited, content=content)

    assert job["status"] == "queued"
    run()
    assert get_job(client, limited, job["id"])["error"]["code"] == "too_many_pages"


# --- the pipeline version -----------------------------------------------------------------


class NewerEngine(RecordingEngine):
    version = "fixture-2"


def test_results_of_another_engine_version_are_not_reused(client, first, second, run, new_worker):
    start(client, first)
    run()
    newer = NewerEngine()
    new_worker(GPU_STAGES, engine=newer).run_pending()  # the upgrade; there is nothing to do yet

    job = start(client, second)

    assert job["status"] == "queued"
    run(engine=newer)
    assert newer.seen_pages == [0]
    assert start(client, first)["status"] == "completed"  # the newer result


def test_results_of_another_release_are_not_reused(client, first, second, run, monkeypatch):
    start(client, first)
    run()
    monkeypatch.setattr("ocrd_v2.worker.__version__", "99.0")
    run()

    assert start(client, second)["status"] == "queued"


@pytest.fixture
def release(monkeypatch):
    """Choose the release of the workers that run from then on."""
    return lambda version: monkeypatch.setattr("ocrd_v2.worker.__version__", version)


@pytest.mark.parametrize("older", [Stage.INGEST, Stage.PARSE, Stage.EXPORT])
def test_a_result_that_another_release_had_a_part_in_is_not_reused(
    client, first, second, run, release, older
):
    """Jobs that are queued during an update can get workers of both releases."""
    job = start(client, first)
    for stage in Stage:
        release("0.0.9" if stage is older else "99.0")
        run(stages=[stage])
    assert get_job(client, first, job["id"])["status"] == "completed"
    release("99.0")
    run()

    assert start(client, second)["status"] == "queued"


def test_a_result_that_another_release_exported_in_part_is_not_reused(
    client, first, second, run, release, clock, storage_dir
):
    class BreaksAtTheJson(LocalStorage):
        def put(self, key, content):
            if key.startswith("artifacts/json/"):
                raise OSError("storage is down")
            super().put(key, content)

    outputs = ["txt", "json"]
    release("99.0")
    job = start(client, first, outputs)
    run(stages=[Stage.INGEST])
    run(stages=GPU_STAGES)
    release("0.0.9")
    run(stages=[Stage.EXPORT], storage=BreaksAtTheJson(storage_dir))
    release("99.0")
    clock.advance(seconds=31)
    run()
    assert get_job(client, first, job["id"])["status"] == "completed"

    assert start(client, second, outputs)["status"] == "queued"


def test_the_results_of_an_engine_without_a_version_are_not_reused(client, first, second, run):
    class Anonymous:
        def parse(self, request):
            return FixtureEngine().parse(request)

    start(client, first)
    run(engine=Anonymous())

    assert start(client, second)["status"] == "queued"


def test_a_worker_that_does_not_parse_leaves_the_pipeline_version_alone(
    client, first, second, run, new_worker
):
    start(client, first)
    run()
    new_worker(CPU_STAGES).run_pending()

    assert start(client, second)["status"] == "completed"


def test_a_worker_that_keeps_running_says_what_it_parses_with(client, first, second, new_worker):
    """Not only one that stops when nothing is left to do, as in the other tests."""
    worker = new_worker()
    job = start(client, first)
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(worker.run)
        try:
            deadline = time.monotonic() + 30
            while get_job(client, first, job["id"])["finished_at"] is None:
                assert time.monotonic() < deadline
                time.sleep(0.05)
        finally:
            worker.stop()
        running.result()

    assert start(client, second)["status"] == "completed"


# --- expiry ---------------------------------------------------------------------------------


def expiry(item: dict) -> datetime:
    return datetime.fromisoformat(item["expires_at"])


def test_shared_files_expire_when_the_original_does(
    client, first, second, run, clock, storage_dir, retention
):
    original = start(client, first)
    run()
    clock.advance(days=6)
    reused = start(client, second)
    (artifact,) = artifacts_of(client, second, reused["id"])
    assert reused["expires_at"] == artifact["expires_at"] == original["expires_at"]
    clock.advance(hours=23)
    assert download(client, second, reused["id"], artifact["id"]).status_code == 200

    clock.advance(hours=1)

    gone = download(client, second, reused["id"], artifact["id"])
    error = error_of(gone, 404)
    assert error["code"] == "job_not_found"
    assert "expire" in error["message"]
    assert client.get(f"/v1/jobs/{reused['id']}", headers=second).status_code == 404
    retention.collect_garbage()
    assert artifact_files(storage_dir) == []
    # The next submission is parsed again, and starts a new seven days.
    fresh = start(client, second)
    assert fresh["status"] == "queued"
    assert expiry(fresh) - expiry(reused) == pytest.approx(
        timedelta(days=7), abs=timedelta(minutes=1)
    )


def test_a_reused_job_does_not_outlast_its_own_document(client, first, second, run, clock):
    older = upload_source(client, second, png())
    clock.advance(days=3)
    original = start(client, first)
    run()

    reused = submit(client, second, older).json()

    assert reused["status"] == "completed"
    assert expiry(original) - expiry(reused) > timedelta(days=2)
    (artifact,) = artifacts_of(client, second, reused["id"])
    assert artifact["expires_at"] == reused["expires_at"]
    # A third job gets the time that the files have, not that of the job it was found with.
    delete(client, first, original["id"])
    assert start(client, first)["expires_at"] == original["expires_at"]


def test_a_shared_file_outlives_the_natural_expiry_of_one_of_its_jobs(
    client, first, second, run, clock, retention, storage_dir
):
    older = upload_source(client, second, png())
    clock.advance(days=3)
    original = start(client, first)
    run()
    for path in (storage_dir / "artifacts/txt").iterdir():  # stored now, by the test's clock
        os.utime(path, (clock().timestamp(),) * 2)
    reused = submit(client, second, older).json()
    clock.advance(days=4)

    retention.collect_garbage()

    assert client.get(f"/v1/jobs/{reused['id']}", headers=second).status_code == 404
    assert contents(client, first, original["id"])
    assert artifact_files(storage_dir) == ["txt"]


# --- limits ---------------------------------------------------------------------------------


def test_reused_results_count_against_the_quota_of_the_key_that_reuses_them(
    client, first, new_key, run
):
    outputs = ["txt", "json", "pdf_searchable"]
    original = start(client, first, outputs)
    run()
    result = sum(item["size_bytes"] for item in artifacts_of(client, first, original["id"]))
    document = len(png())
    limited = new_key("limited", storage_bytes=document + result + 100)
    job = start(client, limited, outputs)
    # Twice the same files for one key: charged once.
    twin = submit(client, limited, job["source_id"], outputs).json()
    assert (job["status"], twin["status"]) == ("completed", "completed")

    def declare(size: int):
        declared = {"size_bytes": size, "sha256": "0" * 64}
        return client.post("/v1/uploads", json=declared, headers=limited)

    assert error_of(declare(101), 409)["code"] == "storage_quota_exceeded"
    assert declare(100).status_code == 201
    delete(client, limited, job["id"])
    assert declare(1).status_code == 409  # the twin still has the files

    delete(client, limited, twin["id"])

    assert declare(document + result).status_code == 201


def test_a_key_without_room_cannot_reuse_a_result(client, first, new_key, run):
    start(client, first)
    run()
    full = new_key("full", storage_bytes=len(png()))
    source_id = upload_source(client, full, png())

    refused = submit(client, full, source_id)

    assert error_of(refused, 409)["code"] == "storage_quota_exceeded"


def test_a_reused_result_needs_no_free_job_slot(client, first, new_key, run):
    start(client, first)
    run()
    busy = new_key("busy", concurrent_jobs=1)
    start(client, busy, content=png(scan(ink="Another")))

    assert start(client, busy)["status"] == "completed"


# --- ownership --------------------------------------------------------------------------------


def test_a_shared_result_is_reached_only_through_the_keys_own_job(client, first, second, run):
    original = start(client, first)
    run()
    reused = start(client, second)
    (theirs,), (own,) = (
        artifacts_of(client, headers, job["id"])
        for headers, job in ((first, original), (second, reused))
    )

    for headers, job, artifact in ((second, original, theirs), (first, reused, own)):
        for path in ("", "/artifacts", f"/artifacts/{artifact['id']}/content"):
            response = client.get(f"/v1/jobs/{job['id']}{path}", headers=headers)
            assert error_of(response, 404)["code"] == "job_not_found"
        assert client.delete(f"/v1/jobs/{job['id']}", headers=headers).status_code == 404
    crossed = download(client, second, reused["id"], theirs["id"])
    assert error_of(crossed, 404)["code"] == "artifact_not_found"
    assert contents(client, ADMIN, reused["id"]) == contents(client, ADMIN, original["id"])


# --- deletion ----------------------------------------------------------------------------------


@pytest.mark.parametrize("deleted_first", ["original", "reused"])
def test_a_shared_file_is_deleted_with_its_last_job(
    client, first, second, run, storage_dir, retention, deleted_first
):
    jobs = [(first, start(client, first)["id"])]
    run()
    jobs.append((second, start(client, second)["id"]))
    if deleted_first == "reused":
        jobs.reverse()
    (one, one_id), (other, other_id) = jobs
    expected = contents(client, other, other_id)

    delete(client, one, one_id)
    retention.collect_garbage()

    assert client.get(f"/v1/jobs/{one_id}", headers=one).status_code == 404
    assert contents(client, other, other_id) == expected
    assert artifact_files(storage_dir) == ["txt"]

    delete(client, other, other_id)

    assert [path for path in storage_dir.rglob("*") if path.is_file()] == []


def test_a_result_can_be_reused_after_the_job_that_made_it_was_deleted(
    client, first, second, run, engine, storage_dir
):
    original = start(client, first)
    run()
    expected = contents(client, first, original["id"])
    reused = start(client, second)
    delete(client, first, original["id"])

    third = start(client, first)

    assert third["status"] == "completed"
    assert third["expires_at"] == original["expires_at"]
    delete(client, second, reused["id"])
    assert contents(client, first, third["id"]) == expected
    delete(client, first, third["id"])
    assert artifact_files(storage_dir) == []
    assert start(client, second)["status"] == "queued"
    run()
    assert engine.seen_pages == [0, 0]


def test_a_shared_file_that_cannot_be_deleted_is_deleted_later(
    client, first, second, run, storage_dir, retention, monkeypatch
):
    original = start(client, first)
    run()
    reused = start(client, second)

    def fail(self, key) -> None:
        raise OSError("storage is down")

    with monkeypatch.context() as broken:
        broken.setattr(LocalStorage, "delete", fail)
        delete(client, first, original["id"])
        delete(client, second, reused["id"])
    assert artifact_files(storage_dir) == ["txt"]

    retention.collect_garbage()

    assert artifact_files(storage_dir) == []


def test_deleting_the_work_of_a_cancelled_job_later_keeps_shared_files(
    client, first, second, run, storage_dir, retention, monkeypatch
):
    """The cancelled job is for the same document, but its result would have been another."""
    original = start(client, first)["id"]
    run()
    reused = start(client, second)["id"]
    expected = contents(client, first, original)
    cancelled = start(client, first, ["markdown"])["id"]
    run(stages=CPU_STAGES)

    def fail(self, key) -> None:
        raise OSError("storage is down")

    with monkeypatch.context() as broken:
        broken.setattr(LocalStorage, "delete", fail)
        response = client.post(f"/v1/jobs/{cancelled}/cancel", headers=first)
    assert response.json()["status"] == "cancelled"
    work = storage_dir / "work"
    assert [path for path in work.rglob("*") if path.is_file()]

    assert retention.collect_garbage().failed == 0

    assert not [path for path in work.rglob("*") if path.is_file()]
    assert artifact_files(storage_dir) == ["txt"]
    assert contents(client, first, original) == contents(client, second, reused) == expected


def test_a_late_worker_does_not_delete_files_that_another_job_shares(
    client, first, second, run, new_worker, engine, clock, storage_dir
):
    """A worker hangs, and another one finishes its job. The result is reused and the job deleted.

    When the first worker goes on, it finds its job gone and cleans up what it stored.
    """
    original = start(client, first)["id"]
    reused = []

    class HangingStorage(LocalStorage):
        def put(self, key, content):
            super().put(key, content)
            if key.startswith("artifacts/") and not reused:
                reused.append(None)
                clock.advance(seconds=61)
                run()
                reused[0] = start(client, second)
                delete(client, first, original)

    new_worker(engine=engine, storage=HangingStorage(storage_dir)).run_pending()

    (job,) = reused
    assert job["status"] == "completed"
    assert contents(client, second, job["id"])


# --- simultaneous requests ------------------------------------------------------------------------


def on_postgresql(database) -> bool:
    return database.dialect.name == "postgresql"


@contextmanager
def paused_before(statement: str):
    """Hold up the first ``statement`` of any connection, so that something else can overtake it.

    Yields two events: that it is about to run, and that it may.
    """
    reached, resume = threading.Event(), threading.Event()

    def pause(conn, cursor, sql, parameters, context, executemany):
        if sql.startswith(statement) and not reached.is_set():
            reached.set()
            assert resume.wait(30)

    event.listen(Engine, "before_cursor_execute", pause)
    try:
        yield reached, resume
    finally:
        resume.set()
        event.remove(Engine, "before_cursor_execute", pause)


@pytest.mark.parametrize("shared", [False, True], ids=["only-job", "one-of-two"])
def test_deleting_a_job_waits_for_a_submission_that_is_reusing_its_result(
    client, first, second, new_key, run, database, storage_dir, shared
):
    """The submission has chosen the result, but its artifacts are not recorded yet."""
    original = start(client, first)["id"]
    run()
    jobs = [(first, original)]
    if shared:
        jobs.append((first, start(client, first)["id"]))
    source_id = upload_source(client, second, png())
    with ThreadPoolExecutor(3) as pool, paused_before("INSERT INTO artifacts") as (reached, resume):
        submitted = pool.submit(submit, client, second, source_id)
        assert reached.wait(30)
        deletions = [
            pool.submit(client.delete, f"/v1/jobs/{job_id}", headers=headers)
            for headers, job_id in jobs
        ]
        wait(deletions, timeout=1)  # as far as they get
        resume.set()
        job = submitted.result().json()
        statuses = [deletion.result().status_code for deletion in deletions]
    if not on_postgresql(database):
        # SQLite waits 5 s for a lock, which a busy machine can exceed. The client tries again.
        statuses = [
            client.delete(f"/v1/jobs/{job_id}", headers=headers).status_code
            if status == 500
            else status
            for status, (headers, job_id) in zip(statuses, jobs, strict=True)
        ]

    assert statuses == [204] * len(jobs)
    assert job["status"] == "completed"
    assert list(contents(client, second, job["id"])) == ["document.txt"]
    delete(client, second, job["id"])
    assert artifact_files(storage_dir) == []


def test_a_submission_does_not_reuse_a_result_that_is_being_deleted(
    client, first, second, run, storage_dir
):
    """The deletion has begun, but is not recorded yet."""
    original = start(client, first)["id"]
    run()
    source_id = upload_source(client, second, png())
    with ThreadPoolExecutor(2) as pool, paused_before("UPDATE artifacts") as (reached, resume):
        deleted = pool.submit(client.delete, f"/v1/jobs/{original}", headers=first)
        assert reached.wait(30)
        submitted = pool.submit(submit, client, second, source_id)
        wait([submitted], timeout=1)
        resume.set()
        assert deleted.result().status_code == 204
        job = submitted.result().json()

    assert job["status"] == "queued"
    run()
    assert list(contents(client, second, job["id"])) == ["document.txt"]


def test_a_result_reused_while_its_last_job_is_deleted_is_whole_or_made_again(
    client, first, second, run, database, storage_dir
):
    """SQLite has no row locks, so a request may fail there instead."""
    statuses = {202} if on_postgresql(database) else {202, 500}
    outcomes = set()
    with ThreadPoolExecutor(4) as pool:
        for _ in range(8):
            original = start(client, first)["id"]
            run()
            sources = [upload_source(client, second, png()) for _ in range(3)]
            deleted = pool.submit(client.delete, f"/v1/jobs/{original}", headers=first)
            answers = list(pool.map(lambda source: submit(client, second, source), sources))
            assert deleted.result().status_code == 204
            assert {answer.status_code for answer in answers} <= statuses
            jobs = [answer.json() for answer in answers if answer.status_code == 202]
            outcomes |= {job["status"] for job in jobs}
            run()
            for job in jobs:
                assert get_job(client, second, job["id"])["status"] == "completed"
                assert list(contents(client, second, job["id"])) == ["document.txt"]
            for job in jobs:
                delete(client, second, job["id"])
            assert artifact_files(storage_dir) == []
    assert outcomes <= {"completed", "queued"}


def test_simultaneous_deletions_of_every_sharing_job_delete_the_file(
    client, first, second, run, storage_dir
):
    with ThreadPoolExecutor(4) as pool:
        for _ in range(8):
            jobs = [(first, start(client, first)["id"])]
            run()
            jobs += [(second, start(client, second)["id"]) for _ in range(3)]

            answers = pool.map(
                lambda job: client.delete(f"/v1/jobs/{job[1]}", headers=job[0]), jobs
            )

            assert {answer.status_code for answer in answers} == {204}
            assert artifact_files(storage_dir) == []


# --- announcements and metrics ----------------------------------------------------------------------


def test_a_reused_result_is_announced_like_any_other(client, first, second, run):
    start(client, first)
    run()

    job = start(client, second, webhook=WEBHOOK)

    assert job["status"] == "completed"
    log = client.get("/v1/webhook-deliveries", headers=second).json()["deliveries"]
    assert [(item["job_id"], item["event"]) for item in log] == [(job["id"], "job.completed")]


def test_a_reused_result_works_with_an_idempotency_key(client, first, second, run):
    start(client, first)
    run()
    source_id = upload_source(client, second, png())
    headers = second | {"Idempotency-Key": "invoice-17"}

    job = submit(client, headers, source_id).json()

    assert job["status"] == "completed"
    assert submit(client, headers, source_id).json() == job


def test_reuse_is_counted(client, first, second, run):
    def counts() -> dict[str, float]:
        samples = {
            "hit": ("ocrd_result_cache_total", {"outcome": "hit"}),
            "miss": ("ocrd_result_cache_total", {"outcome": "miss"}),
            "submitted": ("ocrd_jobs_submitted_total", {}),
            "completed": ("ocrd_jobs_finished_total", {"status": "completed"}),
        }
        return {
            name: metrics.REGISTRY.get_sample_value(*sample) or 0
            for name, sample in samples.items()
        }

    before = counts()
    start(client, first)
    run()
    after_first = counts()
    start(client, second)

    after_second = counts()
    assert {name: after_first[name] - before[name] for name in before} == {
        "hit": 0, "miss": 1, "submitted": 1, "completed": 1,
    }
    assert {name: after_second[name] - after_first[name] for name in before} == {
        "hit": 1, "miss": 0, "submitted": 1, "completed": 1,
    }


def test_a_result_without_files_is_reused_too(client, first, second, run):
    """Such as the figures of a document that has none."""
    blank = png(scan(ink=""))
    start(client, first, ["figures"], content=blank)
    run()

    job = start(client, second, ["figures"], content=blank)

    assert job["status"] == "completed"
    assert artifacts_of(client, second, job["id"]) == []
