"""HTTP contract tests for per-key limits: overrides, request rate, sizes, jobs and storage."""

import hashlib
import io
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import fakeredis
import pikepdf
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
from engine_spies import WidthRecorder
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.engine import Engine

from ocrd_v2 import IngestLimits
from ocrd_v2.api import ApiSettings, create_app
from ocrd_v2.database import connect
from ocrd_v2.errors import ConfigurationError, RateLimitedError
from ocrd_v2.rate_limiter import RateLimiter
from ocrd_v2.storage import LocalStorage
from ocrd_v2.uploads import uploads_table
from ocrd_v2.worker import CPU_STAGES, GPU_STAGES

ADMIN = bearer(BOOTSTRAP)
MIB = 1 << 20

LIMITS = {
    "OCRD_MAX_FILE_BYTES": str(8 * MIB),
    "OCRD_MAX_PAGES": "40",
    "OCRD_KEY_DEFAULT_REQUESTS_PER_MINUTE": "100",
    "OCRD_KEY_MAX_REQUESTS_PER_MINUTE": "200",
    "OCRD_KEY_DEFAULT_UPLOAD_BYTES": str(2 * MIB),
    "OCRD_KEY_DEFAULT_PAGES_PER_DOCUMENT": "10",
    "OCRD_KEY_DEFAULT_CONCURRENT_JOBS": "3",
    "OCRD_KEY_MAX_CONCURRENT_JOBS": "5",
    "OCRD_KEY_DEFAULT_STORAGE_BYTES": str(16 * MIB),
    "OCRD_KEY_MAX_STORAGE_BYTES": str(32 * MIB),
}
DEFAULTS = {
    "requests_per_minute": 100,
    "upload_bytes": 2 * MIB,
    "pages_per_document": 10,
    "concurrent_jobs": 3,
    "storage_bytes": 16 * MIB,
}
MAXIMUMS = {
    "requests_per_minute": 200,
    "upload_bytes": 8 * MIB,
    "pages_per_document": 40,
    "concurrent_jobs": 5,
    "storage_bytes": 32 * MIB,
}
NO_OVERRIDES = dict.fromkeys(DEFAULTS)


class RequestClock:
    """The rate limiter's clock, which stands still until a test moves it."""

    now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def request_clock():
    return RequestClock()


@pytest.fixture
def start(database_url, storage_dir, queue, redis_client, request_clock):
    """Start the API with ``LIMITS`` in its environment, changed by ``environ``."""
    clients = []
    limiter = RateLimiter(redis_client, clock=request_clock)

    def start(**environ: str) -> TestClient:
        env = {
            "OCRD_DATABASE_URL": database_url,
            "OCRD_REDIS_URL": "redis://unused.invalid",
            "OCRD_STORAGE_DIR": str(storage_dir),
            "OCRD_BOOTSTRAP_ADMIN_KEY": BOOTSTRAP,
        }
        settings = ApiSettings.from_env(env | LIMITS | environ)
        client = TestClient(create_app(settings, queue=queue, rate_limiter=limiter))
        clients.append(client.__enter__())
        return client

    yield start
    for client in clients:
        client.__exit__(None, None, None)


def override(client, key: dict, **limits):
    path = f"/v1/admin/keys/{key['id']}"
    return client.patch(path, json={"limit_overrides": limits}, headers=ADMIN)


# --- defaults, maximums and overrides ---------------------------------------------


def test_a_key_gets_the_default_limits_from_the_environment(start):
    key = create_key(start(), "app", ["parse"])["key"]

    assert key["limits"] == DEFAULTS
    assert key["limit_overrides"] == NO_OVERRIDES


def test_uploads_and_pages_default_to_the_service_wide_limits(start):
    client = start(OCRD_KEY_DEFAULT_UPLOAD_BYTES="", OCRD_KEY_DEFAULT_PAGES_PER_DOCUMENT="")

    limits = create_key(client, "app", ["parse"])["key"]["limits"]

    assert limits["upload_bytes"] == 8 * MIB
    assert limits["pages_per_document"] == 40


def test_an_admin_can_read_the_default_and_maximum_of_every_limit(start):
    client = start()
    override(client, create_key(client, "app", ["parse"])["key"], concurrent_jobs=1)

    answer = client.get("/v1/admin/key-limits", headers=ADMIN)

    assert answer.status_code == 200, answer.text
    assert answer.json() == {"defaults": DEFAULTS, "maximums": MAXIMUMS}


