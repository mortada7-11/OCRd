"""The MCP server's telemetry: its log lines, metrics and spans, and the trace it shares with the API."""

import json
import os
import re

import anyio
import httpx2
import pytest
from api_helpers import BOOTSTRAP, bearer, png
from mcp_helpers import b64, finished, id_in, submitted
from opentelemetry.trace import SpanKind, StatusCode
from telemetry_helpers import Collector, Meter, entries, fetch, named, samples

from ocrd_v2.telemetry.names import Span

REQUESTS = "ocrd_v2.telemetry.request_telemetry"
TOOLS = "ocrd_v2.mcp_server.tool_telemetry"
CALLS = "ocrd_mcp_tool_call_duration_seconds_count"
NO_JOB = "job_" + "0" * 32
PRIVATE = "Monsieur Dupont"
"""By name, because the logs quote the lines of code that led to an error."""


# --- metrics --------------------------------------------------------------------------


def test_metrics_need_no_key(agent):
    response = agent.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/openmetrics-text")
    assert ("ocrd_jobs_submitted_total", frozenset()) in samples(response.text)


def test_requests_are_measured_by_route_not_by_path(agent):
    meter = Meter(agent)

    submitted(agent)
    agent.post(headers={})
    agent.request("GET", "/private")
    agent.request("BREW", "/mcp")
    agent.get("/healthz")

    assert meter("ocrd_http_requests_total", method="POST", route="/mcp", status="200") >= 1
    assert meter("ocrd_http_request_duration_seconds_count", method="POST", route="/mcp") >= 1
    assert meter("ocrd_http_requests_total", route="unmatched", status="401") == 1
    assert meter("ocrd_http_requests_total", route="unmatched", status="404") == 1
    assert meter("ocrd_http_requests_total", method="other") == 1
    for probe in ("/healthz", "/metrics"):
        assert meter("ocrd_http_requests_total", route=probe) == 0
    assert "/private" not in agent.get("/metrics").text


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_tool_calls_are_counted_and_timed_by_tool_and_outcome(new_agent, mode):
    agent = new_agent("parse", "read", mode=mode)
    meter = Meter(agent)

    submitted(agent)
    agent.refusal("get_job", job_id=NO_JOB)
    agent.refusal("delete_job", job_id=NO_JOB)  # this key may not delete
    agent.refusal("submit_document")
    agent.refusal("get_job", job_id=NO_JOB, artifact_offset=-1)

    assert meter(CALLS, tool="submit_document", outcome="ok") == 1
    assert meter(CALLS, tool="get_job", outcome="refused") == 1
    assert meter(CALLS, tool="delete_job", outcome="refused") == 1
    assert meter(CALLS, tool="submit_document", outcome="invalid_arguments") == 1
    assert meter(CALLS, tool="get_job", outcome="invalid_arguments") == 1
    assert meter(CALLS) == 5


def test_a_tool_that_does_not_exist_is_no_label_value(agent):
    meter = Meter(agent)

    agent.refusal("Monsieur_Dupont")

    assert meter(CALLS, tool="unknown", outcome="invalid_arguments") == 1
    assert meter(CALLS) == 1
    assert "Dupont" not in agent.get("/metrics").text


def refuse_connections(request):
    raise httpx2.ConnectError("refused by api.internal")


@pytest.mark.parametrize(
    "answer",
    [
        refuse_connections,
        lambda request: httpx2.Response(502, text="<html>"),
        lambda request: httpx2.Response(500, json={"error": {"code": "Dupont", "message": ""}}),
    ],
)
def test_a_failure_of_the_api_is_no_refusal(new_agent, new_mcp, answer):
    agent = new_agent(token=BOOTSTRAP, app=new_mcp(transport=httpx2.MockTransport(answer)))
    meter = Meter(agent)

    agent.refusal("get_job", job_id=NO_JOB)

    assert meter(CALLS, tool="get_job", outcome="api_failed") == 1
    assert "Dupont" not in agent.get("/metrics").text


