"""HTTP contract tests for webhooks: submit a job, run the workers, receive the delivery."""

import base64
import contextlib
import hashlib
import hmac
import json
import queue
import signal
import socket
import socketserver
import ssl
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import trustme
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
    upload_source,
)
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from ocrd_v2.cli import main
from ocrd_v2.database import open_database
from ocrd_v2.job_records import jobs_table
from ocrd_v2.webhook_delivery import WebhookDeliverer, WebhookSender
from ocrd_v2.webhooks import WebhookOutbox

SECRET = "whsec_" + base64.b64encode(b"a webhook signing secret of 32 b").decode()
LOOPBACK = {"OCRD_WEBHOOK_ALLOWED_NETWORKS": "127.0.0.0/8"}


@dataclass
class Received:
    """A request that reached the receiver."""

    path: str
    headers: dict[str, str]
    body: bytes

    @property
    def event(self) -> dict:
        return json.loads(self.body)


class Receiver:
    """An application's webhook endpoint on localhost.

    It answers with ``statuses`` in turn, then with 204.
    """

    def __init__(self) -> None:
        self.received: list[Received] = []
        self.statuses: list[int] = []
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                headers = {name.lower(): value for name, value in self.headers.items()}
                receiver.received.append(Received(self.path, headers, body))
                self.send_response(receiver.statuses.pop(0) if receiver.statuses else 204)
                self.send_header("Location", "/elsewhere")
                self.end_headers()

            def log_message(self, *args) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/hooks/ocr?app=invoices"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def receiver():
    receiver = Receiver()
    yield receiver
    receiver.close()


@pytest.fixture
def new_deliverer(client, database_url, clock):
    """Start a deliverer the way a CPU worker does, on the API's database."""
    databases = []

    def new_deliverer(environ=LOOPBACK, **options) -> WebhookDeliverer:
        database = open_database(database_url)
        databases.append(database)
        sender = WebhookSender.from_env(environ, **options)
        return WebhookDeliverer(WebhookOutbox(database, clock=clock), sender)

    yield new_deliverer
    for database in databases:
        database.dispose()


def webhook(receiver: Receiver) -> dict[str, str]:
    return {"url": receiver.url, "secret": SECRET}


def signature(secret: str, message_id: str, timestamp: str, body: bytes) -> str:
    """What the Standard Webhooks specification says the signature is."""
    signed = f"{message_id}.{timestamp}.".encode() + body
    key = base64.b64decode(secret.removeprefix("whsec_"))
    return "v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()


def test_the_tests_verify_signatures_as_the_standard_does():
    """The example from the Standard Webhooks reference libraries."""
    assert (
        signature(
            "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw",
            "msg_p5jXN8AQM9LWM0D4loKWxJek",
            "1614265330",
            b'{"test": 2432232314}',
        )
        == "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="
    )


def test_a_finished_job_is_announced_with_a_signed_request(
    client, app_headers, new_worker, new_deliverer, receiver, clock
):
    job_id = start_job(client, app_headers, webhook=webhook(receiver))
    new_deliverer().run_pending()
    assert receiver.received == []  # nothing has happened yet

    new_worker().run_pending()
    new_deliverer().run_pending()

    (request,) = receiver.received
    assert request.path == "/hooks/ocr?app=invoices"
    assert request.headers["content-type"] == "application/json"
    message_id = request.headers["webhook-id"]
    timestamp = request.headers["webhook-timestamp"]
    assert request.headers["webhook-signature"] == signature(
        SECRET, message_id, timestamp, request.body
    )
    assert abs(int(timestamp) - clock().timestamp()) < 60
    job = get_job(client, app_headers, job_id)
    assert request.event == {
        "type": "job.completed",
        "timestamp": job["finished_at"],
        "data": {
            "job_id": job_id,
            "source_id": job["source_id"],
            "status": "completed",
            "error_code": None,
        },
    }