def test_an_admin_overrides_and_resets_a_keys_limits(start):
    client = start()
    body = {"name": "app", "scopes": ["parse"], "limit_overrides": {"concurrent_jobs": 1}}
    created = client.post("/v1/admin/keys", json=body, headers=ADMIN)
    assert created.status_code == 201, created.text
    key = created.json()["key"]
    assert key["limits"] == DEFAULTS | {"concurrent_jobs": 1}

    changed = override(client, key, requests_per_minute=7, storage_bytes=5).json()
    assert changed["limits"] == DEFAULTS | {
        "concurrent_jobs": 1, "requests_per_minute": 7, "storage_bytes": 5
    }
    assert changed["limit_overrides"] == NO_OVERRIDES | {
        "concurrent_jobs": 1, "requests_per_minute": 7, "storage_bytes": 5
    }

    override(client, key, concurrent_jobs=None, storage_bytes=None)
    path = f"/v1/admin/keys/{key['id']}"
    renamed = client.patch(path, json={"name": "renamed"}, headers=ADMIN).json()
    assert renamed["limit_overrides"] == NO_OVERRIDES | {"requests_per_minute": 7}
    assert client.get(path, headers=ADMIN).json() == renamed
    rotated = client.post(f"{path}/rotate", headers=ADMIN).json()["key"]
    assert rotated["limits"] == DEFAULTS | {"requests_per_minute": 7}


@pytest.mark.parametrize("name", MAXIMUMS)
def test_an_override_can_reach_the_maximum_but_not_pass_it(start, name):
    client = start()
    key = create_key(client, "app", ["parse"])["key"]

    allowed = override(client, key, **{name: MAXIMUMS[name]})
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["limits"][name] == MAXIMUMS[name]

    refused = error_of(override(client, key, **{name: MAXIMUMS[name] + 1}), 422)
    assert refused["code"] == "limit_above_maximum"
    assert name in refused["message"] and str(MAXIMUMS[name]) in refused["message"]
    body = {"name": "x", "scopes": ["read"], "limit_overrides": {name: MAXIMUMS[name] + 1}}
    created = client.post("/v1/admin/keys", json=body, headers=ADMIN)
    assert error_of(created, 422)["code"] == "limit_above_maximum"
    keys = client.get("/v1/admin/keys", headers=ADMIN).json()["keys"]
    assert [k["limits"][name] for k in keys] == [DEFAULTS[name], MAXIMUMS[name]]


@pytest.mark.parametrize("limits", [{"concurrent_jobs": 0}, {"storage_bytes": -1}, {"pages_per_day": 5}])
def test_a_malformed_override_is_refused(start, limits):
    client = start()
    key = create_key(client, "app", ["parse"])["key"]

    assert error_of(override(client, key, **limits), 422)["code"] == "invalid_request"


def test_a_misplaced_limit_is_refused_rather_than_ignored(start):
    client = start()
    key = create_key(client, "app", ["parse"])["key"]
    misplaced = {"limits": {"concurrent_jobs": 1}}

    changed = client.patch(f"/v1/admin/keys/{key['id']}", json=misplaced, headers=ADMIN)
    body = {"name": "x", "scopes": ["read"]} | misplaced
    created = client.post("/v1/admin/keys", json=body, headers=ADMIN)

    for response in (changed, created):
        assert error_of(response, 422)["code"] == "invalid_request"


def test_lowering_a_maximum_also_lowers_existing_overrides(start):
    before = start()
    created = create_key(before, "app", ["parse"])
    override(before, created["key"], concurrent_jobs=5)

    after = start(OCRD_KEY_MAX_CONCURRENT_JOBS="4")

    path = f"/v1/admin/keys/{created['key']['id']}"
    key = after.get(path, headers=ADMIN).json()
    assert key["limits"]["concurrent_jobs"] == 4
    assert key["limit_overrides"]["concurrent_jobs"] == 5
    # The old override does not get in the way of other changes.
    assert after.patch(path, json={"name": "renamed"}, headers=ADMIN).status_code == 200