@pytest.fixture
def crashing_agent(new_agent, new_mcp):
    """An agent whose tool calls crash: no client expects this error of a connection."""

    def fail(request):
        raise RuntimeError(PRIVATE)

    return new_agent(token=BOOTSTRAP, app=new_mcp(transport=httpx2.MockTransport(fail)))


def test_a_crash_of_a_tool_is_counted(crashing_agent):
    agent = crashing_agent
    meter = Meter(agent)

    assert "Dupont" not in agent.refusal("get_job", job_id=NO_JOB)

    assert meter(CALLS, tool="get_job", outcome="internal_error") == 1


def test_every_tool_is_shown_before_its_first_call(agent):
    tools = {tool.name for tool in agent.use(lambda client: client.list_tools()).tools}

    shown = {
        dict(labels)["tool"]
        for name, labels in samples(agent.get("/metrics").text)
        if name == CALLS and ("outcome", "ok") in labels
    }

    assert tools and tools <= shown


def test_a_call_that_the_client_gives_up_is_counted(new_agent, new_mcp, portal, spans, log_lines):
    asked = portal.call(anyio.Event)

    async def hang(request):
        asked.set()
        await anyio.sleep(30)

    agent = new_agent(token=BOOTSTRAP, app=new_mcp(transport=httpx2.MockTransport(hang)))
    meter = Meter(agent)

    async def give_up(client):
        async with anyio.create_task_group() as calls:
            calls.start_soon(client.call_tool, "get_job", {"job_id": NO_JOB})
            await asked.wait()
            calls.cancel_scope.cancel()

    agent.use(give_up)

    assert meter(CALLS, tool="get_job", outcome="cancelled") == 1
    (ended,) = entries(log_lines, logger=TOOLS)
    assert ended["outcome"] == "cancelled"
    (call,) = named(spans, Span.TOOL_CALL)
    assert call.attributes["ocrd.outcome"] == "cancelled"


# --- logs -----------------------------------------------------------------------------


def test_requests_and_tool_calls_are_logged_with_their_trace(agent, spans, log_lines):
    agent.refusal("get_job", job_id=NO_JOB)

    (call,) = entries(log_lines, logger=TOOLS)
    assert (call["tool"], call["outcome"]) == ("get_job", "refused")
    assert (call["error_code"], call["level"]) == ("job_not_found", "INFO")
    assert call["duration_ms"] > 0
    assert re.fullmatch(r"req_[0-9a-f]{32}", call["request_id"])
    (request,) = entries(log_lines, logger=REQUESTS, route="/mcp", request_id=call["request_id"])
    assert (request["method"], request["status"]) == ("POST", 200)
    (asked,) = entries(log_lines, logger=REQUESTS, route="/v1/jobs/{job_id}")
    assert call["trace_id"] == request["trace_id"] == asked["trace_id"]
    assert asked["request_id"] != call["request_id"]  # the API gives its own


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_nothing_private_is_logged_or_traced(
    new_agent, new_worker, crashing_agent, mode, spans, log_lines
):
    agent = new_agent("parse", "read", mode=mode)
    job_id = finished(agent, new_worker, filename="Dupont.png", outputs=["txt"])
    artifact_id = id_in(agent.call("get_job", job_id=job_id), "art")
    agent.call("read_artifact", job_id=job_id, artifact_id=artifact_id)
    agent.refusal("submit_document", content_base64=b64(b"Monsieur Dupont"), filename="Dupont.txt")
    agent.refusal("submit_document", content_base64="Dupont!")
    agent.refusal("get_job", job_id="Dupont/..")
    agent.refusal("get_job", job_id=["Dupont"])
    agent.refusal("Dupont", name="Dupont")
    agent.post(content=b'{"Dupont"')
    agent.post(headers=agent.headers | {"Origin": "https://dupont.example"})
    crashing_agent.refusal("get_job", job_id=job_id)

    assert entries(log_lines, logger=TOOLS, outcome="internal_error")
    ours = [
        span for span in spans.get_finished_spans()
        # The agent runs in this process too, with the client spans of the MCP SDK.
        if (span.instrumentation_scope.name, span.kind) != ("mcp-python-sdk", SpanKind.CLIENT)
    ]  # fmt: skip
    assert {span.instrumentation_scope.name for span in ours} == {"ocrd_v2"}
    text = "".join([*log_lines, *(span.to_json() for span in ours)])
    token = agent.headers["Authorization"][-43:]
    for private in ("dupont", token.lower(), b64(png())[:40].lower(), "document de test"):
        assert private not in text.lower(), private