def deliveries(client, headers, **params) -> list[dict]:
    """The delivery log, as the API shows it to a key."""
    response = client.get("/v1/webhook-deliveries", params=params, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["deliveries"]


def finished_job(client, headers, new_worker, receiver, **options) -> str:
    """The ID of a job that has finished and whose webhook is waiting to be delivered."""
    job_id = start_job(client, headers, webhook=webhook(receiver), **options)
    new_worker().run_pending()
    return job_id


def test_a_delivery_is_logged_for_the_key_that_owns_the_job(
    client, app_headers, new_worker, new_deliverer, receiver
):
    assert deliveries(client, app_headers) == []
    job_id = finished_job(client, app_headers, new_worker, receiver)
    (pending,) = deliveries(client, app_headers)
    assert (pending["status"], pending["attempts"]) == ("pending", [])

    new_deliverer().run_pending()

    (delivery,) = deliveries(client, app_headers)
    (attempt,) = delivery["attempts"]
    job = get_job(client, app_headers, job_id)
    assert delivery == {
        "id": receiver.received[0].headers["webhook-id"],
        "job_id": job_id,
        "key_id": job["key_id"],
        "event": "job.completed",
        "url": receiver.url,
        "status": "delivered",
        "created_at": job["finished_at"],
        "next_attempt_at": None,
        "attempts": [attempt],
    }
    assert (attempt["response_status"], attempt["error"]) == (204, None)
    assert delivery["created_at"] <= attempt["started_at"] <= attempt["finished_at"]


def test_failed_attempts_are_repeated_after_growing_waits(
    client, app_headers, new_worker, new_deliverer, receiver, clock
):
    receiver.statuses = [500, 404, 302, 500, 500, 500, 500]
    finished_job(client, app_headers, new_worker, receiver)
    deliverer = new_deliverer()

    deliverer.run_pending()
    waits = [30, 120, 480, 1920, 7680, 30720, 122880]
    for made, wait in enumerate(waits, start=1):
        (delivery,) = deliveries(client, app_headers)
        assert (delivery["status"], len(delivery["attempts"])) == ("pending", made)
        clock.advance(seconds=wait - 5)
        deliverer.run_pending()
        assert len(receiver.received) == made
        clock.advance(seconds=6)
        deliverer.run_pending()
        assert len(receiver.received) == made + 1

    (delivery,) = deliveries(client, app_headers)
    assert delivery["status"] == "delivered"
    assert delivery["next_attempt_at"] is None
    outcomes = [(attempt["response_status"], attempt["error"]) for attempt in delivery["attempts"]]
    refused = "unsuccessful_response"
    failed = [(status, refused) for status in (500, 404, 302, 500, 500, 500, 500)]
    assert outcomes == [*failed, (204, None)]
    started = [attempt["started_at"] for attempt in delivery["attempts"]]
    assert started == sorted(set(started))


def test_every_attempt_sends_the_same_event_with_a_fresh_signature(
    client, app_headers, new_worker, new_deliverer, receiver, clock
):
    receiver.statuses = [503]
    finished_job(client, app_headers, new_worker, receiver)
    new_deliverer().run_pending()
    clock.advance(seconds=31)
    new_deliverer().run_pending()

    first, second = receiver.received
    assert first.body == second.body
    assert first.headers["webhook-id"] == second.headers["webhook-id"]
    waited = int(second.headers["webhook-timestamp"]) - int(first.headers["webhook-timestamp"])
    assert waited >= 30
    for request in receiver.received:
        assert request.headers["webhook-signature"] == signature(
            SECRET, request.headers["webhook-id"], request.headers["webhook-timestamp"], request.body
        )


def wait_for_retry(clock, attempt: int) -> None:
    """Move the clock past the wait after ``attempt``, counted from 0; the job must not expire."""
    clock.advance(seconds=31 * 4 ** min(attempt, 6))


def test_a_delivery_that_keeps_failing_is_given_up(
    client, app_headers, new_worker, new_deliverer, receiver, clock
):
    receiver.statuses = [500] * 99
    job_id = finished_job(client, app_headers, new_worker, receiver)

    for attempt in range(10):
        new_deliverer().run_pending()
        wait_for_retry(clock, attempt)

    assert len(receiver.received) == 8
    (delivery,) = deliveries(client, app_headers)
    assert (delivery["status"], delivery["next_attempt_at"]) == ("failed", None)
    assert [attempt["response_status"] for attempt in delivery["attempts"]] == [500] * 8
    assert get_job(client, app_headers, job_id)["status"] == "completed"


class Crash(BaseException):
    """Stands in for the worker process dying: nothing in the worker may catch it."""


def test_an_attempt_whose_worker_died_is_repeated_and_counted(
    client, app_headers, new_worker, new_deliverer, receiver, clock, monkeypatch
):
    finished_job(client, app_headers, new_worker, receiver)

    def crash(*args, **options):
        raise Crash

    with monkeypatch.context() as patched:
        patched.setattr("socket.socket.sendall", crash)
        with pytest.raises(Crash):
            new_deliverer().run_pending()
    new_deliverer().run_pending()
    assert receiver.received == []  # it could still be running

    clock.advance(seconds=121)
    new_deliverer().run_pending()

    assert len(receiver.received) == 1
    (delivery,) = deliveries(client, app_headers)
    assert delivery["status"] == "delivered"
    lost, made = delivery["attempts"]
    assert (lost["finished_at"], lost["response_status"], lost["error"]) == (None, None, None)
    assert made["response_status"] == 204


def test_a_delivery_that_keeps_killing_workers_is_given_up(
    client, app_headers, new_worker, new_deliverer, receiver, clock, monkeypatch
):
    finished_job(client, app_headers, new_worker, receiver)

    def crash(*args, **options):
        raise Crash

    with monkeypatch.context() as patched:
        patched.setattr("socket.socket.sendall", crash)
        for _ in range(8):
            with pytest.raises(Crash):
                new_deliverer().run_pending()
            clock.advance(seconds=121)
    new_deliverer().run_pending()

    (delivery,) = deliveries(client, app_headers)
    assert (delivery["status"], len(delivery["attempts"])) == ("failed", 8)
    assert receiver.received == []


def test_the_log_belongs_to_the_owner_of_the_job(
    client, app_headers, new_worker, new_deliverer, receiver
):
    other = bearer(create_key(client, "other-app", ["parse", "read"])["token"])
    writer = bearer(create_key(client, "writer", ["parse"])["token"])
    own = finished_job(client, app_headers, new_worker, receiver)
    others = finished_job(client, other, new_worker, receiver)
    new_deliverer().run_pending()

    def listed(headers, **params) -> list[str]:
        return [delivery["job_id"] for delivery in deliveries(client, headers, **params)]

    assert listed(app_headers) == [own]
    assert listed(other) == [others]
    assert listed(bearer(BOOTSTRAP)) == [others, own]
    # Naming another key's job reveals nothing, not even that the job exists.
    assert listed(app_headers, job_id=others) == []
    assert listed(bearer(BOOTSTRAP), job_id=own) == [own]
    for headers, status, code in [(writer, 403, "insufficient_scope"), ({}, 401, "invalid_api_key")]:
        response = client.get("/v1/webhook-deliveries", headers=headers)
        assert error_of(response, status)["code"] == code


def test_the_log_is_listed_in_pages_newest_first_and_by_status(
    client, app_headers, new_worker, new_deliverer, receiver
):
    receiver.statuses = [500, 204, 500, 204, 204]
    jobs = [start_job(client, app_headers, webhook=webhook(receiver)) for _ in range(5)]
    new_worker().run_pending()
    new_deliverer().run_pending()

    listed, params = [], {"limit": 2}
    for size in (2, 2, 1):
        page = client.get("/v1/webhook-deliveries", params=params, headers=app_headers).json()
        assert len(page["deliveries"]) == size
        listed += [delivery["job_id"] for delivery in page["deliveries"]]
        params["cursor"] = page["next_cursor"]

    assert listed == jobs[::-1]
    assert page["next_cursor"] is None
    pending = deliveries(client, app_headers, status="pending")
    assert [delivery["job_id"] for delivery in pending] == [jobs[2], jobs[0]]
    bad_queries = [{"cursor": "x"}, {"limit": 0}, {"limit": 101}, {"status": "x"}, {"job_id": "\0"}]
    for bad in bad_queries:
        response = client.get("/v1/webhook-deliveries", params=bad, headers=app_headers)
        assert error_of(response, 422)["code"] == "invalid_request"


@pytest.mark.parametrize(
    ("content", "outputs", "status", "error_code"),
    [
        (png()[:-60], ["txt"], "failed", "invalid_input"),
        # Too thin to be a PDF page, so only the text can be produced.
        (png(scan((300, 10))), ["txt", "pdf_searchable"], "partially_completed", None),
    ],
    ids=["failed", "partially-completed"],
)
def test_the_event_says_how_the_job_ended_without_quoting_the_document(
    client, app_headers, new_worker, new_deliverer, receiver, content, outputs, status, error_code
):
    job_id = finished_job(
        client, app_headers, new_worker, receiver, content=content, outputs=outputs
    )

    new_deliverer().run_pending()

    (request,) = receiver.received
    assert request.event["type"] == f"job.{status}"
    job = get_job(client, app_headers, job_id)
    assert request.event["data"] == {
        "job_id": job_id,
        "source_id": job["source_id"],
        "status": status,
        "error_code": error_code,
    }


def test_a_job_without_a_webhook_is_not_announced(client, app_headers, new_worker, new_deliverer):
    job_id = start_job(client, app_headers)
    new_worker().run_pending()

    new_deliverer().run_pending()

    assert get_job(client, app_headers, job_id)["webhook_url"] is None
    assert deliveries(client, app_headers) == []


HOOK = {"url": "https://app.example/hook", "secret": SECRET}


@pytest.mark.parametrize(
    "webhook",
    [
        "https://app.example/hook",
        {"url": HOOK["url"]},
        {"secret": SECRET},
        HOOK | {"url": "ftp://app.example/hook"},
        HOOK | {"url": "/hook"},
        HOOK | {"url": "https://user:hunter2@app.example/hook"},
        HOOK | {"url": "https://app.example/" + "x" * 2000},
        HOOK | {"secret": SECRET.removeprefix("whsec_")},
        HOOK | {"secret": "whsec_" + "not base64! " * 4},
        HOOK | {"secret": "whsec_" + base64.b64encode(b"x" * 23).decode()},
        HOOK | {"secret": "whsec_" + base64.b64encode(b"x" * 65).decode()},
    ],
    ids=[
        "no-object", "no-secret", "no-url", "scheme", "relative", "credentials", "long-url",
        "no-prefix", "not-base64", "short-secret", "long-secret",
    ],
)  # fmt: skip
def test_an_unusable_webhook_is_refused(client, app_headers, webhook):
    source_id = upload_source(client, app_headers, png())

    response = submit(client, app_headers, source_id, webhook=webhook)

    error = error_of(response, 422)
    assert error["code"] == "invalid_request"
    assert all(detail["loc"][:2] == ["body", "webhook"] for detail in error["details"])
    assert "hunter2" not in response.text and "not base64! " not in response.text
    assert client.get("/v1/jobs", headers=app_headers).json()["jobs"] == []


def test_the_signing_secret_is_never_shown_or_logged(
    client, app_headers, new_worker, new_deliverer, receiver, clock, caplog
):
    caplog.set_level("DEBUG")
    receiver.statuses = [500]
    source_id = upload_source(client, app_headers, png())
    submitted = submit(client, app_headers, source_id, webhook=webhook(receiver))
    new_worker().run_pending()
    new_deliverer().run_pending()
    clock.advance(seconds=31)
    new_deliverer().run_pending()

    job_id = submitted.json()["id"]
    assert submitted.json()["webhook_url"] == receiver.url
    shown = [
        submitted.text,
        client.get(f"/v1/jobs/{job_id}", headers=app_headers).text,
        client.get("/v1/jobs", headers=bearer(BOOTSTRAP)).text,
        client.get("/v1/webhook-deliveries", headers=bearer(BOOTSTRAP)).text,
    ]
    assert "delivered" in shown[-1] and job_id in caplog.text
    assert not [text for text in [*shown, caplog.text] if SECRET.removeprefix("whsec_") in text]
    assert "app=invoices" not in caplog.text  # applications put tokens in URLs


def test_a_database_error_does_not_reveal_the_signing_secret(client, app_headers, database_url):
    """Database errors are logged with their traceback, and by default quote the parameters."""
    source_id = upload_source(client, app_headers, png())
    database = open_database(database_url)
    with database.begin() as conn:
        conn.execute(text("ALTER TABLE jobs RENAME TO jobs_gone"))
    try:
        with pytest.raises(DBAPIError) as raised:
            submit(client, app_headers, source_id, webhook=HOOK)
    finally:
        with database.begin() as conn:
            conn.execute(text("ALTER TABLE jobs_gone RENAME TO jobs"))
        database.dispose()

    assert SECRET not in str(raised.value)


@pytest.mark.parametrize("statuses", [[204], [500] * 8], ids=["delivered", "failed"])
def test_the_signing_secret_is_forgotten_when_no_attempts_are_left(
    client, app_headers, new_worker, new_deliverer, receiver, clock, database_url, statuses
):
    """Read from the database, because no interface shows the secret."""
    receiver.statuses = list(statuses)
    job_id = finished_job(client, app_headers, new_worker, receiver)
    database = open_database(database_url)
    query = select(jobs_table.c.webhook_secret).where(jobs_table.c.id == job_id)

    kept = []
    for attempt in range(len(statuses)):
        with database.connect() as conn:
            kept.append(conn.scalar(query))
        new_deliverer().run_pending()
        wait_for_retry(clock, attempt)
    with database.connect() as conn:
        assert conn.scalar(query) is None
    database.dispose()
    assert kept == [SECRET] * len(statuses)


# --- receivers that cannot or must not be reached -------------------------------------


def attempt_to_reach(url: str, client, headers, new_worker, deliverer) -> dict:
    """Finish a job whose webhook is at ``url``, and return the first attempt to deliver it."""
    start_job(client, headers, webhook={"url": url, "secret": SECRET})
    new_worker().run_pending()
    deliverer.run_pending()
    (delivery,) = deliveries(client, headers)
    assert delivery["status"] == ("pending" if delivery["attempts"][0]["error"] else "delivered")
    (attempt,) = delivery["attempts"]
    assert attempt["finished_at"]
    return attempt


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "localhost",
        "2130706433",  # 127.0.0.1
        "0.0.0.0",
        "10.0.0.5",
        "192.168.1.5",
        "100.64.0.5",
        "169.254.169.254",  # where clouds serve credentials
        "224.0.0.1",
        "[::1]",
        "[fd00::5]",
        "[fe80::5]",
        "[::ffff:127.0.0.1]",
        "[64:ff9b::127.0.0.1]",
        "[2002:7f00:1::]",
        "[::127.0.0.1]",
        "[::ffff:0:10.0.0.5]",
        "[fec0::5]",
        "168.63.129.16",  # Azure's host services
    ],
)
def test_internal_addresses_are_not_contacted_unless_allowed(
    client, app_headers, new_worker, new_deliverer, receiver, monkeypatch, host
):
    def connect(*args):
        raise AssertionError("an internal address was contacted")

    monkeypatch.setattr("socket.socket.connect", connect)
    url = f"http://{host}:{receiver.server.server_port}/"

    attempt = attempt_to_reach(url, client, app_headers, new_worker, new_deliverer(environ={}))

    assert (attempt["response_status"], attempt["error"]) == (None, "address_not_allowed")