@pytest.mark.parametrize(
    ("environ", "messages"),
    [
        (
            {"OCRD_KEY_DEFAULT_CONCURRENT_JOBS": "6"},
            ["OCRD_KEY_DEFAULT_CONCURRENT_JOBS", "OCRD_KEY_MAX_CONCURRENT_JOBS"],
        ),
        (
            {"OCRD_KEY_DEFAULT_PAGES_PER_DOCUMENT": "41"},
            ["OCRD_KEY_DEFAULT_PAGES_PER_DOCUMENT", "OCRD_MAX_PAGES"],
        ),
        ({"OCRD_KEY_DEFAULT_STORAGE_BYTES": "0"}, ["OCRD_KEY_DEFAULT_STORAGE_BYTES"]),
        ({"OCRD_KEY_MAX_REQUESTS_PER_MINUTE": "many"}, ["OCRD_KEY_MAX_REQUESTS_PER_MINUTE"]),
        ({"OCRD_ANONYMOUS_REQUESTS_PER_MINUTE": "0"}, ["OCRD_ANONYMOUS_REQUESTS_PER_MINUTE"]),
        ({"OCRD_ANONYMOUS_REQUESTS_PER_MINUTE": "1.5"}, ["OCRD_ANONYMOUS_REQUESTS_PER_MINUTE"]),
    ],
    ids=[
        "default-above-maximum",
        "default-above-service-limit",
        "zero",
        "not-a-number",
        "anonymous-zero",
        "anonymous-not-a-number",
    ],
)
def test_invalid_limit_settings_stop_startup(start, environ, messages):
    with pytest.raises(ConfigurationError) as raised:
        start(**environ)

    for message in messages:
        assert message in str(raised.value)


def test_overlapping_changes_to_one_key_are_all_kept(start, database_url):
    """SQLite ignores row locks, so another change can commit between a change's read and write."""
    if not database_url.startswith("sqlite"):
        pytest.skip("PostgreSQL's row locks make the second change wait")
    client = start()
    key = create_key(client, "app", ["parse"])["key"]
    path = f"/v1/admin/keys/{key['id']}"
    overlapping = [{"limit_overrides": {"concurrent_jobs": 1}, "name": "renamed"}]
    answers = []

    def change_meanwhile(conn, cursor, statement, *_) -> None:
        if statement.startswith("UPDATE api_keys") and overlapping:
            answers.append(client.patch(path, json=overlapping.pop(), headers=ADMIN))

    event.listen(Engine, "before_cursor_execute", change_meanwhile)
    try:
        body = {"limit_overrides": {"requests_per_minute": 7}, "scopes": ["read"]}
        answers.append(client.patch(path, json=body, headers=ADMIN))
    finally:
        event.remove(Engine, "before_cursor_execute", change_meanwhile)

    assert [answer.status_code for answer in answers] == [200, 200]
    stored = client.get(path, headers=ADMIN).json()
    assert (stored["name"], stored["scopes"]) == ("renamed", ["read"])
    assert stored["limit_overrides"] == NO_OVERRIDES | {
        "concurrent_jobs": 1, "requests_per_minute": 7
    }


# --- request rate -------------------------------------------------------------------


def key_with(client, name: str = "app", scopes=("parse", "read"), **limits):
    """The request headers of a new key with these limit overrides."""
    created = create_key(client, name, list(scopes))
    response = override(client, created["key"], **limits)
    assert response.status_code == 200, response.text
    return bearer(created["token"])


def list_jobs(client, headers):
    return client.get("/v1/jobs", headers=headers)


def test_requests_over_the_rate_are_refused_until_time_passes(start, request_clock):
    client = start()
    headers = key_with(client, requests_per_minute=4)

    assert [list_jobs(client, headers).status_code for _ in range(4)] == [200] * 4
    refused = list_jobs(client, headers)

    error = error_of(refused, 429)
    assert error["code"] == "rate_limited"
    assert "4 requests per minute" in error["message"]
    assert refused.headers["retry-after"] == "15"
    request_clock.now += 14
    assert list_jobs(client, headers).headers["retry-after"] == "1"
    request_clock.now += 1
    assert list_jobs(client, headers).status_code == 200
    assert list_jobs(client, headers).status_code == 429


def test_an_idle_key_regains_its_whole_allowance_but_no_more(start, request_clock):
    client = start()
    headers = key_with(client, requests_per_minute=3)

    for idle in (0, 60, 3600):
        request_clock.now += idle
        assert [list_jobs(client, headers).status_code for _ in range(4)] == [200, 200, 200, 429]