@pytest.mark.parametrize(
    "code", ["Monsieur Dupont", "monsieur_dupont\n", "dupont" * 20, "", None, ["dupont"]]
)
def test_an_error_code_that_the_api_cannot_have_sent_is_not_repeated(
    new_agent, new_mcp, spans, log_lines, code
):
    def answer(request):
        return httpx2.Response(404, json={"error": {"code": code, "message": PRIVATE}})

    agent = new_agent(token=BOOTSTRAP, app=new_mcp(transport=httpx2.MockTransport(answer)))

    told = agent.refusal("get_job", job_id=NO_JOB)

    (call,) = entries(log_lines, logger=TOOLS)
    (traced,) = named(spans, Span.TOOL_CALL)
    assert call["error_code"] == traced.attributes["error.type"] == "api_failed"
    assert "dupont" not in "".join([told, *log_lines, traced.to_json()]).lower()


def test_a_crash_is_logged_with_its_place_in_the_code(crashing_agent, log_lines):
    crashing_agent.refusal("get_job", job_id=NO_JOB)

    (crash,) = entries(log_lines, level="ERROR")
    assert "RuntimeError" in crash["exception"] and "tools.py" in crash["exception"]
    (call,) = entries(log_lines, logger=TOOLS)
    assert crash["request_id"] == call["request_id"]


# --- traces ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_one_trace_leads_from_the_tool_call_to_the_finished_job(new_agent, new_worker, mode, spans):
    finished(new_agent("parse", mode=mode), new_worker)

    (call,) = named(spans, Span.TOOL_CALL)
    in_trace = {
        span.context.span_id: span
        for span in spans.get_finished_spans()
        if span.context.trace_id == call.context.trace_id
    }
    request = in_trace[call.parent.span_id]
    assert (request.name, request.kind, request.parent) == ("POST /mcp", SpanKind.SERVER, None)
    assert call.attributes["ocrd.tool"] == "submit_document"
    assert call.attributes["ocrd.outcome"] == "ok"
    assert call.status.status_code is not StatusCode.ERROR
    (submission,) = named(spans, "POST /v1/jobs")
    asked = in_trace[submission.parent.span_id]
    assert (asked.name, asked.kind) == (Span.API_REQUEST, SpanKind.CLIENT)
    assert asked.parent.span_id == call.context.span_id
    assert asked.attributes["http.request.method"] == "POST"
    assert asked.attributes["http.response.status_code"] == 202
    names = {span.name for span in in_trace.values()}
    assert {"POST /v1/uploads", "PUT /v1/uploads/{upload_id}/content", Span.JOB_EXPORT} <= names


def test_an_agents_own_trace_is_continued(agent, spans):
    trace_id = "0af7651916cd43dd8448eb211c80319c"
    headers = agent.headers | {"traceparent": f"00-{trace_id}-b7ad6b7169203331-01"}

    agent.request("GET", "/mcp", headers=headers)

    (request,) = named(spans, "GET /mcp")
    assert f"{request.context.trace_id:032x}" == trace_id