def test_allowing_one_network_does_not_allow_the_others(
    client, app_headers, new_worker, new_deliverer, receiver
):
    deliverer = new_deliverer({"OCRD_WEBHOOK_ALLOWED_NETWORKS": "10.1.0.0/16, fd00::/8"})

    attempt = attempt_to_reach(receiver.url, client, app_headers, new_worker, deliverer)

    assert attempt["error"] == "address_not_allowed"
    assert receiver.received == []


def test_only_the_address_that_was_checked_is_contacted(
    client, app_headers, new_worker, new_deliverer, monkeypatch
):
    """A host name could resolve to a public address when checked and an internal one after."""
    answers = [["10.0.0.5", "93.184.215.14"], ["127.0.0.1"], ["127.0.0.1"]]
    contacted = []
    really_resolve = socket.getaddrinfo

    def resolve(host, port, *args, **options):
        if host != "app.example":
            return really_resolve(host, port, *args, **options)
        stream = (socket.AF_INET, socket.SOCK_STREAM, 6, "")
        return [(*stream, (address, port)) for address in answers.pop(0)]

    def connect(sock, address):
        contacted.append(address)
        raise ConnectionRefusedError

    monkeypatch.setattr("socket.getaddrinfo", resolve)
    monkeypatch.setattr("socket.socket.connect", connect)
    url = "https://app.example/hook"

    attempt = attempt_to_reach(url, client, app_headers, new_worker, new_deliverer(environ={}))

    assert contacted == [("93.184.215.14", 443)]
    assert attempt["error"] == "connection_failed"


