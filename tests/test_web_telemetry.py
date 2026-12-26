"""The web UI's telemetry: its log lines, metrics and spans, and the trace it shares with the API."""

import json
import os
import re
import sys
from pathlib import Path

import httpx2
import pytest
from api_helpers import png
from opentelemetry.trace import SpanKind, StatusCode
from telemetry_helpers import (
    Collector,
    Meter,
    entries,
    fetch,
    named,
    samples,
    scrape,
)
from web_helpers import PASSWORD, alert, page, sign_in

from ocrd_v2.telemetry.names import Span

UI_LOGGER = "ocrd_v2.telemetry.request_telemetry"
REQUEST_ID = r"req_[0-9a-f]{32}"


def upload(web, filename: str = "scan.png"):
    return web.post("/upload", data={"outputs": "txt"}, files={"file": (filename, png())})


def trace_id(span) -> str:
    return f"{span.context.trace_id:032x}"


# --- metrics --------------------------------------------------------------------------


def test_metrics_need_no_login(web):
    response = web.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/openmetrics-text")
    assert ("ocrd_jobs_submitted_total", frozenset()) in samples(response.text)


def test_requests_are_measured_by_route_not_by_path(admin):
    meter = Meter(admin)
    job = upload(admin).headers["location"]
    admin.get(job)
    admin.get("/jobs/job_unknown")
    admin.get("/static/app.js")
    admin.get("/static/nothing-here.js")
    admin.get(f"/private{job}")
    admin.request("BREW", "/jobs")
    admin.get("/healthz")

    shown = {"method": "GET", "route": "/jobs/{job_id}"}
    assert meter("ocrd_http_requests_total", method="POST", route="/upload", status="303") == 1
    assert meter("ocrd_http_requests_total", **shown, status="200") == 1
    assert meter("ocrd_http_requests_total", **shown, status="404") == 1
    assert meter("ocrd_http_request_duration_seconds_count", **shown) == 2
    assert meter("ocrd_http_requests_total", route="/static") == 2
    assert meter("ocrd_http_requests_total", route="unmatched", status="404") == 1
    assert meter("ocrd_http_requests_total", method="other") == 1
    exposed = scrape(admin)
    assert meter("ocrd_http_requests_total", route="/metrics") == 0
    assert meter("ocrd_http_requests_total", route="/healthz") == 0
    assert job.removeprefix("/jobs/") not in exposed and "nothing-here" not in exposed


def test_a_wrong_method_on_a_probe_is_refused(web):
    """These routes have no request ID, which error pages otherwise show."""
    for path in ("/healthz", "/readyz", "/metrics"):
        assert web.post(path).status_code == 405


# --- logs -----------------------------------------------------------------------------


def test_requests_are_logged_without_private_data(new_web, web_key, log_lines, spans):
    web = new_web(client=("203.0.113.5", 1))
    sign_in(web, username="Monsieur Dupont", password="hunter2hunter2")
    session = sign_in(web).cookies[web.app.state.login.cookie_name]
    job = upload(web, "Dupont.png").headers["location"]
    web.get(f"{job}?cursor=private")
    web.get("/private")

    (shown,) = entries(log_lines, logger=UI_LOGGER, route="/jobs/{job_id}")
    assert (shown["method"], shown["status"], shown["level"]) == ("GET", 200, "INFO")
    assert re.fullmatch(REQUEST_ID, shown["request_id"])
    assert shown["duration_ms"] > 0
    assert {"trace_id", "span_id", "service", "version", "env", "timestamp"} <= set(shown)
    text = "".join(log_lines)
    for private in (
        "Dupont", "hunter2", PASSWORD, session, web_key["token"][-43:], "203.0.113.5", "private",
    ):  # fmt: skip
        assert private not in text, private


def test_sign_ins_are_logged_with_their_request(web, log_lines):
    sign_in(web, password="wrong")
    sign_in(web)

    (failed,) = entries(log_lines, logger="ocrd_v2.web.access", level="WARNING")
    (signed_in,) = entries(log_lines, logger="ocrd_v2.web.access", level="INFO")
    answers = entries(log_lines, logger=UI_LOGGER, route="/login")
    assert [answer["status"] for answer in answers] == [401, 303]
    assert [failed["request_id"], signed_in["request_id"]] == [
        answer["request_id"] for answer in answers
    ]


# --- traces ---------------------------------------------------------------------------