def test_each_key_has_its_own_rate_on_every_route(start):
    client = start()
    first = key_with(client, "first", requests_per_minute=2)
    second = key_with(client, "second", requests_per_minute=2)

    assert client.post("/v1/uploads", json={}, headers=first).status_code == 422
    assert client.get("/v1/admin/keys", headers=first).status_code == 403
    for response in (
        client.post("/v1/uploads", json={}, headers=first),
        client.get("/v1/admin/keys", headers=first),
        list_jobs(client, first),
    ):
        assert error_of(response, 429)["code"] == "rate_limited"
    assert list_jobs(client, second).status_code == 200


def test_a_request_with_a_malformed_body_counts(start):
    client = start()
    headers = key_with(client, requests_per_minute=1)

    headers = headers | {"Content-Type": "application/json"}

    codes = [client.post("/v1/jobs", content=b"{", headers=headers).status_code for _ in range(2)]

    assert codes == [422, 429]


def from_address(client, address: str) -> TestClient:
    """The same API, reached from another client address."""
    return TestClient(client.app, client=(address, 50000))


ANONYMOUS = {"OCRD_ANONYMOUS_REQUESTS_PER_MINUTE": "4"}


def test_requests_without_a_valid_key_are_limited_by_address(start, request_clock):
    client = from_address(start(**ANONYMOUS), "192.0.2.1")
    unknown = bearer("ocrd_ffffffffffff_" + "x" * 43)
    attempts = [
        lambda: list_jobs(client, {}),
        lambda: list_jobs(client, unknown),
        lambda: client.get("/openapi.json"),
        lambda: client.get("/no-such-page", headers=unknown),
    ]
    assert [attempt().status_code for attempt in attempts] == [401, 401, 200, 404]

    for attempt in attempts:
        refused = attempt()
        error = error_of(refused, 429)
        assert error["code"] == "rate_limited"
        assert "without a valid API key" in error["message"]
        assert refused.headers["retry-after"] == "15"

    other = from_address(client, "192.0.2.2")
    assert list_jobs(other, {}).status_code == 401
    request_clock.now += 15
    assert list_jobs(client, {}).status_code == 401


def test_a_revoked_key_counts_as_no_key(start):
    client = start()
    created = create_key(client, "app", ["read"])
    client.post(f"/v1/admin/keys/{created['key']['id']}/revoke", headers=ADMIN)
    limited = from_address(start(**ANONYMOUS), "192.0.2.1")

    codes = [list_jobs(limited, bearer(created["token"])).status_code for _ in range(5)]

    assert codes == [401] * 4 + [429]


def test_a_valid_key_works_from_an_address_that_is_out_of_requests(start):
    client = from_address(start(**ANONYMOUS), "192.0.2.1")
    headers = key_with(client)
    assert [list_jobs(client, {}).status_code for _ in range(5)] == [401] * 4 + [429]

    assert list_jobs(client, headers).status_code == 200


def test_an_ipv6_network_counts_as_one_address(start):
    """One client usually has a whole /64 to pick addresses from."""
    client = start(**ANONYMOUS)
    addresses = [f"2001:db8:0:1::{n}" for n in range(1, 6)]

    codes = [list_jobs(from_address(client, a), {}).status_code for a in addresses]

    assert codes == [401] * 4 + [429]
    assert list_jobs(from_address(client, "2001:db8:0:2::1"), {}).status_code == 401


def test_requests_without_a_valid_token_do_not_use_up_a_keys_rate(start):
    client = start()
    headers = key_with(client, requests_per_minute=1)
    wrong = {"Authorization": headers["Authorization"][:-43] + "x" * 43}

    for _ in range(3):
        assert list_jobs(client, wrong).status_code == 401

    assert list_jobs(client, headers).status_code == 200


def test_api_replicas_share_a_keys_rate(start):
    one, other = start(), start()
    headers = key_with(one, requests_per_minute=2)

    codes = [list_jobs(replica, headers).status_code for replica in (one, other, one, other)]

    assert codes == [200, 200, 429, 429]


def test_a_clock_that_is_set_back_does_not_lock_a_key_out(start, request_clock):
    client = start()
    headers = key_with(client, requests_per_minute=60)
    assert [list_jobs(client, headers).status_code for _ in range(61)] == [200] * 60 + [429]

    request_clock.now -= 600

    assert list_jobs(client, headers).headers["retry-after"] == "1"
    request_clock.now += 1
    assert list_jobs(client, headers).status_code == 200


