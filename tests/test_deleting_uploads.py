"""HTTP contract tests for deleting unfinished uploads and unused sources, with each storage driver."""

import hashlib
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import httpx2
import pytest
from api_helpers import BOOTSTRAP, bearer, create_key, error_of, png, submit, upload_source
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from ocrd_v2.api import create_app
from ocrd_v2.database import open_database
from ocrd_v2.rate_limiter import RateLimiter
from ocrd_v2.retention import Retention
from ocrd_v2.storage import open_storage

ADMIN = bearer(BOOTSTRAP)
CONTENT = png()
QUARANTINE = "quarantine/uploads/"
SOURCES = "documents/source/"


class HookedStorage:
    """A storage driver that runs an action once, before or after an operation on a prefix."""

    def __init__(self, driver) -> None:
        self._driver = driver
        self._hooks = {}

    def __getattr__(self, name: str):
        return getattr(self._driver, name)

    def hook(self, when: str, operation: str, prefix: str, action) -> None:
        self._hooks[when, operation, prefix] = action

    def _run(self, when: str, operation: str, key: str) -> None:
        for hook in list(self._hooks):
            if hook[:2] == (when, operation) and key.startswith(hook[2]):
                self._hooks.pop(hook)()

    def put(self, key, content) -> None:
        self._run("before", "put", key)
        self._driver.put(key, content)
        self._run("after", "put", key)

    def size(self, key) -> int:
        self._run("before", "size", key)
        return self._driver.size(key)

    def delete(self, key) -> None:
        self._run("before", "delete", key)
        self._driver.delete(key)
        self._run("after", "delete", key)


@pytest.fixture
def storage(storage_settings):
    return HookedStorage(open_storage(storage_settings))


@pytest.fixture
def client(settings, storage_settings, storage, queue, redis_client, clock):
    app = create_app(
        replace(settings, storage=storage_settings),
        storage=storage,
        queue=queue,
        rate_limiter=RateLimiter(redis_client),
        clock=clock,
    )
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def headers(client):
    """A key that can only parse, with room for one copy of ``CONTENT``."""
    issued = create_key(client, "invoice-app", ["parse"])
    changed = client.patch(
        f"/v1/admin/keys/{issued['key']['id']}",
        json={"limit_overrides": {"storage_bytes": len(CONTENT)}},
        headers=ADMIN,
    )
    assert changed.status_code == 200, changed.text
    return bearer(issued["token"])