def test_one_trace_leads_from_the_browsers_click_to_the_finished_job(
    admin, new_worker, spans, log_lines
):
    upload(admin)
    new_worker().run_pending()

    (click,) = named(spans, "POST /upload")
    assert click.kind is SpanKind.SERVER
    in_trace = {
        span.context.span_id: span
        for span in spans.get_finished_spans()
        if span.context.trace_id == click.context.trace_id
    }
    (submission,) = named(spans, "POST /v1/jobs")
    call = in_trace[submission.parent.span_id]
    assert (call.name, call.kind) == (Span.API_REQUEST, SpanKind.CLIENT)
    assert call.parent.span_id == click.context.span_id
    assert (call.attributes["http.request.method"], call.attributes["http.response.status_code"]) == (
        "POST",
        202,
    )
    names = {span.name for span in in_trace.values()}
    assert {"POST /v1/uploads", "PUT /v1/uploads/{upload_id}/content", Span.JOB_EXPORT} <= names
    # The log lines of both services lead to it.
    routes = {line.get("route") for line in entries(log_lines, trace_id=trace_id(click))}
    assert {"/upload", "/v1/jobs"} <= routes


def test_spans_hold_no_private_data(admin, web_key, spans):
    job = upload(admin, "Dupont.png").headers["location"]
    admin.get(f"{job}?cursor=private")

    recorded = "".join(span.to_json() for span in spans.get_finished_spans())

    assert "GET /jobs/{job_id}" in recorded
    for private in ("Dupont", "private", web_key["token"][-43:], PASSWORD):
        assert private not in recorded, private


def test_an_api_that_does_not_answer_is_marked_on_the_spans(new_web, spans):
    def refuse(request):
        raise httpx2.ConnectError("refused by api.internal")

    web = new_web(transport=httpx2.MockTransport(refuse))
    sign_in(web)
    spans.clear()

    assert web.get("/jobs").status_code == 503

    (call,), (request,) = named(spans, Span.API_REQUEST), named(spans, "GET /jobs")
    assert call.attributes["error.type"] == "ConnectError"
    assert request.attributes["error.type"] == "503"
    assert {call.status.status_code, request.status.status_code} == {StatusCode.ERROR}
    assert "api.internal" not in call.to_json()


def test_readiness_probes_make_no_traces(web, spans, log_lines):
    """Orchestrators send them all the time, here and, through the UI's own request, at the API."""
    assert web.get("/readyz").status_code == 200

    assert entries(log_lines, route="/v1/admin/keys")  # the API was asked
    assert spans.get_finished_spans() == ()


# --- clients that go away -------------------------------------------------------------


def break_off(web, path: str, content_type: str) -> list[dict]:
    """What the UI answers a browser that goes away while it sends a form to ``path``."""
    cookies = "; ".join(f"{name}={value}" for name, value in web.cookies.items())
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
        "scheme": "https", "path": path, "raw_path": path.encode(), "query_string": b"",
        "client": ("203.0.113.5", 1), "server": ("ui.test", 443),
        "headers": [
            (b"host", b"ui.test"), (b"origin", b"https://ui.test"),
            (b"content-type", content_type.encode()), (b"cookie", cookies.encode()),
        ],
    }  # fmt: skip
    incoming = iter(
        [
            {"type": "http.request", "body": b"username=adm", "more_body": True},
            {"type": "http.disconnect"},
        ]
    )
    sent = []

    async def receive():
        return next(incoming)

    async def send(message):
        sent.append(message)

    web.portal.call(web.app, scope, receive, send)
    return sent


@pytest.mark.parametrize(
    ("path", "content_type"),
    [
        ("/login", "application/x-www-form-urlencoded"),
        ("/keys", "application/x-www-form-urlencoded"),
        ("/upload", "multipart/form-data; boundary=x"),
    ],
)
def test_a_form_that_breaks_off_is_no_error_of_the_service(
    admin, log_lines, spans, path, content_type
):
    """Anyone can cause it at the login, so it must not raise the alert on failed requests."""
    meter = Meter(admin)
    spans.clear()

    sent = break_off(admin, path, content_type)

    assert sent[0]["status"] == 400
    assert meter("ocrd_http_requests_total", route=path, status="400") == 1
    assert meter("ocrd_http_requests_total", status="500") == 0
    (answered,) = entries(log_lines, logger=UI_LOGGER, route=path, status=400)
    assert not [line for line in entries(log_lines) if "exception" in line]
    (request,) = named(spans, f"POST {path}")
    assert request.status.status_code is not StatusCode.ERROR
    assert answered["level"] == "INFO"


# --- request IDs ----------------------------------------------------------------------


def request_id_on(response) -> str:
    """The request ID that the page's problem names for the operator."""
    (found,) = re.findall(REQUEST_ID, alert(response))
    return found


def test_an_error_page_shows_the_apis_request_id(admin, log_lines):
    missing = admin.get("/jobs/job_" + "0" * 32)

    assert missing.status_code == 404
    (refusal,) = entries(log_lines, request_id=request_id_on(missing), status=404)
    assert refusal["route"] == "/v1/jobs/{job_id}"
    assert refusal["error_code"] == "job_not_found"