def test_a_failed_call_says_why_on_its_span(new_agent, new_mcp, spans):
    app = new_mcp(transport=httpx2.MockTransport(refuse_connections))
    agent = new_agent(token=BOOTSTRAP, app=app)

    agent.refusal("get_job", job_id=NO_JOB)

    (call,), (asked,) = named(spans, Span.TOOL_CALL), named(spans, Span.API_REQUEST)
    assert call.attributes["error.type"] == "api_unreachable"
    assert call.attributes["ocrd.outcome"] == "api_failed"
    assert asked.attributes["error.type"] == "ConnectError"
    assert {call.status.status_code, asked.status.status_code} == {StatusCode.ERROR}
    assert "api.internal" not in call.to_json() + asked.to_json()


def test_readiness_probes_make_no_traces(new_agent, new_mcp, spans):
    """Orchestrators send them all the time, here and, through this server, at the API."""
    asked = []

    def ready(request):
        asked.append(request)
        return httpx2.Response(200)

    agent = new_agent(token=BOOTSTRAP, app=new_mcp(transport=httpx2.MockTransport(ready)))
    assert agent.get("/readyz").status_code == 200

    (request,) = asked
    assert "traceparent" not in request.headers
    assert spans.get_finished_spans() == ()


# --- the process ----------------------------------------------------------------------


def test_an_unexpected_error_of_the_server_names_its_request(new_mcp, portal, log_lines):
    async def body():
        yield b"{"
        raise RuntimeError(PRIVATE)

    transport = httpx2.ASGITransport(app=new_mcp(), raise_app_exceptions=False)

    async def ask():
        async with httpx2.AsyncClient(transport=transport, base_url="http://mcp.test") as http:
            return await http.post("/mcp", content=body(), headers=bearer(BOOTSTRAP))

    failed = portal.call(ask)

    assert failed.status_code == 500
    error = failed.json()["error"]  # as JSON-RPC, or clients would not show the message
    assert error["code"] == -32603
    assert failed.headers["x-request-id"] in error["message"]
    assert "Dupont" not in failed.text
    assert entries(log_lines, request_id=failed.headers["x-request-id"], status=500)


def test_the_mcp_command_logs_only_json_under_its_own_name(service_process):
    url, process, log = service_process("mcp", OCRD_MCP_API_URL="http://127.0.0.1:1")

    assert fetch(f"{url}/mcp?private")[0] == 401
    assert fetch(f"{url}/readyz")[0] == 503
    assert "ocrd_mcp_tool_call_duration_seconds" in fetch(f"{url}/metrics")[2]
    process.terminate()
    stdout, _ = process.communicate(timeout=30)

    assert stdout == ""
    text = log.read_text(encoding="utf-8")
    logged = [json.loads(line) for line in text.splitlines()]
    assert {entry["service"] for entry in logged} == {"ocrd-mcp"}
    assert any(entry["logger"].startswith("uvicorn") for entry in logged)
    (request,) = [entry for entry in logged if entry.get("route")]
    assert request["status"] == 401
    assert "private" not in text


@pytest.mark.skipif(os.name != "posix", reason="Windows cannot send SIGTERM")
def test_the_mcp_command_exports_its_last_spans_before_sigterm_ends_it(service_process):
    collector = Collector()
    try:
        url, process, _ = service_process(
            "mcp",
            OCRD_MCP_API_URL="http://127.0.0.1:1",
            OTEL_EXPORTER_OTLP_ENDPOINT=collector.endpoint,
            OTEL_BSP_SCHEDULE_DELAY="600000",  # nothing is sent before the shutdown
        )
        assert fetch(f"{url}/mcp")[0] == 401
        process.terminate()
        status = process.wait(30)
    finally:
        collector.close()

    assert status == 0
    traces = b"".join(collector.received["/v1/traces"])
    assert b"ocrd.request_id" in traces and b"ocrd-mcp" in traces
    assert b"answered with 401" in b"".join(collector.received["/v1/logs"])