def test_the_limiter_uses_the_servers_clock_by_default(redis_client):
    limiter = RateLimiter(redis_client)
    limiter.check_key("key_1", 2)
    limiter.check_key("key_1", 2)

    with pytest.raises(RateLimitedError) as raised:
        limiter.check_key("key_1", 2)

    assert 0 < raised.value.retry_after <= 30


def test_requests_are_limited_again_once_redis_is_back(monkeypatch):
    server = fakeredis.FakeServer()
    limiter = RateLimiter(fakeredis.FakeRedis(server=server))
    now = 0.0
    monkeypatch.setattr("ocrd_v2.rate_limiter.monotonic", lambda: now)
    server.connected = False
    for _ in range(3):
        limiter.check_key("key_1", 1)

    server.connected = True
    limiter.check_key("key_1", 1)  # still in the pause, so not counted
    now = 10.0
    limiter.check_key("key_1", 1)
    with pytest.raises(RateLimitedError):
        limiter.check_key("key_1", 1)


def test_a_new_rate_applies_to_the_next_request(start, request_clock):
    client = start()
    created = create_key(client, "app", ["read"])
    headers = bearer(created["token"])
    override(client, created["key"], requests_per_minute=100)
    assert list_jobs(client, headers).status_code == 200

    override(client, created["key"], requests_per_minute=1)

    assert [list_jobs(client, headers).status_code for _ in range(2)] == [200, 429]


def test_requests_are_not_limited_while_redis_is_down(settings, caplog):
    """``settings`` points the API at a Redis server that does not exist."""
    with TestClient(create_app(settings)) as client:
        headers = key_with(client, requests_per_minute=1)

        assert [list_jobs(client, headers).status_code for _ in range(3)] == [200] * 3

    assert caplog.text.count("Request rates are not limited") == 1


# --- upload size and pages per document -----------------------------------------------


def declare(client, headers, size: int):
    """Create an upload session for a file of ``size`` bytes."""
    return client.post(
        "/v1/uploads", json={"size_bytes": size, "sha256": "0" * 64}, headers=headers
    )


def test_a_file_over_the_keys_upload_size_is_refused_before_it_is_sent(start):
    client = start()
    small = key_with(client, "small", upload_bytes=1000)

    assert declare(client, small, 1000).status_code == 201
    error = error_of(declare(client, small, 1001), 413)

    assert error["code"] == "file_too_large"
    assert "1000 bytes" in error["message"] and "upload_bytes" in error["message"]
    assert declare(client, key_with(client, "other"), 1001).status_code == 201


def pdf_of(pages: int) -> bytes:
    buffer = io.BytesIO()
    with pikepdf.new() as pdf:
        for _ in range(pages):
            pdf.add_blank_page()
        pdf.save(buffer)
    return buffer.getvalue()


def tiff_of(pages: int) -> bytes:
    return tiff(*[scan() for _ in range(pages)])


@pytest.mark.parametrize("document_of", [pdf_of, tiff_of])
def test_a_document_over_the_keys_page_limit_fails_its_job(start, new_worker, document_of):
    client = start()
    headers = key_with(client, pages_per_document=2)
    allowed = start_job(client, headers, document_of(2))
    refused = start_job(client, headers, document_of(3))
    other = key_with(client, "other")
    others_job = start_job(client, other, document_of(3))

    new_worker().run_pending()

    assert get_job(client, headers, allowed)["status"] == "completed"
    assert get_job(client, other, others_job)["status"] == "completed"
    job = get_job(client, headers, refused)
    assert (job["status"], job["stage"]) == ("failed", "ingest")
    assert job["error"]["code"] == "too_many_pages"
    assert "more than 2 pages" in job["error"]["message"]
    assert "pages_per_document" in job["error"]["message"]


def test_the_workers_own_page_limit_still_applies(start, new_worker):
    client = start()
    headers = key_with(client, pages_per_document=2)
    job_id = start_job(client, headers, tiff(scan(), scan()))

    new_worker(limits=IngestLimits(max_pages=1)).run_pending()

    error = get_job(client, headers, job_id)["error"]
    assert error["code"] == "too_many_pages"
    assert "OCRD_MAX_PAGES" in error["message"]