def test_a_failure_of_the_api_can_be_found_by_the_id_on_the_page(admin, log_lines, monkeypatch):
    def fail(self, *args, **options):
        raise RuntimeError("Monsieur Dupont")

    monkeypatch.setattr("ocrd_v2.jobs.JobService.list", fail)

    failed = admin.get("/jobs")

    assert failed.status_code == 502
    (failure,) = entries(log_lines, request_id=request_id_on(failed), status=500)
    assert failure["route"] == "/v1/jobs"
    assert "Dupont" not in failed.text


def test_a_problem_on_a_form_shows_the_apis_request_id(admin, log_lines):
    refused = admin.post("/upload", data={"outputs": "txt"}, files={"file": ("a.txt", b"text")})

    assert refused.status_code == 422
    (refusal,) = entries(log_lines, request_id=request_id_on(refused), status=422)
    assert refusal["route"] == "/v1/uploads/{upload_id}/finalize"


def test_an_error_page_of_the_ui_itself_shows_its_own_request_id(admin, log_lines):
    missing = admin.get("/nowhere")

    assert request_id_on(missing) == missing.headers["x-request-id"]
    assert entries(log_lines, request_id=request_id_on(missing), logger=UI_LOGGER, status=404)


def test_an_unexpected_error_of_the_ui_gets_an_error_page(new_web, log_lines, spans, monkeypatch):
    def fail(*args, **options):
        raise RuntimeError("Monsieur Dupont")

    web = new_web(raise_server_exceptions=False)
    sign_in(web)
    monkeypatch.setattr("ocrd_v2.web.api_client.ApiClient.keys", fail)

    failed = web.get("/keys")

    assert failed.status_code == 500
    assert request_id_on(failed) == failed.headers["x-request-id"]
    assert "Dupont" not in failed.text
    assert page(failed).find(".//header") is not None  # still signed in
    assert "default-src 'none'" in failed.headers["content-security-policy"]
    assert failed.headers["cache-control"] == "no-store"
    assert entries(log_lines, request_id=request_id_on(failed), logger=UI_LOGGER, status=500)
    (request,) = named(spans, "GET /keys")
    assert request.attributes["error.type"] == "RuntimeError"
    assert "Dupont" not in "".join(log_lines) + request.to_json()


# --- the process ----------------------------------------------------------------------


@pytest.fixture
def web_process(service_process):
    """Start ``ocrd-v2 web`` in front of an API that is down: its URL, process and log file."""

    def web_process(**environ: str):
        settings = {
            "OCRD_WEB_API_URL": "http://127.0.0.1:1",
            "OCRD_WEB_API_KEY": "ocrd_0123456789ab_" + "B" * 43,
            "OCRD_WEB_ADMIN_PASSWORD": PASSWORD,
        }
        return service_process("web", **settings | environ)

    return web_process


def test_the_web_command_logs_only_json_under_its_own_name(web_process):
    url, process, log = web_process()

    assert fetch(f"{url}/login?next=private")[0] == 200
    assert fetch(f"{url}/readyz")[0] == 503
    process.terminate()
    stdout, _ = process.communicate(timeout=30)

    assert stdout == ""
    text = log.read_text(encoding="utf-8")
    logged = [json.loads(line) for line in text.splitlines()]
    assert {entry["service"] for entry in logged} == {"ocrd-web"}
    assert any(entry["logger"].startswith("uvicorn") for entry in logged)
    (request,) = [entry for entry in logged if entry.get("route") == "/login"]
    assert request["status"] == 200
    assert "private" not in text and "B" * 43 not in text


@pytest.mark.skipif(
    sys.platform != "linux" or os.geteuid() == 0, reason="Linux only, and root can read anything"
)
def test_other_processes_of_the_same_user_cannot_read_the_web_commands_environment(web_process):
    """It holds the API key, and a preview is rendered by such a process."""
    url, process, _ = web_process()

    with pytest.raises(PermissionError):
        Path(f"/proc/{process.pid}/environ").read_bytes()
    assert "process_resident_memory_bytes" in fetch(f"{url}/metrics")[2]  # it can still read about itself


@pytest.mark.skipif(os.name != "posix", reason="Windows cannot send SIGTERM")
def test_the_web_command_exports_its_last_spans_before_sigterm_ends_it(web_process):
    collector = Collector()
    try:
        url, process, _ = web_process(
            OTEL_EXPORTER_OTLP_ENDPOINT=collector.endpoint,
            OTEL_BSP_SCHEDULE_DELAY="600000",  # nothing is sent before the shutdown
        )
        assert fetch(f"{url}/login")[0] == 200
        process.terminate()
        status = process.wait(30)
    finally:
        collector.close()

    assert status == 0
    traces = b"".join(collector.received["/v1/traces"])
    assert b"GET /login" in traces and b"ocrd-web" in traces
    assert b"answered with 200" in b"".join(collector.received["/v1/logs"])