def declare(client, headers, content: bytes = CONTENT):
    declared = {"size_bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}
    return client.post("/v1/uploads", json=declared, headers=headers)


def start_upload(client, headers, content: bytes = CONTENT) -> str:
    response = declare(client, headers, content)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def send(client, headers, upload_id: str, content: bytes = CONTENT):
    return client.put(f"/v1/uploads/{upload_id}/content", content=content, headers=headers)


def finalize(client, headers, upload_id: str):
    return client.post(f"/v1/uploads/{upload_id}/finalize", headers=headers)


def delete(client, headers, upload_id: str):
    return client.delete(f"/v1/uploads/{upload_id}", headers=headers)


def test_deleting_a_refused_upload_frees_its_storage_at_once(client, headers, stored):
    refused = b"just some text".ljust(len(CONTENT))
    upload_id = start_upload(client, headers, refused)
    assert send(client, headers, upload_id, refused).status_code == 204
    assert error_of(finalize(client, headers, upload_id), 422)["code"] == "unsupported_input"
    full = error_of(declare(client, headers), 409)
    assert full["code"] == "storage_quota_exceeded"
    assert "documents without a job" in full["message"]
    assert "unfinished uploads" in full["message"]

    response = delete(client, headers, upload_id)

    assert (response.status_code, response.content) == (204, b"")
    assert stored() == []
    assert declare(client, headers).status_code == 201
    for gone in (
        delete(client, headers, upload_id),
        send(client, headers, upload_id),
        finalize(client, headers, upload_id),
    ):
        assert error_of(gone, 404)["code"] == "upload_not_found"


@pytest.fixture
def sent_upload(client, headers) -> str:
    """The ID of an upload whose content is in quarantine, ready to finalize."""
    upload_id = start_upload(client, headers)
    assert send(client, headers, upload_id).status_code == 204
    return upload_id


@pytest.mark.parametrize(
    ("request_again", "stores"), [(send, QUARANTINE), (finalize, SOURCES)], ids=["send", "finalize"]
)
def test_what_is_stored_while_the_upload_is_deleted_does_not_stay(
    client, headers, storage, stored, sent_upload, request_again, stores
):
    """The deletion has gone through storage, and is not over yet, when the content arrives."""
    files_deleted, content_stored = threading.Event(), threading.Event()
    deletions = []

    def finish_after_the_content_is_stored() -> None:
        files_deleted.set()
        content_stored.wait(10)

    with ThreadPoolExecutor(1) as pool:

        def start_deleting() -> None:
            deletions.append(pool.submit(delete, client, headers, sent_upload))
            assert files_deleted.wait(10)

        storage.hook("after", "delete", SOURCES, finish_after_the_content_is_stored)
        storage.hook("before", "put", stores, start_deleting)
        if request_again is finalize:  # which then waits for the deletion to end
            storage.hook("after", "put", stores, content_stored.set)
        overtaken = request_again(client, headers, sent_upload)
        content_stored.set()

        assert deletions[0].result().status_code == 204
    assert error_of(overtaken, 404)["code"] == "upload_not_found"
    assert stored() == []
    assert declare(client, headers).status_code == 201


@pytest.mark.parametrize(
    ("operation", "prefix"), [("size", QUARANTINE), ("put", SOURCES)], ids=["checking", "promoting"]
)
def test_a_finalize_overtaken_by_a_deletion_leaves_no_document(
    client, headers, storage, stored, sent_upload, operation, prefix
):
    deletions = []
    storage.hook(
        "before", operation, prefix, lambda: deletions.append(delete(client, headers, sent_upload))
    )

    finalized = finalize(client, headers, sent_upload)

    assert [deletion.status_code for deletion in deletions] == [204]
    assert error_of(finalized, 404)["code"] == "upload_not_found"
    assert stored() == []
    assert declare(client, headers).status_code == 201


def storage_failure() -> None:
    raise OSError("storage is down")


def test_an_upload_whose_content_cannot_be_deleted_yet_is_gone_but_still_counts(
    client, headers, storage, stored, sent_upload
):
    storage.hook("before", "delete", QUARANTINE, storage_failure)

    assert delete(client, headers, sent_upload).status_code == 204

    for gone in (send, finalize, delete):
        error = error_of(gone(client, headers, sent_upload), 404)
        assert "No upload has ID" in error["message"]  # it did not expire
    assert stored() == [QUARANTINE + sent_upload]
    storage.hook("before", "delete", QUARANTINE, storage_failure)
    assert error_of(declare(client, headers), 409)["code"] == "storage_quota_exceeded"

    assert declare(client, headers).status_code == 201  # which deletes the content first
    assert stored() == []


def test_a_finalize_cannot_bring_back_an_upload_that_is_being_deleted(
    client, headers, storage, stored, sent_upload
):
    """Its row is still there, because its content could not be deleted."""

    def delete_during_an_outage() -> None:
        storage.hook("before", "delete", QUARANTINE, storage_failure)
        assert delete(client, headers, sent_upload).status_code == 204

    storage.hook("before", "put", SOURCES, delete_during_an_outage)

    finalized = finalize(client, headers, sent_upload)

    assert error_of(finalized, 404)["code"] == "upload_not_found"
    assert stored() == [QUARANTINE + sent_upload]
    assert declare(client, headers).status_code == 201
    assert stored() == []


def test_a_finalize_never_makes_a_document_of_deleted_content(
    client, headers, storage, stored, sent_upload, database_url, clock
):
    """The upload expires during the finalize, and its row cannot be deleted after its files."""
    database = open_database(database_url)
    collections = []

    def fail_the_next_commit() -> None:
        @event.listens_for(database, "commit", once=True)
        def fail(connection) -> None:
            raise OperationalError("COMMIT", {}, Exception("connection lost"))

    def collect_garbage() -> None:
        clock.advance(hours=25)
        storage.hook("after", "delete", SOURCES, fail_the_next_commit)
        collections.append(Retention(database, storage, clock=clock).collect_garbage())

    storage.hook("after", "put", SOURCES, collect_garbage)
    finalized = finalize(client, headers, sent_upload)
    database.dispose()

    assert [collected.failed for collected in collections] == [1]
    assert stored() == []
    assert error_of(finalized, 404)["code"] == "upload_not_found"
    assert declare(client, headers).status_code == 201


def until_it_is_answered(request, *args):
    """Repeat a request that SQLite refused because another one held its lock for too long."""
    for _ in range(5):
        try:
            return request(*args)
        except OperationalError as exc:
            if "database is locked" not in str(exc):
                raise
    return request(*args)


def test_simultaneous_requests_leave_a_document_or_nothing(
    client, headers, storage_settings, stored
):
    if sys.platform == "win32" and isinstance(storage_settings, Path):
        pytest.skip("Windows cannot replace or delete a file another thread has open")
    with ThreadPoolExecutor(3) as pool:
        for _ in range(15):
            upload_id = start_upload(client, headers)
            send(client, headers, upload_id)
            requests = [
                pool.submit(until_it_is_answered, action, client, headers, upload_id)
                for action in (finalize, send, delete)
            ]
            finalized, sent, deleted = (request.result() for request in requests)

            assert sent.status_code in (204, 404, 409)
            if deleted.status_code == 204:
                assert finalized.status_code == 404
                assert stored() == []  # and the next upload fits in the quota
            else:
                assert (deleted.status_code, finalized.status_code) == (409, 200)
                source_id = finalized.json()["id"]
                assert stored() == [SOURCES + source_id]
                assert delete_source(client, headers, source_id).status_code == 204


def test_a_finalized_upload_is_not_deleted(client, headers, storage, stored, sent_upload):
    late = []
    storage.hook(  # just after the finalize has been recorded
        "before", "delete", QUARANTINE, lambda: late.append(delete(client, headers, sent_upload))
    )
    source_id = finalize(client, headers, sent_upload).json()["id"]

    for refused in (*late, delete(client, headers, sent_upload), delete(client, ADMIN, sent_upload)):
        error = error_of(refused, 409)
        assert error["code"] == "upload_finalized"
        assert source_id in error["message"]
    assert len(late) == 1
    assert stored() == [SOURCES + source_id]


def test_a_key_that_can_upload_can_delete_its_own_uploads(client, headers, stored, sent_upload):
    stranger = bearer(create_key(client, "other-app", ["parse", "delete"])["token"])
    reader = bearer(create_key(client, "dashboard", ["read", "delete"])["token"])

    assert error_of(delete(client, {}, sent_upload), 401)["code"] == "invalid_api_key"
    assert error_of(delete(client, reader, sent_upload), 403)["code"] == "insufficient_scope"
    assert error_of(delete(client, stranger, sent_upload), 404)["code"] == "upload_not_found"
    assert stored() == [QUARANTINE + sent_upload]

    assert delete(client, ADMIN, sent_upload).status_code == 204
    assert delete(client, headers, start_upload(client, headers)).status_code == 204
    for unknown in ("upl_missing", "upl_" + "0" * 32, "upl_%00"):  # PostgreSQL rejects NUL
        assert error_of(delete(client, headers, unknown), 404)["code"] == "upload_not_found"


@pytest.mark.parametrize("storage_settings", ["s3"], indirect=True)
@pytest.mark.parametrize("finalized", [False, True], ids=["upload", "source"])
@pytest.mark.parametrize("next_step", ["upload", "collection"])
def test_what_a_presigned_url_stores_after_the_deletion_counts_until_it_is_deleted(
    client, headers, stored, storage, database_url, clock, finalized, next_step
):
    """Otherwise a key could store any amount by deleting its uploads before it sends them."""
    upload_id = start_upload(client, headers)
    presigned = client.post(f"/v1/uploads/{upload_id}/presigned-url", headers=headers).json()

    def send_to_storage() -> None:
        sent = httpx2.put(presigned["url"], headers=presigned["headers"], content=CONTENT)
        assert sent.status_code == 200

    if finalized:
        send_to_storage()
        source_id = finalize(client, headers, upload_id).json()["id"]
        assert delete_source(client, headers, source_id).status_code == 204
    else:
        assert delete(client, headers, upload_id).status_code == 204
    assert stored() == []
    send_to_storage()

    for gone in (finalize, delete):
        assert error_of(gone(client, headers, upload_id), 404)["code"] == "upload_not_found"
    assert error_of(declare(client, headers), 409)["code"] == "storage_quota_exceeded"
    clock.advance(hours=1, seconds=121)
    if next_step == "collection":
        assert collected_uploads(database_url, storage, clock) == 1
        assert stored() == []
    assert declare(client, headers).status_code == 201
    assert stored() == []


def collected_uploads(database_url, storage, clock) -> int:
    """How many uploads a garbage collection deletes now."""
    database = open_database(database_url)
    try:
        return Retention(database, storage, clock=clock).collect_garbage().uploads
    finally:
        database.dispose()


@pytest.mark.parametrize("storage_settings", ["s3"], indirect=True)
def test_a_transfer_that_is_under_way_when_its_upload_is_deleted_counts_too(
    client, headers, stored, storage, database_url, clock
):
    """It may end after its URL has. Otherwise a key could repeat this every two minutes."""
    upload_id = start_upload(client, headers)
    presigned = client.post(f"/v1/uploads/{upload_id}/presigned-url", headers=headers).json()
    under_way, go_on = threading.Event(), threading.Event()

    def slowly():
        yield CONTENT[:100]
        under_way.set()
        assert go_on.wait(60)
        yield CONTENT[100:]

    with ThreadPoolExecutor(1) as pool:
        size = {"Content-Length": str(len(CONTENT))}
        transfer = pool.submit(
            httpx2.put, presigned["url"], headers=presigned["headers"] | size, content=slowly()
        )
        try:
            assert under_way.wait(30)
            assert delete(client, headers, upload_id).status_code == 204
            clock.advance(seconds=121)  # the URL has ended
            assert collected_uploads(database_url, storage, clock) == 0
            assert error_of(declare(client, headers), 409)["code"] == "storage_quota_exceeded"
        finally:
            go_on.set()
        assert transfer.result().status_code == 200
    assert stored() == [QUARANTINE + upload_id]
    assert error_of(declare(client, headers), 409)["code"] == "storage_quota_exceeded"

    clock.advance(hours=1)

    assert collected_uploads(database_url, storage, clock) == 1
    assert stored() == []
    assert declare(client, headers).status_code == 201


@pytest.mark.parametrize("storage_settings", ["s3"], indirect=True)
def test_a_presigned_url_requested_while_the_upload_is_deleted_is_not_given_out(
    client, headers, storage, monkeypatch
):
    upload_id = start_upload(client, headers)
    presign = storage.presign_put

    def delete_meanwhile(*args, **options):
        assert delete(client, headers, upload_id).status_code == 204
        return presign(*args, **options)

    monkeypatch.setattr(storage, "presign_put", delete_meanwhile, raising=False)

    response = client.post(f"/v1/uploads/{upload_id}/presigned-url", headers=headers)

    assert error_of(response, 404)["code"] == "upload_not_found"
    assert declare(client, headers).status_code == 201


def test_openapi_documents_deleting_an_upload(settings):
    with TestClient(create_app(settings)) as client:
        paths = client.get("/openapi.json").json()["paths"]
    operation = paths["/v1/uploads/{upload_id}"]["delete"]

    assert operation["security"] == [{"ApiKey": ["parse"]}]
    assert "`parse`" in operation["description"]
    assert {"204", "401", "403", "422"} <= set(operation["responses"])
    assert "`upload_not_found`" in operation["responses"]["404"]["description"]
    assert "`upload_finalized`" in operation["responses"]["409"]["description"]


# --- sources ----------------------------------------------------------------------------


def delete_source(client, headers, source_id: str):
    return client.delete(f"/v1/sources/{source_id}", headers=headers)


def test_deleting_a_source_without_a_job_frees_its_storage_at_once(
    client, headers, stored, sent_upload
):
    source_id = finalize(client, headers, sent_upload).json()["id"]
    assert error_of(declare(client, headers), 409)["code"] == "storage_quota_exceeded"

    response = delete_source(client, headers, source_id)

    assert (response.status_code, response.content) == (204, b"")
    assert stored() == []
    assert declare(client, headers).status_code == 201
    for gone in (delete_source(client, headers, source_id), submit(client, headers, source_id)):
        assert error_of(gone, 404)["code"] == "source_not_found"
    for gone in (finalize(client, headers, sent_upload), delete(client, headers, sent_upload)):
        assert error_of(gone, 404)["code"] == "upload_not_found"


@pytest.fixture
def app_headers(client):
    """A key with every scope that applications have, and the default quota."""
    return bearer(create_key(client, "scanner", ["parse", "read", "delete"])["token"])


def test_a_source_with_jobs_is_deleted_only_with_them(client, app_headers, stored):
    source_id = upload_source(client, app_headers, CONTENT)
    jobs = [submit(client, app_headers, source_id).json()["id"] for _ in range(2)]
    client.post(f"/v1/jobs/{jobs[0]}/cancel", headers=app_headers)

    for job_id in jobs:
        for headers in (app_headers, ADMIN):
            error = error_of(delete_source(client, headers, source_id), 409)
            assert error["code"] == "source_in_use"
            assert "Delete them instead" in error["message"]
        assert stored() == [SOURCES + source_id]
        assert client.delete(f"/v1/jobs/{job_id}", headers=app_headers).status_code == 204

    assert error_of(delete_source(client, app_headers, source_id), 404)["code"] == "source_not_found"
    assert stored() == []


def test_a_key_that_can_upload_can_delete_its_own_sources(client, headers, stored, sent_upload):
    source_id = finalize(client, headers, sent_upload).json()["id"]
    stranger = bearer(create_key(client, "other-app", ["parse", "delete"])["token"])
    reader = bearer(create_key(client, "dashboard", ["read", "delete"])["token"])

    assert error_of(delete_source(client, {}, source_id), 401)["code"] == "invalid_api_key"
    assert error_of(delete_source(client, reader, source_id), 403)["code"] == "insufficient_scope"
    assert error_of(delete_source(client, stranger, source_id), 404)["code"] == "source_not_found"
    assert stored() == [SOURCES + source_id]

    assert delete_source(client, ADMIN, source_id).status_code == 204
    for unknown in ("src_missing", "src_" + "0" * 32, "src_%00"):  # PostgreSQL rejects NUL
        assert error_of(delete_source(client, headers, unknown), 404)["code"] == "source_not_found"


def test_a_source_whose_file_cannot_be_deleted_yet_is_gone_at_once(
    client, headers, storage, stored, sent_upload, database_url, clock
):
    source_id = finalize(client, headers, sent_upload).json()["id"]
    storage.hook("before", "delete", SOURCES, storage_failure)

    assert delete_source(client, headers, source_id).status_code == 204

    assert error_of(delete_source(client, headers, source_id), 404)["code"] == "source_not_found"
    assert error_of(submit(client, headers, source_id), 404)["code"] == "source_not_found"
    assert stored() == [SOURCES + source_id]
    assert declare(client, headers).status_code == 201  # the key cannot do more about it
    database = open_database(database_url)
    assert Retention(database, storage, clock=clock).collect_garbage().sources == 1
    database.dispose()
    assert stored() == []


def test_a_source_submitted_while_it_is_deleted_is_kept_or_refused(client, app_headers, stored):
    """Never accepted and then deleted. SQLite has no row locks, so it may fail instead."""
    refusals = {404} if "OCRD_TEST_DATABASE_URL" in os.environ else {404, 500}
    with ThreadPoolExecutor(2) as pool:
        for _ in range(15):
            source_id = upload_source(client, app_headers, CONTENT)
            deleting = pool.submit(delete_source, client, app_headers, source_id)
            submitted = submit(client, app_headers, source_id)
            deleted = deleting.result()
            if submitted.status_code == 202:
                assert error_of(deleted, 409)["code"] == "source_in_use"
                assert stored() == [SOURCES + source_id]
                path = f"/v1/jobs/{submitted.json()['id']}"
                assert client.delete(path, headers=app_headers).status_code == 204
            else:
                assert (deleted.status_code, submitted.status_code in refusals) == (204, True)
            assert stored() == []


def test_openapi_documents_deleting_a_source(settings):
    with TestClient(create_app(settings)) as client:
        paths = client.get("/openapi.json").json()["paths"]
    operation = paths["/v1/sources/{source_id}"]["delete"]

    assert operation["security"] == [{"ApiKey": ["parse"]}]
    assert "`parse`" in operation["description"]
    assert {"204", "401", "403", "422"} <= set(operation["responses"])
    assert "`source_not_found`" in operation["responses"]["404"]["description"]
    assert "`source_in_use`" in operation["responses"]["409"]["description"]