def test_a_job_from_before_key_limits_has_only_the_workers_page_limit(
    start, new_worker, database_url
):
    client = start()
    headers = key_with(client, pages_per_document=1)
    job_id = start_job(client, headers, tiff_of(2))
    database = connect(database_url)
    with database.begin() as conn:
        conn.execute(text("UPDATE jobs SET max_pages = NULL"))
    database.dispose()

    new_worker().run_pending()

    assert get_job(client, headers, job_id)["status"] == "completed"


# --- concurrent jobs and queue order ---------------------------------------------------


def test_a_key_at_its_job_limit_must_wait_for_a_job_to_finish(start, new_worker):
    client = start()
    headers = key_with(client, concurrent_jobs=2)
    source_id = upload_source(client, headers, png())
    first = submit(client, headers, source_id).json()["id"]
    assert submit(client, headers, source_id).status_code == 202

    error = error_of(submit(client, headers, source_id), 429)

    assert error["code"] == "too_many_concurrent_jobs"
    assert "2 unfinished jobs" in error["message"]
    assert len(list_jobs(client, headers).json()["jobs"]) == 2
    new_worker(CPU_STAGES).run_pending()
    assert get_job(client, headers, first)["status"] == "running"
    assert submit(client, headers, source_id).status_code == 429  # running jobs count too
    new_worker().run_pending()
    source_id = upload_source(client, headers, png(scan(ink="Another")))  # no result to reuse
    assert [submit(client, headers, source_id).status_code for _ in range(3)] == [202, 202, 429]


def test_a_failed_job_no_longer_counts(start, new_worker):
    client = start()
    headers = key_with(client, concurrent_jobs=1)
    job_id = start_job(client, headers, b"%PDF-1.7 truncated")

    new_worker().run_pending()

    assert get_job(client, headers, job_id)["status"] == "failed"
    start_job(client, headers)


def test_a_key_at_its_job_limit_does_not_hold_up_other_keys(start):
    client = start()
    busy = key_with(client, "busy", concurrent_jobs=1)
    start_job(client, busy)

    start_job(client, key_with(client, "other", concurrent_jobs=1))


def test_an_unknown_source_is_reported_even_at_the_job_limit(start):
    client = start()
    headers = key_with(client, concurrent_jobs=1)
    start_job(client, headers)

    assert error_of(submit(client, headers, "src_missing"), 404)["code"] == "source_not_found"


def test_simultaneous_submissions_cannot_pass_the_job_limit(start):
    client = start()
    headers = key_with(client, concurrent_jobs=3)
    source_id = upload_source(client, headers, png())

    with ThreadPoolExecutor(8) as pool:
        responses = list(pool.map(lambda _: submit(client, headers, source_id), range(8)))

    assert sorted(response.status_code for response in responses) == [202] * 3 + [429] * 5


def test_jobs_are_parsed_in_submission_order_whichever_key_sent_them(start, new_worker):
    """First in, first out: keys do not take turns."""
    client = start()
    first = key_with(client, "first", concurrent_jobs=3)
    second = key_with(client, "second", concurrent_jobs=3)
    submitted = [(first, 301), (first, 302), (second, 303), (first, 304), (second, 305)]
    for headers, width in submitted:  # the width tells the documents apart
        start_job(client, headers, png(scan((width, 400))))
    engine = WidthRecorder()

    new_worker(CPU_STAGES).run_pending()
    new_worker(GPU_STAGES, engine=engine).run_pending()

    assert engine.widths == [301, 302, 303, 304, 305]


# --- storage quota -----------------------------------------------------------------------


def artifact_bytes(client, headers, job_id: str) -> int:
    artifacts = client.get(f"/v1/jobs/{job_id}/artifacts", headers=headers).json()["artifacts"]
    assert artifacts
    return sum(artifact["size_bytes"] for artifact in artifacts)