def test_an_unknown_host_is_reported(client, app_headers, new_worker, new_deliverer):
    url = "https://app.invalid/hook"

    attempt = attempt_to_reach(url, client, app_headers, new_worker, new_deliverer())

    assert attempt["error"] == "host_not_found"


def test_a_receiver_that_is_down_is_reported(client, app_headers, new_worker, new_deliverer):
    with socket.create_server(("127.0.0.1", 0)) as server:
        url = f"http://127.0.0.1:{server.getsockname()[1]}/"

    attempt = attempt_to_reach(url, client, app_headers, new_worker, new_deliverer())

    assert attempt["error"] == "connection_failed"


@pytest.fixture
def raw_receiver():
    """Start a server on localhost that runs ``answer(connection)`` for each request."""
    servers = []

    def raw_receiver(answer) -> str:
        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                self.request.recv(65536)
                with contextlib.suppress(OSError):  # the client may have given up
                    answer(self.request)

        server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        servers.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return f"127.0.0.1:{server.server_address[1]}"

    yield raw_receiver
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    ("answer", "status", "error"),
    [
        (b"SSH-2.0-OpenSSH_9.6\r\n", None, "invalid_response"),
        (b"HTTP/1.1 200 OK\r\nContent-", None, "invalid_response"),
        (b"", None, "invalid_response"),
        (b"HTTP/1.1 200 OK\r\nX-Filler: " + b"x" * 100_000, None, "invalid_response"),
        (b"HTTP/1.1 103 Early Hints\r\n\r\nHTTP/1.1 202 Accepted\r\n\r\n", 202, None),
        (b"HTTP/1.1 200 OK\r\nContent-Length: 1000000\r\n\r\n", 200, None),
    ],
    ids=["not-http", "cut-off", "no-answer", "endless-headers", "interim", "unread-body"],
)
def test_unusual_answers(
    client, app_headers, new_worker, new_deliverer, raw_receiver, answer, status, error
):
    url = f"http://{raw_receiver(lambda connection: connection.sendall(answer))}/"

    attempt = attempt_to_reach(url, client, app_headers, new_worker, new_deliverer())

    assert (attempt["response_status"], attempt["error"]) == (status, error)


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_a_slow_receiver_cannot_hold_an_attempt_open(
    client, app_headers, new_worker, new_deliverer, raw_receiver, scheme
):
    """It keeps sending a little for a minute, so no single read takes long."""
    ends = queue.Queue()

    def drip(connection) -> None:
        try:
            connection.sendall(b"HTTP/1.1 200 OK\r\nX-Slow: " if scheme == "http" else b"\x16")
            for _ in range(600):
                time.sleep(0.1)
                connection.sendall(b"\x03")
        except OSError:
            ends.put("the service hung up")
        else:
            ends.put("the receiver was done")

    url = f"{scheme}://{raw_receiver(drip)}/"

    attempt = attempt_to_reach(url, client, app_headers, new_worker, new_deliverer(timeout=1))

    # Not the time that the test took: on a busy machine, submitting the job can take longer.
    assert attempt["error"] == "timed_out"
    assert ends.get(timeout=30) == "the service hung up"