def test_the_quota_counts_each_stored_file_once(start, new_worker):
    client = start()
    created = create_key(client, "app", ["parse", "read"])
    key, headers = created["key"], bearer(created["token"])
    content = png()
    source_id = upload_source(client, headers, content)
    upload_source(client, headers, content)  # never submitted, but still on the server
    jobs = [submit(client, headers, source_id, ["txt", "json"]).json()["id"] for _ in range(2)]
    new_worker().run_pending()
    used = 2 * len(content) + sum(artifact_bytes(client, headers, job_id) for job_id in jobs)
    override(client, key, storage_bytes=used + 100)

    error = error_of(declare(client, headers, 101), 409)
    assert error["code"] == "storage_quota_exceeded"
    assert "storage_bytes" in error["message"]
    assert submit(client, headers, source_id).status_code == 202
    assert declare(client, headers, 100).status_code == 201

    assert error_of(declare(client, headers, 1), 409)["code"] == "storage_quota_exceeded"
    # A full quota has no room for a job's results.
    assert error_of(submit(client, headers, source_id), 409)["code"] == "storage_quota_exceeded"


def age_uploads(database_url, **age) -> None:
    """Make every upload look as if it was declared ``age`` ago."""
    database = connect(database_url)
    with database.begin() as conn:
        conn.execute(uploads_table.update().values(created_at=datetime.now(UTC) - timedelta(**age)))
    database.dispose()


def stored_bytes(storage_dir) -> int:
    return sum(path.stat().st_size for path in storage_dir.rglob("*") if path.is_file())


def declare_and_send(client, headers, size: int) -> str:
    """Send the content of an upload without finalizing it, and return the upload's path."""
    path = f"/v1/uploads/{declare(client, headers, size).json()['id']}"
    assert client.put(f"{path}/content", content=b"x" * size, headers=headers).status_code == 204
    return path


NEARLY_A_DAY = {"hours": 23, "minutes": 59}
OVER_A_DAY = {"hours": 24, "minutes": 1}
LONG_EXPIRED = {"hours": 24, "minutes": 3}
"""Old enough that no presigned URL for the upload still works, so it can be deleted."""


def test_an_unfinished_upload_can_be_finished_for_a_day(start, database_url):
    client = start()
    headers = key_with(client)
    finished = upload_source(client, headers, png())
    path = declare_and_send(client, headers, 100)

    age_uploads(database_url, **NEARLY_A_DAY)
    sent = client.put(f"{path}/content", content=b"x" * 100, headers=headers)
    assert sent.status_code == 204

    age_uploads(database_url, **OVER_A_DAY)
    sent = client.put(f"{path}/content", content=b"x" * 100, headers=headers)
    for response in (sent, client.post(f"{path}/finalize", headers=headers)):
        error = error_of(response, 404)
        assert error["code"] == "upload_not_found"
        assert "24 hours" in error["message"]
    stranger = client.post(f"{path}/finalize", headers=key_with(client, "other"))
    assert "24 hours" not in error_of(stranger, 404)["message"]
    assert submit(client, headers, finished).status_code == 202


def test_an_unfinished_upload_counts_until_its_content_is_deleted(
    start, database_url, storage_dir
):
    client = start()
    headers = key_with(client, storage_bytes=100)
    declare_and_send(client, headers, 100)

    for age in (NEARLY_A_DAY, OVER_A_DAY):
        age_uploads(database_url, **age)
        error = error_of(declare(client, headers, 1), 409)
        assert error["code"] == "storage_quota_exceeded"
        assert "24 hours" in error["message"]
    assert stored_bytes(storage_dir) == 100

    age_uploads(database_url, **LONG_EXPIRED)
    assert declare(client, headers, 100).status_code == 201
    assert stored_bytes(storage_dir) == 0


def test_submitting_a_job_also_makes_room_by_deleting_expired_uploads(start, database_url):
    client = start()
    content = png()
    headers = key_with(client, storage_bytes=len(content) + 100)
    source_id = upload_source(client, headers, content)
    declare_and_send(client, headers, 100)
    assert submit(client, headers, source_id).status_code == 409

    age_uploads(database_url, **LONG_EXPIRED)

    assert submit(client, headers, source_id).status_code == 202


def test_only_the_keys_own_expired_uploads_are_deleted(start, database_url, storage_dir):
    client = start()
    declare_and_send(client, key_with(client, "other"), 100)
    age_uploads(database_url, **LONG_EXPIRED)

    assert declare(client, key_with(client), 1).status_code == 201

    assert stored_bytes(storage_dir) == 100


def test_an_expired_upload_that_cannot_be_deleted_still_counts(start, database_url, monkeypatch):
    client = start()
    headers = key_with(client, storage_bytes=100)
    declare_and_send(client, headers, 100)
    age_uploads(database_url, **LONG_EXPIRED)

    def fail(self, key) -> None:
        raise OSError("the disk is read-only")

    with monkeypatch.context() as broken:
        broken.setattr(LocalStorage, "delete", fail)
        assert error_of(declare(client, headers, 1), 409)["code"] == "storage_quota_exceeded"

    assert declare(client, headers, 100).status_code == 201


def test_an_upload_deleted_while_it_is_finalized_leaves_no_file(
    start, database_url, storage_dir, monkeypatch
):
    client = start()
    content = png()
    headers = key_with(client, storage_bytes=len(content))
    put = LocalStorage.put

    def expire_after_storing_the_source(self, key, stream) -> None:
        put(self, key, stream)
        if key.startswith("documents/source/"):
            age_uploads(database_url, **LONG_EXPIRED)
            assert declare(client, headers, len(content)).status_code == 201

    monkeypatch.setattr(LocalStorage, "put", expire_after_storing_the_source)
    declared = {"size_bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}
    upload = client.post("/v1/uploads", json=declared, headers=headers).json()["id"]
    client.put(f"/v1/uploads/{upload}/content", content=content, headers=headers)

    finalized = client.post(f"/v1/uploads/{upload}/finalize", headers=headers)

    assert error_of(finalized, 404)["code"] == "upload_not_found"
    assert stored_bytes(storage_dir) == 0


def test_content_of_an_upload_deleted_while_it_is_sent_is_not_kept(
    start, database_url, storage_dir, monkeypatch
):
    client = start()
    headers = key_with(client)
    path = f"/v1/uploads/{declare(client, headers, 100).json()['id']}"
    put = LocalStorage.put

    def expire_before_storing(self, key, stream) -> None:
        age_uploads(database_url, **LONG_EXPIRED)
        assert declare(client, headers, 1).status_code == 201
        put(self, key, stream)

    monkeypatch.setattr(LocalStorage, "put", expire_before_storing)

    sent = client.put(f"{path}/content", content=b"x" * 100, headers=headers)

    assert error_of(sent, 404)["code"] == "upload_not_found"
    assert stored_bytes(storage_dir) == 0


def test_a_source_counts_for_its_uploader_and_results_for_the_submitter(start, new_worker):
    client = start()
    content = png()
    headers = key_with(client, storage_bytes=len(content) + 1)
    source_id = upload_source(client, headers, content)

    assert submit(client, ADMIN, source_id).status_code == 202
    new_worker().run_pending()

    assert submit(client, headers, source_id).status_code == 202


def test_a_job_that_is_running_may_finish_over_the_quota(start, new_worker):
    """The size of its artifacts is not known when it is submitted."""
    client = start()
    content = png()
    headers = key_with(client, storage_bytes=len(content) + 1)
    job_id = start_job(client, headers, content)

    new_worker().run_pending()

    assert get_job(client, headers, job_id)["status"] == "completed"
    assert error_of(declare(client, headers, 1), 409)["code"] == "storage_quota_exceeded"


def test_simultaneous_uploads_cannot_pass_the_quota(start):
    client = start()
    headers = key_with(client, storage_bytes=300)

    with ThreadPoolExecutor(8) as pool:
        responses = list(pool.map(lambda _: declare(client, headers, 100), range(8)))

    assert sorted(response.status_code for response in responses) == [201] * 3 + [409] * 5


# --- documentation ---------------------------------------------------------------------------


def test_openapi_documents_the_limits(start):
    paths = start().get("/openapi.json").json()["paths"]
    for path, item in paths.items():
        if not path.startswith("/v1/"):  # health probes and scrapes have no limit
            continue
        for method, operation in item.items():
            documented = operation["responses"]["429"]["description"]
            assert "`rate_limited`" in documented, (method, path)
            assert "Retry-After" in documented
    submit_responses = paths["/v1/jobs"]["post"]["responses"]
    assert "`too_many_concurrent_jobs`" in submit_responses["429"]["description"]
    assert "`storage_quota_exceeded`" in submit_responses["409"]["description"]
    create_responses = paths["/v1/uploads"]["post"]["responses"]
    assert "`storage_quota_exceeded`" in create_responses["409"]["description"]
    for path, method in (("/v1/admin/keys", "post"), ("/v1/admin/keys/{key_id}", "patch")):
        described = paths[path][method]["responses"]["422"]["description"]
        assert "`limit_above_maximum`" in described