@pytest.mark.parametrize(
    ("certificate_for", "trusted", "error"),
    [
        ("127.0.0.1", True, None),
        ("127.0.0.1", False, "tls_failed"),
        ("other.example", True, "tls_failed"),
    ],
    ids=["valid", "untrusted", "wrong-host"],
)
def test_https_receivers_must_have_a_valid_certificate(
    client, app_headers, new_worker, new_deliverer, receiver, monkeypatch, tmp_path,
    certificate_for, trusted, error,
):  # fmt: skip
    authority = trustme.CA()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    authority.issue_cert(certificate_for).configure_cert(context)
    receiver.server.socket = context.wrap_socket(
        receiver.server.socket, server_side=True, do_handshake_on_connect=False
    )
    if trusted:
        authority.cert_pem.write_to_path(tmp_path / "ca.pem")
        monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "ca.pem"))
    url = receiver.url.replace("http:", "https:")

    attempt = attempt_to_reach(url, client, app_headers, new_worker, new_deliverer())

    assert attempt["error"] == error
    assert len(receiver.received) == (0 if error else 1)


def test_an_address_that_does_not_answer_leaves_time_for_the_others(
    client, app_headers, new_worker, new_deliverer, receiver, monkeypatch
):
    """For example IPv6 addresses, on a network where only IPv4 works."""
    really_connect = socket.create_connection
    addresses = [f"127.0.0.{number}" for number in (6, 5, 4, 3, 2, 1)]

    def resolve(host, port, *args, **options):
        stream = (socket.AF_INET, socket.SOCK_STREAM, 6, "")
        return [(*stream, (address, port)) for address in addresses]

    def connect(address, timeout):
        if address[0] != "127.0.0.1":
            time.sleep(timeout)
            raise TimeoutError
        monkeypatch.undo()
        return really_connect(address, timeout)

    start_job(client, app_headers, webhook=webhook(receiver))
    new_worker().run_pending()
    deliverer = new_deliverer(timeout=2)
    monkeypatch.setattr("socket.getaddrinfo", resolve)
    monkeypatch.setattr("socket.create_connection", connect)

    deliverer.run_pending()

    assert len(receiver.received) == 1


def test_a_receiver_that_hangs_does_not_hold_up_other_keys(
    client, app_headers, new_worker, new_deliverer, raw_receiver, receiver
):
    contacted = []

    def hang(connection) -> None:
        contacted.append(connection)
        time.sleep(3)

    slow = {"url": f"http://{raw_receiver(hang)}/", "secret": SECRET}
    source_id = upload_source(client, app_headers, png())
    for _ in range(16):
        assert submit(client, app_headers, source_id, webhook=slow).status_code == 202
    other = bearer(create_key(client, "other-app", ["parse", "read"])["token"])
    start_job(client, other, webhook=webhook(receiver))
    new_worker().run_pending()

    with new_deliverer(timeout=1).running():
        deadline = time.monotonic() + 20
        while not receiver.received and time.monotonic() < deadline:
            time.sleep(0.02)
        contacted_before = len(contacted)

    assert len(receiver.received) == 1
    assert contacted_before <= 8


def test_an_answer_that_comes_after_the_attempt_was_repeated_still_counts(
    client, app_headers, new_worker, new_deliverer, raw_receiver, clock
):
    """The first worker was slow, so another one made the second attempt, which failed."""
    requests = []

    def answer(connection) -> None:
        requests.append(connection)
        if len(requests) == 1:
            clock.advance(seconds=121)
            new_deliverer().run_pending()
            connection.sendall(b"HTTP/1.1 204 No Content\r\n\r\n")
        else:
            connection.sendall(b"HTTP/1.1 500 Internal Server Error\r\n\r\n")

    url = f"http://{raw_receiver(answer)}/"
    start_job(client, app_headers, webhook={"url": url, "secret": SECRET})
    new_worker().run_pending()

    new_deliverer().run_pending()
    clock.advance(days=3)
    new_deliverer().run_pending()

    (delivery,) = deliveries(client, app_headers)
    assert [attempt["response_status"] for attempt in delivery["attempts"]] == [204, 500]
    assert (delivery["status"], delivery["next_attempt_at"]) == ("delivered", None)


# --- operator interface and documentation ---------------------------------------------


@pytest.mark.parametrize("roles", [["cpu", "gpu"], ["gpu"]], ids=["cpu", "gpu-only"])
def test_cpu_workers_deliver_webhooks_until_they_are_interrupted(
    client, app_headers, new_worker, receiver, worker_environ, signal_handlers, monkeypatch, queue,
    roles,
):  # fmt: skip
    monkeypatch.setenv("OCRD_WEBHOOK_ALLOWED_NETWORKS", "127.0.0.0/8")
    monkeypatch.setattr("ocrd_v2.job_queue.RedisJobQueue.from_url", lambda url: queue)
    finished_job(client, app_headers, new_worker, receiver)
    delivers = "cpu" in roles

    def interrupt_when_delivered() -> None:
        deadline = time.monotonic() + (30 if delivers else 4)
        while not receiver.received and time.monotonic() < deadline:
            time.sleep(0.05)
        signal.raise_signal(signal.SIGINT)

    watcher = threading.Thread(target=interrupt_when_delivered)
    watcher.start()
    arguments = [argument for role in roles for argument in ("--role", role)]
    status = main(["worker", *arguments, "--engine", "fixture", "--http-port", "0"])
    watcher.join()

    assert status == 0
    (delivery,) = deliveries(client, app_headers)
    assert delivery["status"] == ("delivered" if delivers else "pending")
    assert len(receiver.received) == (1 if delivers else 0)


def test_simultaneous_deliverers_share_the_work(
    client, app_headers, new_worker, new_deliverer, receiver
):
    jobs = [start_job(client, app_headers, webhook=webhook(receiver)) for _ in range(12)]
    new_worker().run_pending()

    threads = [threading.Thread(target=new_deliverer().run_pending) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    announced = [request.event["data"]["job_id"] for request in receiver.received]
    assert sorted(announced) == sorted(jobs)


def test_openapi_documents_webhooks(client):
    openapi = client.get("/openapi.json").json()
    operation = openapi["paths"]["/v1/webhook-deliveries"]["get"]

    assert operation["security"] == [{"ApiKey": ["read"]}]
    assert "`read`" in operation["description"]
    assert {"401", "403", "422"} <= set(operation["responses"])
    schemas = openapi["components"]["schemas"]
    assert schemas["WebhookIn"]["properties"]["secret"]["writeOnly"] is True
    documented = schemas["AttemptOut"]["properties"]["error"]["description"]
    assert all(f"`{error}`" in documented for error in schemas["AttemptError"]["enum"])
