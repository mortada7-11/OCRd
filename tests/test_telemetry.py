"""Telemetry contract tests: spans, structured logs, metrics, health and readiness.

They drive the API and the workers as the other contract tests do, and look at what an operator
would see: ``/metrics``, the log lines, the exported spans and the health routes.
"""

import base64
import contextlib
import ctypes
import http.client
import io
import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import types
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import fakeredis
import pytest
import redis
import uvicorn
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
from engine_spies import GoesDown, stays_down
from fastapi.testclient import TestClient
from opentelemetry.trace import StatusCode
from PIL import Image
from prometheus_client.openmetrics.parser import text_string_to_metric_families
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError, OperationalError
from telemetry_helpers import (
    Collector,
    Meter,
    entries,
    fetch,
    free_port,
    named,
    samples,
    scrape,
)

from ocrd_v2 import (
    EngineContractError,
    EngineRequest,
    EngineUnavailableError,
    FixtureEngine,
    OfficeConversionError,
    OfficeConversionTimeoutError,
    OfficeConverter,
    OfficeConverterUnavailableError,
)
from ocrd_v2.api import create_app
from ocrd_v2.artifacts import ArtifactKind
from ocrd_v2.cli import main, needs_office
from ocrd_v2.database import connect, open_database
from ocrd_v2.job_claims import JobClaims
from ocrd_v2.job_queue import RedisJobQueue, Stage
from ocrd_v2.job_records import jobs_table
from ocrd_v2.key_limits import AnonymousLimits
from ocrd_v2.paddle_engine import PaddleOCREngine
from ocrd_v2.rate_limiter import RateLimiter
from ocrd_v2.retention import Retention
from ocrd_v2.storage import STORED_PREFIXES, LocalStorage, page_bundle_key
from ocrd_v2.telemetry import metrics
from ocrd_v2.telemetry.health import Dependency, Readiness
from ocrd_v2.telemetry.instrumented import InstrumentedStorage
from ocrd_v2.telemetry.logs import JsonFormatter, bound
from ocrd_v2.telemetry.names import LogField, Span
from ocrd_v2.telemetry.setup import telemetry
from ocrd_v2.telemetry.worker_http import serving_health
from ocrd_v2.uploads import delete_expired_uploads
from ocrd_v2.webhook_delivery import WebhookDeliverer, WebhookSender
from ocrd_v2.webhooks import WebhookOutbox
from ocrd_v2.worker import CPU_STAGES, GPU_STAGES

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "ingestion"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
WEBHOOK_SECRET = "whsec_" + base64.b64encode(b"a webhook signing secret of 32 b").decode()


@pytest.fixture
def meter(client):
    return Meter(client)


# --- metrics --------------------------------------------------------------------------


def test_metrics_are_openmetrics_with_trace_exemplars(client, app_headers, new_worker, spans):
    start_job(client, app_headers)
    new_worker().run_pending()

    response = client.get("/metrics")

    assert response.headers["content-type"].startswith("application/openmetrics-text")
    assert response.text.endswith("# EOF\n")
    traces = {f"{span.context.trace_id:032x}" for span in spans.get_finished_spans()}
    exemplars = {
        family.name: sample.exemplar.labels
        for family in text_string_to_metric_families(response.text)
        for sample in family.samples
        if sample.exemplar is not None and sample.exemplar.labels["trace_id"] in traces
    }
    assert {
        "ocrd_http_request_duration_seconds",
        "ocrd_stage_duration_seconds",
        "ocrd_job_duration_seconds",
        "ocrd_page_ocr_duration_seconds",
        "ocrd_storage_operation_duration_seconds",
    } <= set(exemplars)
    assert all(re.fullmatch("[0-9a-f]{16}", labels["span_id"]) for labels in exemplars.values())


def test_a_trace_that_is_not_sampled_is_no_exemplar(client, app_headers, spans):
    """It was not exported, so the link would lead nowhere."""
    trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    unsampled = {"traceparent": f"00-{trace_id}-00f067aa0ba902b7-00"}
    assert client.get("/v1/jobs", headers=app_headers | unsampled).status_code == 200

    assert trace_id not in scrape(client)


def test_requests_are_measured_by_route_not_by_path(client, app_headers, meter):
    job_id = start_job(client, app_headers)
    get_job(client, app_headers, job_id)
    client.get("/v1/jobs/job_unknown", headers=app_headers)
    client.get(f"/{job_id}")
    client.request("BREW", "/v1/jobs", headers=app_headers)

    job = {"method": "GET", "route": "/v1/jobs/{job_id}"}
    assert meter("ocrd_http_requests_total", **job, status="200") == 1
    assert meter("ocrd_http_requests_total", **job, status="404") == 1
    assert meter("ocrd_http_request_duration_seconds_count", **job) == 2
    assert meter("ocrd_http_requests_total", route="unmatched", status="404") == 1
    assert meter("ocrd_http_requests_total", method="other") == 1
    assert job_id not in scrape(client)


def test_a_job_is_measured_from_submission_to_the_end(client, app_headers, new_worker, meter):
    start_job(client, app_headers, tiff(scan(), scan()), ["txt", "pdf_searchable"])
    assert meter("ocrd_jobs_submitted_total") == 1
    assert meter("ocrd_queue_depth", stage="ingest") == 1

    new_worker().run_pending()

    assert meter("ocrd_queue_depth", stage="ingest") == 0
    assert meter("ocrd_jobs_finished_total", status="completed") == 1
    assert meter("ocrd_jobs_finished_total") == 1
    assert meter("ocrd_job_duration_seconds_count", status="completed") == 1
    for stage in ("ingest", "parse", "export"):
        assert meter("ocrd_queue_wait_seconds_count", stage=stage) == 1
        assert meter("ocrd_stage_duration_seconds_count", stage=stage, outcome="completed") == 1
    assert meter("ocrd_page_ocr_duration_seconds_count", engine="fixture", outcome="ok") == 2
    for output in ("txt", "pdf_searchable"):
        assert meter("ocrd_export_duration_seconds_count", output=output, outcome="ok") == 1
    written = meter("ocrd_storage_operation_duration_seconds_count", operation="put")
    assert written >= 5  # the upload, the source, the two work objects and the artifacts


class PageLanguages:
    """The fixture engine, reporting other languages for each page."""

    name = "fixture"

    def __init__(self, *languages: list[str]) -> None:
        self.languages = languages

    def parse(self, request):
        result = FixtureEngine().parse(request)
        for page in result.pages:
            page.languages = self.languages[page.index]
        return result


def test_pages_are_counted_by_type_language_and_outcome(client, app_headers, new_worker, meter):
    blank = Image.new("RGB", (300, 400), "white")
    start_job(client, app_headers, tiff(scan(), scan(), scan(), scan(), blank))
    engine = PageLanguages(["fra"], ["fra", "ara"], ["tlh"], [])
    start_job(client, app_headers, (FIXTURES / "born-digital-fr-ar.pdf").read_bytes())

    new_worker(engine=engine).run_pending()

    def pages(**labels: str) -> float:
        return meter("ocrd_pages_processed_total", **labels)

    tiff_pages = {"mime": "image/tiff", "outcome": "ocr"}
    assert [
        pages(language=language, **tiff_pages) for language in ("fra", "mixed", "other", "unknown")
    ] == [1, 1, 1, 1]
    assert pages(mime="image/tiff", outcome="blank") == 1
    assert pages(mime="application/pdf", outcome="native", language="unknown") >= 1


def test_a_page_that_the_engine_fails_on_is_counted_though_its_job_did_not_fail(
    client, app_headers, new_worker, meter
):
    class FailsOnTheSecondPage:
        def parse(self, request):
            if request.pages[0].index == 1:
                raise EngineUnavailableError("inference failed for page 1")
            return FixtureEngine().parse(request)

    job_id = start_job(client, app_headers, tiff(scan(), scan(), scan()))
    new_worker(engine=FailsOnTheSecondPage()).run_pending()

    assert get_job(client, app_headers, job_id)["status"] == "partially_completed"
    assert meter("ocrd_job_failures_total") == 0
    assert meter("ocrd_pages_processed_total", outcome="failed") == 1


def test_a_failed_job_is_counted_by_stage_reason_and_whose_fault_it_is(
    client, app_headers, new_worker, meter
):
    class Down:
        def parse(self, request):
            raise EngineUnavailableError("connection refused")

    start_job(client, app_headers, b"%PDF-1.7 truncated")
    start_job(client, app_headers)
    new_worker(engine=Down()).run_pending()

    failures = "ocrd_job_failures_total"
    assert meter(failures, stage="ingest", reason="invalid_input", fault="document") == 1
    assert meter(failures, stage="parse", reason="engine_unavailable", fault="service") == 1
    assert meter("ocrd_jobs_finished_total", status="failed") == 2
    assert meter("ocrd_stage_duration_seconds_count", stage="ingest", outcome="failed") == 1
    assert meter("ocrd_page_ocr_duration_seconds_count", outcome="engine_unavailable") == 1


class StorageWithoutText(LocalStorage):
    def put(self, key, content):
        if key.startswith("artifacts/txt/"):
            raise OSError("storage is down")
        super().put(key, content)


def test_a_lost_output_is_counted_by_whose_fault_it_is_though_the_job_did_not_fail(
    client, app_headers, new_worker, meter, clock, storage_dir, monkeypatch
):
    too_thin_for_a_pdf = png(scan((300, 10)))
    start_job(client, app_headers, too_thin_for_a_pdf, ["json", "pdf_searchable"])
    new_worker().run_pending()

    def crash(*args, **options):
        raise KeyError("a bug")

    monkeypatch.setattr("ocrd_v2.artifacts.canonical_to_searchable_pdf", crash)
    start_job(client, app_headers, outputs=["json", "pdf_searchable"])
    new_worker().run_pending()

    start_job(client, app_headers, png(scan(ink="Other")), outputs=["json", "txt"])
    for seconds in (0, 31, 301):  # all three attempts
        clock.advance(seconds=seconds)
        new_worker(storage=StorageWithoutText(storage_dir)).run_pending()

    def lost(**labels: str) -> float:
        return meter("ocrd_output_failures_total", **labels)

    assert lost(output="pdf_searchable", fault="document", reason="export_failed") == 1
    assert lost(output="pdf_searchable", fault="service", reason="internal_error") == 1
    assert lost(output="txt", fault="service", reason="internal_error") == 1
    assert lost() == meter("ocrd_jobs_finished_total", status="partially_completed") == 3
    assert meter("ocrd_job_failures_total") == 0


class WithoutPango(types.ModuleType):
    """WeasyPrint on a host that lacks its native libraries."""

    def __getattr__(self, name: str):
        raise OSError("cannot load library 'libpango-1.0-0'")


@pytest.mark.parametrize(
    ("installed", "cause"),
    [(None, "weasyprint"), (WithoutPango("weasyprint"), "libpango-1.0-0")],
    ids=["no-weasyprint", "no-pango"],
)
def test_a_worker_that_cannot_make_reflowed_pdfs_says_so_to_the_operator_only(
    client, app_headers, new_worker, meter, log_lines, monkeypatch, installed, cause
):
    monkeypatch.setitem(sys.modules, "weasyprint", installed)

    job_id = start_job(client, app_headers, outputs=["txt", "pdf_reflowed"])
    new_worker().run_pending()

    job = get_job(client, app_headers, job_id)
    assert job["status"] == "partially_completed"
    ((output, error),) = [(item["output"], item["error"]) for item in job["failed_outputs"]]
    assert (output, error["code"]) == ("pdf_reflowed", "pdf_renderer_unavailable")
    assert "Contact the operator" in error["message"]
    assert "Pango" not in error["message"] and cause not in error["message"]
    labels = {"output": "pdf_reflowed", "reason": "pdf_renderer_unavailable"}
    assert meter("ocrd_output_failures_total", fault="service", **labels) == 1
    (logged,) = [line for line in log_lines if '"error_code": "pdf_renderer_unavailable"' in line]
    assert cause in logged


def test_a_cpu_worker_that_cannot_make_reflowed_pdfs_says_so_when_it_starts(
    client, worker_environ, signal_handlers, monkeypatch, queue, caplog
):
    monkeypatch.setattr("ocrd_v2.job_queue.RedisJobQueue.from_url", lambda url: queue)
    monkeypatch.setattr("ocrd_v2.worker.Worker.run", lambda self: None)

    assert main(["worker", "--role", "cpu", "--http-port", "0"]) == 0
    assert "reflowed PDF" not in caplog.text

    monkeypatch.setitem(sys.modules, "weasyprint", WithoutPango("weasyprint"))
    assert main(["worker", "--role", "cpu", "--http-port", "0"]) == 0
    assert "libpango-1.0-0" in caplog.text

def test_a_stage_is_shown_while_it_runs(client, app_headers, new_worker, meter):
    seen = []

    class Watched(FixtureEngine):
        def parse(self, request):
            seen.append({stage: running(stage) for stage in ("ingest", "parse", "export")})
            return super().parse(request)

    def running(stage: str) -> float:
        return meter("ocrd_stages_running", stage=stage)

    start_job(client, app_headers)
    new_worker(engine=Watched()).run_pending()

    assert seen == [{"ingest": 0, "parse": 1, "export": 0}]
    assert running("parse") == 0


NEW_WORKER = """
import sys
from pathlib import Path
from ocrd_v2 import FixtureEngine, IngestLimits
from ocrd_v2.storage import LocalStorage
from ocrd_v2.telemetry import metrics
from ocrd_v2.worker import GPU_STAGES, Worker

storage = LocalStorage(Path(sys.argv[1]))
Worker(None, storage, None, stages=GPU_STAGES, limits=IngestLimits(), engine=FixtureEngine())
sys.stdout.buffer.write(metrics.exposition())
"""


def test_a_new_worker_reports_its_own_stages_before_it_has_done_anything(tmp_path):
    """Otherwise a rate misses the first job of each worker, which can take an hour."""
    command = [sys.executable, "-c", NEW_WORKER, str(tmp_path)]
    result = subprocess.run(command, capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    reported = {
        (name, *sorted(labels)): value
        for (name, labels), value in samples(result.stdout).items()
        if name in ("ocrd_stage_duration_seconds_count", "ocrd_stages_running")
    }
    assert reported == {
        ("ocrd_stage_duration_seconds_count", ("outcome", "completed"), ("stage", "parse")): 0,
        ("ocrd_stages_running", ("stage", "parse")): 0,
    }


def test_a_stage_whose_worker_crashes_is_no_longer_shown(client, app_headers, new_worker, meter):
    class Crash(BaseException):
        pass

    class Crashing:
        def parse(self, request):
            raise Crash

    start_job(client, app_headers)
    with pytest.raises(Crash):
        new_worker(engine=Crashing()).run_pending()

    assert meter("ocrd_stages_running") == 0


def test_a_job_that_waits_for_its_engine_is_not_counted_as_failed_until_it_gives_up(
    client, app_headers, new_worker, meter, clock, spans
):
    engine = GoesDown()

    def attempts(outcome: str) -> float:
        return meter("ocrd_stage_duration_seconds_count", stage="parse", outcome=outcome)

    start_job(client, app_headers)
    worker = new_worker(engine=engine, readiness=engine.readiness)

    worker.run_pending()
    assert (attempts("waiting"), attempts("failed")) == (1, 0)
    assert meter("ocrd_job_failures_total") == meter("ocrd_jobs_finished_total") == 0
    assert named(spans, Span.JOB_PARSE)[0].attributes["ocrd.outcome"] == "waiting"

    stays_down(worker, clock, minutes=60)
    assert (attempts("waiting"), attempts("failed")) == (1, 1)
    failure = {"stage": "parse", "reason": "engine_unavailable", "fault": "service"}
    assert meter("ocrd_job_failures_total", **failure) == 1
    assert meter("ocrd_jobs_finished_total", status="failed") == 1
    # The hour was not spent waiting for a worker.
    assert meter("ocrd_queue_wait_seconds_count", stage="parse") == 1
    assert len(named(spans, Span.JOB_QUEUE)) == 2


@pytest.mark.parametrize(
    ("error", "fault"),
    [
        (OfficeConverterUnavailableError("no soffice"), "service"),
        (OfficeConversionError("corrupt"), "document"),
        (OfficeConversionTimeoutError("slow"), "document"),
    ],
    ids=["unavailable", "failed", "timeout"],
)
def test_office_conversion_faults_are_told_apart(
    client, app_headers, new_worker, meter, monkeypatch, spans, error, fault
):
    def convert(self, data, mime):
        raise error

    monkeypatch.setattr(OfficeConverter, "convert", convert)
    start_job(client, app_headers, (FIXTURES / "office-fr-ar.docx").read_bytes())

    new_worker().run_pending()

    assert meter("ocrd_office_conversion_duration_seconds_count", outcome=error.code) == 1
    assert meter("ocrd_job_failures_total", stage="ingest", fault=fault, reason=error.code) == 1
    (converted,) = named(spans, Span.OFFICE_CONVERT)
    assert converted.attributes["error.type"] == error.code


def test_refusals_at_a_limit_are_counted(settings, queue, redis_client, new_worker):
    limited = replace(settings, anonymous_limits=AnonymousLimits(requests_per_minute=1))
    app = create_app(limited, queue=queue, rate_limiter=RateLimiter(redis_client))
    with TestClient(app) as client:
        meter = Meter(client)

        def key(**limits) -> dict[str, str]:
            body = {"name": "app", "scopes": ["parse", "read"], "limit_overrides": limits}
            created = client.post("/v1/admin/keys", json=body, headers=bearer(BOOTSTRAP))
            return bearer(created.json()["token"])

        slow = key(requests_per_minute=1)
        assert [client.get("/v1/jobs", headers=slow).status_code for _ in range(2)] == [200, 429]
        assert [client.get("/v1/jobs").status_code for _ in range(3)] == [401, 429, 429]
        one_job = key(concurrent_jobs=1, pages_per_document=1)
        source_id = upload_source(client, one_job, tiff(scan(), scan()))
        assert submit(client, one_job, source_id).status_code == 202
        assert submit(client, one_job, source_id).status_code == 429
        new_worker().run_pending()
        declared = {"size_bytes": 2000, "sha256": "0" * 64}
        for limits, status in ((dict(storage_bytes=1000), 409), (dict(upload_bytes=1000), 413)):
            refused = client.post("/v1/uploads", json=declared, headers=key(**limits))
            assert refused.status_code == status

        def refusals(limit: str, caller: str = "key") -> float:
            return meter("ocrd_limit_rejections_total", limit=limit, caller=caller)

        assert refusals("rate_limited") == 1
        assert refusals("rate_limited", "anonymous") == 2
        for limit in (
            "too_many_concurrent_jobs", "storage_quota_exceeded", "file_too_large", "too_many_pages",
        ):  # fmt: skip
            assert refusals(limit) == 1, limit


class FailingStorage(LocalStorage):
    def delete(self, key):
        raise OSError("storage is down")


def test_storage_errors_are_counted_but_missing_objects_are_not(
    client, app_headers, new_worker, storage_dir, meter
):
    created = client.post(
        "/v1/uploads", json={"size_bytes": 3, "sha256": "0" * 64}, headers=app_headers
    )
    path = f"/v1/uploads/{created.json()['id']}/finalize"
    assert client.post(path, headers=app_headers).status_code == 409
    assert meter("ocrd_storage_errors_total") == 0

    start_job(client, app_headers)
    new_worker(storage=FailingStorage(storage_dir)).run_pending()

    assert meter("ocrd_storage_errors_total", operation="delete", backend="local") > 0
    assert meter("ocrd_storage_errors_total", operation="put") == 0


def test_a_download_that_breaks_off_is_not_counted_as_a_success(
    client, app_headers, new_worker, meter, log_lines, spans, monkeypatch
):
    """Its status had been sent before the storage failed."""

    class Broken(io.BytesIO):
        def read(self, size=-1):
            raise OSError("the storage went away")

    job_id = start_job(client, app_headers)
    new_worker().run_pending()
    path = f"/v1/jobs/{job_id}/artifacts"
    artifact = client.get(path, headers=app_headers).json()["artifacts"][0]
    monkeypatch.setattr(LocalStorage, "get", lambda self, key: Broken())

    with pytest.raises(Exception):  # noqa: B017 - what the server does with it is up to Starlette
        client.get(f"{path}/{artifact['id']}/content", headers=app_headers)

    route = "/v1/jobs/{job_id}/artifacts/{artifact_id}/content"
    assert meter("ocrd_http_requests_total", route=route, status="aborted") == 1
    assert meter("ocrd_http_requests_total", route=route) == 1
    assert meter("ocrd_storage_errors_total", operation="get", backend="local") == 1
    (line,) = entries(log_lines, route=route)
    assert "cut off" in line["message"]
    (span,) = named(spans, f"GET {route}")
    assert span.status.status_code is StatusCode.ERROR


def test_an_unexpected_error_is_measured_under_one_name(
    client, app_headers, new_worker, meter, spans
):
    """Class names would add a time series for each kind of bug."""

    class Buggy:
        def parse(self, request):
            raise KeyError("blocks")

    start_job(client, app_headers)
    new_worker(engine=Buggy()).run_pending()

    durations = "ocrd_page_ocr_duration_seconds_count"
    assert meter(durations) == meter(durations, outcome="internal_error") > 0
    assert named(spans, Span.OCR_PAGE)[0].attributes["error.type"] == "KeyError"


def test_expired_uploads_that_are_deleted_are_counted(
    client, app_headers, database_url, storage_dir, meter
):
    declared = {"size_bytes": 3, "sha256": "0" * 64}
    assert client.post("/v1/uploads", json=declared, headers=app_headers).status_code == 201
    key = client.app.state.key_store.list()[-1]
    in_two_days = datetime.now(UTC) + timedelta(days=2)
    database = open_database(database_url)
    try:
        delete_expired_uploads(database, LocalStorage(storage_dir), in_two_days, key.id)
    finally:
        database.dispose()

    assert meter("ocrd_gc_deleted_total", kind="upload") == 1


def test_retention_metrics_are_exposed_before_anything_is_deleted(client):
    """So that a dashboard shows zero, and `rate()` sees the first deletion."""
    exposed = samples(scrape(client))

    for kind in metrics.GcKind:
        assert ("ocrd_gc_deleted_total", frozenset({("kind", kind.value)})) in exposed
        assert ("ocrd_gc_failures_total", frozenset({("kind", kind.value)})) in exposed
    for status in ("cancelled", "deleted", "expired"):
        assert ("ocrd_jobs_finished_total", frozenset({("status", status)})) in exposed


def test_a_process_that_collects_no_garbage_does_not_report_when_it_last_did():
    """A 0 would look like a collection in 1970, and set off every alert on the age."""
    script = "from ocrd_v2.telemetry import metrics; print(metrics.exposition().decode())"

    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)

    assert "ocrd_gc_deleted" in result.stdout
    assert "ocrd_gc_last_success" not in result.stdout


ADMIN = bearer(BOOTSTRAP)


@pytest.fixture
def database(client, database_url):
    database = open_database(database_url)
    yield database
    database.dispose()


@pytest.fixture
def new_retention(database, storage_dir, clock):
    """What a CPU worker collects garbage with, by default on working storage."""

    def new_retention(storage=None) -> Retention:
        storage = storage or LocalStorage(storage_dir)
        return Retention(database, InstrumentedStorage(storage), clock=clock)

    return new_retention


def cancel(client, job_id: str) -> None:
    assert client.post(f"/v1/jobs/{job_id}/cancel", headers=ADMIN).status_code == 200


def delete(client, job_id: str) -> None:
    assert client.delete(f"/v1/jobs/{job_id}", headers=ADMIN).status_code == 204


def test_a_cancelled_job_is_counted_once_and_not_as_a_failure(client, app_headers, meter):
    job_id = start_job(client, app_headers)
    cancel(client, job_id)
    cancel(client, job_id)

    assert meter("ocrd_jobs_finished_total", status="cancelled") == 1
    assert meter("ocrd_jobs_finished_total") == 1
    assert meter("ocrd_job_duration_seconds_count", status="cancelled") == 1
    assert meter("ocrd_job_failures_total") == 0


@pytest.mark.parametrize("end", [cancel, delete])
def test_a_stage_stopped_on_request_is_told_apart_from_a_takeover(
    client, app_headers, new_worker, meter, spans, end
):
    class EndsTheJob:
        def parse(self, request):
            end(client, job_id)
            return FixtureEngine().parse(request)

    job_id = start_job(client, app_headers)

    new_worker(engine=EndsTheJob()).run_pending()

    stages = "ocrd_stage_duration_seconds_count"
    assert meter(stages, stage="parse", outcome="cancelled") == 1
    assert meter(stages, outcome="lost") == 0
    (parse,) = named(spans, Span.JOB_PARSE)
    assert parse.attributes["ocrd.outcome"] == "cancelled"


def test_a_stage_taken_over_by_another_worker_is_lost(
    client, app_headers, new_worker, meter, clock
):
    class TakenOver:
        def parse(self, request):
            clock.advance(seconds=61)
            new_worker().run_pending()
            return FixtureEngine().parse(request)

    start_job(client, app_headers)

    new_worker(engine=TakenOver()).run_pending()

    stages = "ocrd_stage_duration_seconds_count"
    assert meter(stages, stage="parse", outcome="lost") == 1
    assert meter(stages, outcome="cancelled") == 0


def test_every_job_that_was_submitted_is_counted_as_finished_in_the_end(
    client, app_headers, new_worker, meter, clock, new_retention
):
    completed = start_job(client, app_headers)
    new_worker().run_pending()
    deleted = start_job(client, app_headers, outputs=["json"])
    start_job(client, app_headers, outputs=["json"])  # expires while it waits

    delete(client, completed)
    delete(client, deleted)
    clock.advance(days=8)
    new_retention().collect_garbage()

    def finished(**labels: str) -> float:
        return meter("ocrd_jobs_finished_total", **labels)

    assert [finished(status=status) for status in ("completed", "deleted", "expired")] == [1, 1, 1]
    assert finished() == meter("ocrd_jobs_submitted_total") == 3


def test_deletions_are_counted_by_kind(
    client, app_headers, new_worker, meter, clock, new_retention, storage_dir
):
    def deleted() -> dict[str, float]:
        return {kind.value: meter("ocrd_gc_deleted_total", kind=kind) for kind in metrics.GcKind}

    on_request = start_job(client, app_headers, outputs=["txt", "json"])
    start_job(client, app_headers)
    new_worker().run_pending()
    declared = {"size_bytes": 3, "sha256": "0" * 64}
    assert client.post("/v1/uploads", json=declared, headers=app_headers).status_code == 201
    LocalStorage(storage_dir).put(page_bundle_key(f"job_{'0' * 32}", 1), io.BytesIO(b"left behind"))

    delete(client, on_request)
    assert deleted() == {"job": 1, "source": 1, "artifact": 2, "upload": 0, "file": 0}

    clock.advance(days=8)
    new_retention().collect_garbage()
    new_retention().collect_garbage()
    assert deleted() == {"job": 2, "source": 2, "artifact": 3, "upload": 1, "file": 1}


def last_success(client) -> float | None:
    """When the last collection succeeded, in seconds since 1970."""
    return samples(scrape(client)).get(("ocrd_gc_last_success_timestamp_seconds", frozenset()))


def test_what_cannot_be_deleted_is_counted_until_a_collection_succeeds(
    client, app_headers, new_worker, meter, clock, new_retention, storage_dir
):
    """It means that documents stay longer than allowed."""
    new_retention().collect_garbage()
    succeeded = last_success(client)
    assert abs(succeeded - clock().timestamp()) < 60
    start_job(client, app_headers)
    new_worker().run_pending()
    clock.advance(days=8)

    collected = new_retention(FailingStorage(storage_dir)).collect_garbage()

    def failures(**labels: str) -> float:
        return meter("ocrd_gc_failures_total", **labels)

    assert failures(kind="job") == 1
    assert failures(kind="source") == 1
    assert collected.failed == failures()
    assert last_success(client) == succeeded

    assert new_retention().collect_garbage().failed == 0
    assert collected.failed == failures()
    assert abs(last_success(client) - clock().timestamp()) < 60


def test_a_stray_file_that_cannot_be_deleted_is_counted_too(
    client, meter, clock, new_retention, storage_dir, monkeypatch
):
    new_retention().collect_garbage()
    succeeded = last_success(client)
    LocalStorage(storage_dir).put(page_bundle_key(f"job_{'0' * 32}", 1), io.BytesIO(b"left behind"))
    clock.advance(days=8)

    def refuse(self, missing_ok=False):
        raise PermissionError("the file is open")

    with monkeypatch.context() as broken:
        broken.setattr("pathlib.Path.unlink", refuse)
        collected = new_retention().collect_garbage()

    assert (collected.files, collected.failed) == (0, 1)
    assert meter("ocrd_gc_failures_total", kind="file") == 1
    assert last_success(client) == succeeded


def test_a_deletion_on_request_that_must_be_repeated_is_counted(
    client, app_headers, meter, monkeypatch
):
    job_id = start_job(client, app_headers)
    monkeypatch.setattr(LocalStorage, "delete", FailingStorage.delete)

    delete(client, job_id)

    assert meter("ocrd_gc_failures_total", kind="job") == 1
    assert meter("ocrd_gc_deleted_total") == 0


def test_an_expired_upload_that_cannot_be_deleted_is_counted(
    client, app_headers, database, storage_dir, meter
):
    declared = {"size_bytes": 3, "sha256": "0" * 64}
    assert client.post("/v1/uploads", json=declared, headers=app_headers).status_code == 201
    key = client.app.state.key_store.list()[-1]
    in_two_days = datetime.now(UTC) + timedelta(days=2)

    delete_expired_uploads(database, FailingStorage(storage_dir), in_two_days, key.id)

    assert meter("ocrd_gc_failures_total", kind="upload") == 1
    assert meter("ocrd_gc_deleted_total", kind="upload") == 0


def test_files_that_a_finalize_or_a_worker_cannot_delete_are_counted(
    client, app_headers, new_worker, meter, monkeypatch
):
    monkeypatch.setattr(LocalStorage, "delete", FailingStorage.delete)

    start_job(client, app_headers)
    assert meter("ocrd_gc_failures_total", kind="file") == 1  # the copy in quarantine

    new_worker().run_pending()
    assert meter("ocrd_gc_failures_total", kind="file") == 2  # what the stages passed on


def test_a_collection_is_one_trace_with_its_storage_operations(
    client, app_headers, new_worker, meter, clock, new_retention, spans
):
    start_job(client, app_headers)
    new_worker().run_pending()
    clock.advance(days=8)
    spans.clear()

    new_retention().collect_garbage()

    (collection,) = named(spans, Span.RETENTION_COLLECT)
    deletions, sweeps = named(spans, Span.STORAGE_DELETE), named(spans, Span.STORAGE_SWEEP)
    assert deletions
    assert len(sweeps) == len(STORED_PREFIXES)
    assert {span.parent.span_id for span in deletions + sweeps} == {collection.context.span_id}
    assert meter("ocrd_storage_operation_duration_seconds_count", operation="sweep") == len(
        STORED_PREFIXES
    )


def test_ending_a_job_is_logged_with_the_key_that_asked(client, app_headers, log_lines):
    job_id = start_job(client, app_headers)
    cancel(client, job_id)
    cancel(client, job_id)
    delete(client, job_id)

    prefix = BOOTSTRAP.split("_")[1]
    for message in ("Job cancelled", "Job deleted"):
        assert len(entries(log_lines, message=message, job_id=job_id, key_prefix=prefix)) == 1


BOUNDED_LABELS = {
    "ocrd_http_requests": {"method", "route", "status"},
    "ocrd_http_request_duration_seconds": {"method", "route"},
    "ocrd_mcp_tool_call_duration_seconds": {"tool", "outcome"},
    "ocrd_jobs_submitted": set(),
    "ocrd_jobs_finished": {"status"},
    "ocrd_result_cache": {"outcome"},
    "ocrd_job_failures": {"stage", "fault", "reason"},
    "ocrd_output_failures": {"output", "fault", "reason"},
    "ocrd_job_duration_seconds": {"status"},
    "ocrd_queue_depth": {"stage"},
    "ocrd_queue_wait_seconds": {"stage"},
    "ocrd_stage_duration_seconds": {"stage", "outcome"},
    "ocrd_stages_running": {"stage"},
    "ocrd_pages_processed": {"mime", "language", "outcome"},
    "ocrd_page_ocr_duration_seconds": {"engine", "outcome"},
    "ocrd_office_conversion_duration_seconds": {"outcome"},
    "ocrd_export_duration_seconds": {"output", "outcome"},
    "ocrd_storage_operation_duration_seconds": {"operation", "backend"},
    "ocrd_storage_errors": {"operation", "backend"},
    "ocrd_limit_rejections": {"limit", "caller"},
    "ocrd_webhook_attempts": {"outcome"},
    "ocrd_webhook_deliveries": {"status"},
    "ocrd_gc_deleted": {"kind"},
    "ocrd_gc_failures": {"kind"},
    "ocrd_gc_last_success_timestamp_seconds": set(),
    "ocrd_dependency_up": {"dependency"},
    "ocrd_build": {"version"},
}


def test_metric_names_and_labels_are_stable_and_hold_no_identifiers(
    client, app_headers, new_worker, new_retention
):
    """Dashboards depend on these names. Changing one means changing the Grafana assets."""
    job_id = start_job(client, app_headers, outputs=[kind.value for kind in ArtifactKind])
    new_worker().run_pending()
    client.get("/readyz")
    new_retention().collect_garbage()
    job = get_job(client, app_headers, job_id)

    exposition = scrape(client)

    families = {
        family.name: {
            label for sample in family.samples for label in sample.labels if label != "le"
        }
        for family in text_string_to_metric_families(exposition)
        if family.name.startswith("ocrd_")
    }
    assert set(families) == set(BOUNDED_LABELS)
    assert {name: labels - BOUNDED_LABELS[name] for name, labels in families.items()} == {
        name: set() for name in families
    }
    token = app_headers["Authorization"].removeprefix("Bearer ")
    prefix = token.split("_")[1]
    for secret in (job_id, job["source_id"], job["key_id"], prefix, token, "scan.png"):
        assert secret not in re.sub(r" # \{.*", "", exposition)
    assert not re.search(r"(job|src|upl|art|key|evt)_[0-9a-f]{16}", exposition)


# --- traces ---------------------------------------------------------------------------


def test_one_trace_follows_a_job_from_the_request_through_the_workers(
    client, app_headers, new_worker, spans
):
    source_id = upload_source(client, app_headers, png())
    spans.clear()
    caller = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
    submitted = submit(
        client, app_headers | {"traceparent": caller}, source_id, ["txt", "pdf_searchable"]
    )
    new_worker(CPU_STAGES).run_pending()
    new_worker(GPU_STAGES).run_pending()
    new_worker(CPU_STAGES).run_pending()

    in_trace = [
        span
        for span in spans.get_finished_spans()
        if f"{span.context.trace_id:032x}" == "0af7651916cd43dd8448eb211c80319c"
    ]
    by_name = {span.name: span for span in in_trace}
    request, submission = by_name["POST /v1/jobs"], by_name[Span.JOB_SUBMIT]
    assert f"{request.parent.span_id:016x}" == "b7ad6b7169203331"
    assert submission.parent.span_id == request.context.span_id
    for name in (Span.JOB_INGEST, Span.JOB_PARSE, Span.JOB_EXPORT):
        stage = by_name[name]
        assert stage.parent.span_id == submission.context.span_id
        assert stage.attributes["ocrd.job_id"] == submitted.json()["id"]
        assert stage.attributes["ocrd.outcome"] == "completed"
    waits = [span for span in in_trace if span.name == Span.JOB_QUEUE]
    assert [span.attributes["ocrd.stage"] for span in waits] == ["ingest", "parse", "export"]
    assert by_name[Span.OCR_PAGE].parent.span_id == by_name[Span.JOB_PARSE].context.span_id
    assert by_name[Span.OCR_PAGE].attributes["ocrd.engine"] == "fixture"
    exports = [span for span in in_trace if span.name == Span.DOCUMENT_EXPORT]
    assert [span.attributes["ocrd.output"] for span in exports] == ["txt", "pdf_searchable"]
    export = by_name[Span.JOB_EXPORT].context.span_id
    assert {span.parent.span_id for span in exports} == {export}
    assert {Span.STORAGE_GET, Span.STORAGE_PUT, Span.STORAGE_DELETE} <= set(by_name)


def test_uploads_are_traced_through_storage(client, app_headers, spans):
    upload_source(client, app_headers, png())

    by_name = {span.name: span for span in spans.get_finished_spans()}
    finalize = by_name[Span.UPLOAD_FINALIZE]
    request = by_name["POST /v1/uploads/{upload_id}/finalize"]
    assert finalize.parent.span_id == request.context.span_id
    assert {Span.UPLOAD_CREATE, Span.UPLOAD_STORE} <= set(by_name)
    stored = [span for span in named(spans, Span.STORAGE_PUT)
              if span.parent.span_id == finalize.context.span_id]  # fmt: skip
    assert [span.attributes["ocrd.storage.backend"] for span in stored] == ["local"]
    assert request.attributes["http.route"] == "/v1/uploads/{upload_id}/finalize"
    assert request.attributes["http.response.status_code"] == 200


def test_spans_hold_no_content_names_addresses_or_messages(
    client, app_headers, new_worker, spans
):
    class Leaky:
        def parse(self, request):
            raise EngineContractError("engine returned 'Monsieur Dupont'")

    source_id = upload_source(client, app_headers, png(), filename="dupont-medical.png")
    submit(client, app_headers, source_id)
    new_worker(engine=Leaky()).run_pending()
    client.get("/v1/jobs?cursor=secret-query", headers=app_headers)

    recorded = "".join(span.to_json() for span in spans.get_finished_spans())
    token = app_headers["Authorization"].removeprefix("Bearer ")
    for secret in ("Dupont", "dupont", "secret-query", "testclient", token, token[-43:]):
        assert secret not in recorded
    (page,) = named(spans, Span.OCR_PAGE)
    assert page.status.status_code is StatusCode.ERROR
    assert page.attributes["error.type"] == "engine_contract_violation"
    (stage,) = named(spans, Span.JOB_PARSE)
    assert stage.status.status_code is StatusCode.ERROR
    assert stage.attributes["ocrd.outcome"] == "failed"


def test_a_job_from_before_tracing_still_runs(client, app_headers, new_worker, database_url):
    job_id = start_job(client, app_headers)
    database = open_database(database_url)
    with database.begin() as conn:
        conn.execute(jobs_table.update().values(traceparent=None))
    database.dispose()

    new_worker().run_pending()

    assert get_job(client, app_headers, job_id)["status"] == "completed"


# --- logs -----------------------------------------------------------------------------


def test_every_log_line_is_json_with_the_identifiers_that_apply(
    client, app_headers, new_worker, log_lines, spans
):
    source_id = upload_source(client, app_headers, png())
    response = submit(client, app_headers, source_id)
    job_id = response.json()["id"]
    new_worker().run_pending()
    prefix = app_headers["Authorization"].split("_")[1]

    (request,) = entries(log_lines, method="POST", route="/v1/jobs")
    assert request["request_id"] == response.headers["x-request-id"]
    assert (request["status"], request["key_prefix"], request["level"]) == (202, prefix, "INFO")
    assert (request["service"], request["env"]) == ("ocrd-test", "testing")
    assert request["version"] and request["duration_ms"] >= 0
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", request["timestamp"])
    (submitted,) = entries(log_lines, job_id=job_id, request_id=request["request_id"])
    assert submitted["trace_id"] == request["trace_id"]
    (http,) = named(spans, "POST /v1/jobs")
    assert request["trace_id"] == f"{http.context.trace_id:032x}"
    assert request["span_id"] == f"{http.context.span_id:016x}"

    (parsed,) = entries(log_lines, job_id=job_id, stage="parse")
    assert (parsed["engine"], parsed["key_prefix"]) == ("fixture", prefix)
    assert parsed["trace_id"] == request["trace_id"]
    assert {entry["stage"] for entry in entries(log_lines, job_id=job_id) if "stage" in entry} == {
        "ingest", "parse", "export",
    }  # fmt: skip
    known = {field.value for field in LogField}
    assert all(set(json.loads(line)) <= known for line in log_lines)


def test_a_keys_activity_can_be_found_by_its_prefix(client, new_worker, log_lines):
    created = create_key(client, "Jean Dupont's laptop", ["parse"])
    headers, prefix = bearer(created["token"]), created["key"]["prefix"]
    start_job(client, headers, b"%PDF-1.7 truncated")
    client.get("/v1/jobs", headers=headers)
    new_worker().run_pending()

    activity = entries(log_lines, key_prefix=prefix)

    assert {(entry.get("route"), entry.get("status")) for entry in activity} >= {
        ("/v1/uploads", 201), ("/v1/jobs", 202), ("/v1/jobs", 403),
    }  # fmt: skip
    assert entries(log_lines, key_prefix=prefix, error_code="insufficient_scope", scope="read")
    assert entries(log_lines, key_prefix=prefix, stage="ingest", error_code="invalid_input")
    assert "Dupont" not in "".join(log_lines)


def test_failed_authentication_is_logged_without_the_token(client, log_lines):
    created = create_key(client, "app", ["read"])
    key, token = created["key"], created["token"]
    client.post(f"/v1/admin/keys/{key['id']}/revoke", headers=bearer(BOOTSTRAP))
    wrong_secret = f"ocrd_{key['prefix']}_{'x' * 43}"
    invented = f"ocrd_ffffffffffff_{'x' * 43}"
    malformed = "ocrd_hunter2hunter2"
    log_lines.clear()

    for attempt in (token, wrong_secret, invented, malformed):
        assert client.get("/v1/jobs", headers=bearer(attempt)).status_code == 401
    assert client.get("/v1/jobs").status_code == 401

    failed = entries(log_lines, message="Authentication failed")
    assert [
        (entry["error_code"], entry.get("target_key_prefix"), entry.get("target_key_id"))
        for entry in failed
    ] == [
        ("api_key_revoked", key["prefix"], key["id"]),
        ("invalid_api_key", key["prefix"], key["id"]),
        ("invalid_api_key", "ffffffffffff", None),
        ("invalid_api_key", None, None),
        ("invalid_api_key", None, None),
    ]
    # Nobody proved to hold the key, so this is not the key's own activity.
    assert entries(log_lines, key_prefix=key["prefix"]) == []
    for secret in (token[-43:], "x" * 43, "hunter2"):
        assert secret not in "".join(log_lines)


@pytest.fixture
def api_port(settings, queue, redis_client):
    """The port of the API on a real server, which reuses connections."""
    app = create_app(settings, queue=queue, rate_limiter=RateLimiter(redis_client))
    server = uvicorn.Server(uvicorn.Config(app, log_config=None, access_log=False, ws="none"))
    with socket.create_server(("127.0.0.1", 0)) as listener:
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 30
        while not server.started:
            assert time.monotonic() < deadline
            time.sleep(0.02)
        yield listener.getsockname()[1]
        server.should_exit = True
        thread.join(30)


def test_requests_on_one_connection_are_not_logged_with_each_others_key(api_port, log_lines):
    connection = http.client.HTTPConnection("127.0.0.1", api_port, timeout=30)

    def request(method: str, path: str, body: bytes | None = None, **headers: str) -> bytes:
        kind = "application/json" if method == "POST" else "application/octet-stream"
        connection.request(method, path, body=body, headers={"Content-Type": kind} | headers)
        return connection.getresponse().read()

    admin = bearer(BOOTSTRAP)
    declared = json.dumps({"size_bytes": 999_990, "sha256": "0" * 64}).encode()
    upload = json.loads(request("POST", "/v1/uploads", declared, **admin))["id"]
    # Too long, so it is answered before all of it has arrived, and the server waits for the rest.
    request("PUT", f"/v1/uploads/{upload}/content", bytes(1_000_000), **admin)
    request("GET", "/v1/jobs", **admin)
    log_lines.clear()

    request("GET", "/v1/jobs")
    request("GET", "/v1/nothing")
    request("GET", "/openapi.json")
    connection.close()

    lines = entries(log_lines, logger="ocrd_v2.telemetry.request_telemetry")
    assert [line.get("key_prefix") for line in lines] == [None] * 3
    assert [line.get("error_code") for line in lines] == ["invalid_api_key", "not_found", None]
    assert entries(log_lines, key_prefix="0123456789ab") == []


def test_key_changes_are_logged_with_the_acting_admin(client, log_lines):
    admin = bearer(BOOTSTRAP)
    key = create_key(client, "Jean Dupont", ["read"])["key"]
    path = f"/v1/admin/keys/{key['id']}"
    client.patch(path, json={"scopes": ["read", "parse"]}, headers=admin)
    rotated = client.post(f"{path}/rotate", headers=admin).json()["token"]
    client.post(f"{path}/revoke", headers=admin)

    changes = entries(log_lines, target_key_id=key["id"], target_key_prefix=key["prefix"])

    assert [entry["message"] for entry in changes] == [
        "API key created", "API key updated", "API key rotated", "API key revoked",
    ]  # fmt: skip
    assert {entry["key_prefix"] for entry in changes} == {"0123456789ab"}
    assert [entry.get("scopes") for entry in changes[:2]] == [["read"], ["parse", "read"]]
    assert changes[1]["changed"] == ["scopes"]
    assert "Dupont" not in "".join(log_lines) and rotated[-43:] not in "".join(log_lines)


def test_a_workers_errors_are_logged_without_document_content(
    client, app_headers, new_worker, log_lines
):
    class Leaky:
        def __init__(self, error: Exception) -> None:
            self.error = error

        def parse(self, request):
            raise self.error

    class Invalid:
        """Returns a result that breaks the contract, whose error quotes the page's text."""

        def parse(self, request):
            result = FixtureEngine().parse(request).model_dump()
            result["pages"][0]["blocks"][0]["bbox"] = "Monsieur Dupont"
            return result

    for engine in (
        Leaky(KeyError("Monsieur Dupont")),
        Leaky(EngineContractError("engine read 'Monsieur Dupont'")),
        Invalid(),
    ):
        start_job(client, app_headers)
        new_worker(engine=engine).run_pending()

    text = "".join(log_lines)
    assert "Dupont" not in text
    raised = [entry["exception"] for entry in entries(log_lines) if "exception" in entry]
    assert any("KeyError" in trace and "in parse" in trace for trace in raised)
    # What an operator needs to fix the adapter is still there.
    assert any("pages.0.blocks.0.bbox" in trace for trace in raised)


def test_an_unexpected_error_can_be_found_by_the_request_id_that_the_client_got(
    settings, queue, redis_client, log_lines, spans, monkeypatch
):
    def fail(self, *args, **options):
        raise RuntimeError("Monsieur Dupont")

    monkeypatch.setattr("ocrd_v2.jobs.JobService.list", fail)
    app = create_app(settings, queue=queue, rate_limiter=RateLimiter(redis_client))
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/v1/jobs", headers=bearer(BOOTSTRAP))

    error = error_of(response, 500)
    request_id = response.headers["x-request-id"]
    assert error["code"] == "internal_error"
    assert request_id in error["message"] and "Dupont" not in response.text
    (request,) = entries(log_lines, request_id=request_id, status=500)
    assert request["error_code"] == "internal_error"
    (span,) = named(spans, "GET /v1/jobs")
    assert span.status.status_code is StatusCode.ERROR
    assert span.attributes["error.type"] == "RuntimeError"
    assert "Dupont" not in span.to_json()


def formatted(message: str, *args, logger: str = "ocrd_v2.test", exc: Exception | None = None):
    info = None if exc is None else (type(exc), exc, None)
    record = logging.LogRecord(logger, logging.WARNING, "x.py", 7, message, args, info)
    return json.loads(JsonFormatter("ocrd-test", "testing").format(record))


@pytest.mark.parametrize(
    ("message", "secret"),
    [
        ("token ocrd_0123456789ab_" + "S" * 43, "S" * 43),
        (f"secret {WEBHOOK_SECRET}", WEBHOOK_SECRET[6:]),
        ("GET https://s3.example/b/k?X-Amz-Signature=abc123&X-Amz-Credential=c", "abc123"),
        ("connect to postgresql+psycopg://ocrd:hunter2@db/ocrd", "hunter2"),
        ("connect to redis://:hunter2@redis:6379/0", "hunter2"),
        ("sent Authorization: Bearer abcdef.ghi", "abcdef.ghi"),
    ],
    ids=["api-key", "webhook-secret", "presigned-url", "database-url", "redis-url", "bearer"],
)
def test_secrets_are_removed_from_messages_and_errors(message, secret):
    """A second line of defence: no code should log these in the first place."""
    assert secret not in json.dumps(formatted(message))
    assert secret not in json.dumps(formatted("failed: %s", message))
    assert secret not in json.dumps(formatted("failed", exc=OSError(message)))


def test_a_database_that_cannot_be_reached_is_explained_but_other_database_errors_are_not():
    """The others can quote a row."""
    down = OperationalError("SELECT 1", {}, OSError("connection refused"))
    broken = IntegrityError("INSERT", {}, ValueError("Monsieur Dupont"))

    assert "connection refused" in formatted("failed", exc=down)["exception"]
    assert "Dupont" not in json.dumps(formatted("failed", exc=broken))


def test_an_api_key_that_is_removed_leaves_its_prefix():
    entry = formatted("token ocrd_0123456789ab_" + "S" * 43)

    assert "ocrd_0123456789ab_" in entry["message"]


def test_other_libraries_messages_are_withheld():
    """They can quote the document: WeasyPrint, for one, quotes markup that it ignores."""
    entry = formatted("Ignored `%s`", "Monsieur Dupont", logger="weasyprint")

    assert "Dupont" not in json.dumps(entry)
    assert (entry["logger"], entry["source"], entry["level"]) == ("weasyprint", "x.py:7", "WARNING")


def test_fields_that_are_not_part_of_the_schema_are_dropped():
    record = logging.makeLogRecord({"name": "ocrd_v2", "msg": "hi", "filename_of_upload": "cv.pdf"})
    with bound(job_id="job_1"):
        entry = json.loads(JsonFormatter("s", "e").format(record))

    assert entry["job_id"] == "job_1"
    assert "cv.pdf" not in json.dumps(entry)


def test_a_leftover_conversion_directory_is_logged_with_its_job(
    client, app_headers, new_worker, log_lines, monkeypatch
):
    """It holds an uploaded document, so the operator must be able to find it."""

    def convert(self, data, mime):
        with self._job_dir():
            raise OfficeConversionError("corrupt")

    def rmtree(path, onexc):
        onexc(os.rmdir, str(path), PermissionError("in use"))

    monkeypatch.setattr(OfficeConverter, "convert", convert)
    monkeypatch.setattr("ocrd_v2.office_ingest.shutil.rmtree", rmtree)
    job_id = start_job(client, app_headers, (FIXTURES / "office-fr-ar.docx").read_bytes())

    new_worker().run_pending()

    (leftover,) = entries(log_lines, logger="ocrd_v2.office_ingest")
    assert leftover["job_id"] == job_id
    assert "ocrd-office-" in leftover["message"]


# --- webhooks -------------------------------------------------------------------------


@pytest.fixture
def receiver():
    """A webhook endpoint that answers with ``statuses`` in turn, then with 204."""
    statuses: list[int] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(statuses.pop(0) if statuses else 204)
            self.end_headers()

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/hooks?token=hook-token", statuses
    server.shutdown()
    server.server_close()


def test_webhook_attempts_are_counted_and_traced_without_the_url(
    client, app_headers, new_worker, receiver, database_url, clock, meter, spans, log_lines
):
    url, statuses = receiver
    statuses.append(500)
    job_id = start_job(client, app_headers, webhook={"url": url, "secret": WEBHOOK_SECRET})
    new_worker().run_pending()
    database = open_database(database_url)
    sender = WebhookSender.from_env({"OCRD_WEBHOOK_ALLOWED_NETWORKS": "127.0.0.0/8"})
    deliverer = WebhookDeliverer(WebhookOutbox(database, clock=clock), sender)

    deliverer.run_pending()
    assert meter("ocrd_webhook_attempts_total", outcome="unsuccessful_response") == 1
    assert meter("ocrd_webhook_deliveries_total") == 0
    clock.advance(seconds=31)
    deliverer.run_pending()
    database.dispose()

    assert meter("ocrd_webhook_attempts_total", outcome="delivered") == 1
    assert meter("ocrd_webhook_deliveries_total", status="delivered") == 1
    attempts = named(spans, Span.WEBHOOK_ATTEMPT)
    (submission,) = named(spans, Span.JOB_SUBMIT)
    assert [span.attributes["ocrd.outcome"] for span in attempts] == [
        "unsuccessful_response", "delivered",
    ]  # fmt: skip
    assert {span.parent.span_id for span in attempts} == {submission.context.span_id}
    (warning,) = entries(log_lines, logger="ocrd_v2.webhook_delivery")
    assert warning["job_id"] == job_id and warning["key_prefix"]
    recorded = "".join(log_lines) + "".join(s.to_json() for s in spans.get_finished_spans())
    assert "hook-token" not in recorded and "/hooks" not in recorded
    assert WEBHOOK_SECRET[6:] not in recorded


# --- health and readiness -------------------------------------------------------------


def test_the_api_is_ready_when_its_dependencies_are(client):
    assert client.get("/healthz").json() == {"status": "ok"}

    ready = client.get("/readyz")

    assert ready.status_code == 200
    assert ready.json() == {
        "status": "ready",
        "dependencies": {
            "database": {"status": "available"},
            "queue": {"status": "available"},
            "storage": {"status": "available"},
        },
    }


def unavailable(client) -> set[str]:
    response = client.get("/readyz")
    assert response.status_code == 503, response.text
    assert response.json()["status"] == "unavailable"
    return {
        name
        for name, state in response.json()["dependencies"].items()
        if state["status"] != "available"
    }


def test_the_api_is_not_ready_while_the_queue_is_down(settings, log_lines):
    server = fakeredis.FakeServer()
    redis = fakeredis.FakeRedis(server=server)
    app = create_app(settings, queue=RedisJobQueue(redis), rate_limiter=RateLimiter(redis))
    with TestClient(app) as client:
        server.connected = False
        assert unavailable(client) == {"queue"}
        assert unavailable(client) == {"queue"}
        assert client.get("/healthz").status_code == 200
        exposed = samples(scrape(client))
        assert exposed["ocrd_dependency_up", frozenset({("dependency", "queue")})] == 0
        assert not [name for name, _ in exposed if name == "ocrd_queue_depth"]  # unknown, not 0

        server.connected = True
        assert client.get("/readyz").status_code == 200

    # Once each, however often the probes ask.
    changes = entries(log_lines, logger="ocrd_v2.telemetry.health")
    assert [(entry["level"], entry["dependency"]) for entry in changes] == [
        ("ERROR", "queue"), ("INFO", "queue"),
    ]  # fmt: skip


def test_the_api_is_not_ready_while_redis_refuses_writes(settings):
    """As it does when it is out of memory or cannot save. It still answers reads."""

    class ReadOnly(fakeredis.FakeRedis):
        refuses = True

        def execute_command(self, *args, **options):
            if self.refuses and args[0] not in ("LLEN", "LRANGE", "PING"):
                raise redis.ResponseError("MISCONF Redis is configured to save RDB snapshots")
            return super().execute_command(*args, **options)

    server = ReadOnly()
    app = create_app(settings, queue=RedisJobQueue(server), rate_limiter=RateLimiter(server))
    with TestClient(app) as client:
        assert unavailable(client) == {"queue"}
        server.refuses = False
        assert client.get("/readyz").status_code == 200


def test_the_api_is_not_ready_without_its_storage_or_database(
    settings, queue, storage_dir, monkeypatch
):
    with TestClient(create_app(settings, queue=queue)) as client:
        partial = storage_dir / ".partial"
        partial.rmdir()
        assert unavailable(client) == {"storage"}
        partial.mkdir()
        assert client.get("/readyz").status_code == 200

        def refuse(*args, **options):
            raise OSError("connection refused to db.internal")

        monkeypatch.setattr("sqlalchemy.engine.Engine.connect", refuse)
        assert unavailable(client) == {"database"}
        assert "db.internal" not in client.get("/readyz").text


def test_a_busy_connection_pool_does_not_make_the_database_look_unavailable(
    settings, queue, monkeypatch
):
    opened = []
    monkeypatch.setattr(
        "ocrd_v2.api.app.open_database", lambda url: opened.append(open_database(url)) or opened[0]
    )
    with TestClient(create_app(settings, queue=queue)) as client:
        (engine,) = opened
        with contextlib.ExitStack() as held:
            for _ in range(engine.pool.size() + engine.pool._max_overflow):
                held.enter_context(engine.connect())
            assert client.get("/readyz").status_code == 200


def test_the_api_is_not_ready_while_its_database_is_read_only(settings, queue):
    """As PostgreSQL is after a failover to a standby that was not promoted."""
    if not settings.database_url.startswith("postgresql"):
        pytest.skip("needs PostgreSQL")
    with TestClient(create_app(settings, queue=queue)) as client:
        assert client.get("/readyz").status_code == 200
    read_only = f"{settings.database_url}?options=-cdefault_transaction_read_only%3Don"
    settings = replace(settings, database_url=read_only, bootstrap_admin_key=None)
    with TestClient(create_app(settings, queue=queue)) as client:
        assert unavailable(client) == {"database"}


def test_a_dependency_that_hangs_counts_as_unavailable():
    release = threading.Event()
    calls = []

    def hang() -> None:
        calls.append(1)
        release.wait(30)

    readiness = Readiness({Dependency.DATABASE: hang}, timeout=0.05)
    reports = [readiness.check() for _ in range(3)]
    started = len(calls)
    release.set()
    deadline = time.monotonic() + 5
    while not (ready := readiness.check().ready) and time.monotonic() < deadline:
        time.sleep(0.01)

    assert [report.ready for report in reports] == [False] * 3
    assert started == 1  # threads do not pile up behind a dependency that hangs
    assert ready


def hold_the_interpreter(seconds: float) -> None:
    """Let no other thread run Python, as Paddle does while a model reads an image."""
    if os.name == "nt":
        ctypes.PyDLL("kernel32").Sleep(int(seconds * 1000))
    else:
        ctypes.PyDLL(None).usleep(int(seconds * 1_000_000))


def test_a_check_that_the_process_itself_holds_up_does_not_count_as_an_outage():
    """The dependency answers at once, but the process cannot take the answer in time."""
    asked = threading.Event()

    def answers_at_once() -> None:
        asked.set()
        for _ in range(3):  # requests, as the check of the primary engine makes
            time.sleep(0.02)

    def read_a_page() -> None:
        asked.wait(10)
        hold_the_interpreter(1.5)

    page = threading.Thread(target=read_a_page)
    page.start()
    report = Readiness({Dependency.ENGINE: answers_at_once}, timeout=0.5).check()
    page.join()

    assert report.ready


def test_a_check_that_never_ends_does_not_keep_a_recovered_dependency_unavailable(monkeypatch):
    """A connection to a server that vanished can hang for good."""
    monkeypatch.setattr("ocrd_v2.telemetry.health._STUCK_SECONDS", 0.05)
    release = threading.Event()
    calls = []

    def hang_at_first() -> None:
        calls.append(1)
        if len(calls) <= 2:
            release.wait(60)

    readiness = Readiness({Dependency.DATABASE: hang_at_first}, timeout=0.02)
    deadline = time.monotonic() + 10
    while not (ready := readiness.check().ready) and time.monotonic() < deadline:
        time.sleep(0.02)
    started = len(calls)
    release.set()

    assert ready
    assert started == 3


def test_checks_that_never_end_do_not_pile_up(monkeypatch):
    monkeypatch.setattr("ocrd_v2.telemetry.health._STUCK_SECONDS", 0.01)
    release = threading.Event()
    calls = []

    def hang() -> None:
        calls.append(1)
        release.wait(60)

    readiness = Readiness({Dependency.DATABASE: hang}, timeout=0.02)
    assert not any(readiness.check().ready for _ in range(12))
    started = len(calls)
    release.set()

    assert started == 4


def test_a_postgresql_server_that_vanished_is_noticed():
    """The defaults of the driver and the system would let a check or a job hang for minutes."""
    pytest.importorskip("psycopg")

    def options(url: str) -> dict:
        engine = connect(url)
        found = {}

        @event.listens_for(engine, "do_connect")
        def note(dialect, record, args, kwargs):
            found.update(kwargs)
            raise OSError("no server")

        with pytest.raises(OSError):
            engine.connect()
        return found

    url = "postgresql+psycopg://ocrd@db.invalid/ocrd"
    default = options(url)
    assert default["connect_timeout"] == 10
    assert default["tcp_user_timeout"] == 60_000
    assert int(options(f"{url}?connect_timeout=3")["connect_timeout"]) == 3


def test_probes_and_scrapes_are_not_limited_logged_or_traced(
    settings, queue, redis_client, log_lines, spans
):
    limited = replace(settings, anonymous_limits=AnonymousLimits(requests_per_minute=1))
    app = create_app(limited, queue=queue, rate_limiter=RateLimiter(redis_client))
    with TestClient(app) as client:
        log_lines.clear()
        spans.clear()
        for path in ("/healthz", "/readyz", "/metrics") * 3:
            assert client.get(path).status_code == 200, path

        assert log_lines == []
        assert spans.get_finished_spans() == ()
        assert client.get("/v1/jobs").status_code == 401  # the address has its request left
        assert error_of(client.get("/v1/jobs"), 429)["code"] == "rate_limited"


def test_openapi_documents_the_health_routes(client):
    paths = client.get("/openapi.json").json()["paths"]

    assert "503" in paths["/readyz"]["get"]["responses"]
    for path in ("/healthz", "/readyz", "/metrics"):
        assert "security" not in paths[path]["get"]


# --- workers --------------------------------------------------------------------------


def test_a_worker_serves_health_readiness_and_metrics():
    up = [True]

    def check():
        if not up[0]:
            raise EngineUnavailableError("vLLM at http://10.0.0.7:8118 is down")
        return FixtureEngine().check()

    readiness = Readiness({Dependency.ENGINE: check})
    with serving_health(readiness, "127.0.0.1", 0) as port:
        base = f"http://127.0.0.1:{port}"
        assert fetch(f"{base}/healthz") == (200, "application/json", '{"status": "ok"}')
        status, _, body = fetch(f"{base}/readyz")
        assert status == 200
        engine = json.loads(body)["dependencies"]["engine"]
        assert (engine["name"], engine["model"]) == ("fixture", "deterministic-fixture-v1")
        status, content_type, body = fetch(f"{base}/metrics")
        assert status == 200 and content_type.startswith("application/openmetrics-text")
        assert "ocrd_stage_duration_seconds" in body

        up[0] = False
        status, _, body = fetch(f"{base}/readyz")
        assert status == 503 and "10.0.0.7" not in body
        assert fetch(f"{base}/healthz")[0] == 200
        assert fetch(f"{base}/v1/jobs")[0] == 404

    with pytest.raises(urllib.error.URLError):
        fetch(f"{base}/healthz")


def test_a_worker_reports_its_libreoffice_version(monkeypatch):
    monkeypatch.setattr(OfficeConverter, "version", lambda self: "24.2.7.2")
    readiness = Readiness({Dependency.OFFICE_CONVERTER: OfficeConverter().check})

    assert readiness.check().as_json()["dependencies"] == {
        "office_converter": {"status": "available", "name": "libreoffice", "version": "24.2.7.2"}
    }


def test_a_worker_is_not_ready_once_libreoffice_stops_working(monkeypatch):
    """Although its version was read before, for example because the sandbox broke since."""
    broken = []

    def execute(self, job_dir, argv):
        if broken:
            raise OfficeConverterUnavailableError("the bwrap sandbox could not start")
        return b"LibreOffice 24.2.7.2", b"", 0

    monkeypatch.setattr(OfficeConverter, "_execute", execute)
    converter = OfficeConverter(soffice=sys.executable, sandbox="external")
    readiness = Readiness({Dependency.OFFICE_CONVERTER: converter.check})
    assert readiness.check().ready

    broken.append(True)
    with pytest.raises(OfficeConverterUnavailableError):
        converter.convert(b"PK", DOCX_MIME)

    assert not readiness.check().ready
    broken.clear()
    assert readiness.check().ready


class Switch:
    """A dependency that a test turns off and on."""

    def __init__(self, error: Exception) -> None:
        self.error, self.up = error, False

    def check(self) -> None:
        if not self.up:
            raise self.error


@pytest.mark.parametrize(
    ("dependency", "waits_at"),
    [(Dependency.ENGINE, "parse"), (Dependency.OFFICE_CONVERTER, "ingest")],
)
def test_a_worker_leaves_jobs_queued_while_what_their_stage_needs_is_down(
    client, app_headers, new_worker, dependency, waits_at
):
    """Otherwise it would take job after job and fail each one."""
    switch = Switch(EngineUnavailableError("down"))
    worker = new_worker(readiness=Readiness({dependency: switch.check}))
    job_id = start_job(client, app_headers)

    worker.run_pending()
    job = get_job(client, app_headers, job_id)
    assert (job["stage"], job["finished_at"]) == (waits_at, None)

    switch.up = True
    worker.run_pending()
    assert get_job(client, app_headers, job_id)["status"] == "completed"


def test_a_running_worker_resumes_when_its_dependency_is_back(
    client, app_headers, new_worker, look_often
):
    switch = Switch(OSError("down"))
    worker = new_worker(readiness=Readiness({Dependency.DATABASE: switch.check}))
    job_id = start_job(client, app_headers)
    thread = threading.Thread(target=worker.run)
    thread.start()
    try:
        time.sleep(0.2)
        waiting = get_job(client, app_headers, job_id)["status"]
        switch.up = True
        deadline = time.monotonic() + 20
        while (status := get_job(client, app_headers, job_id)["status"]) != "completed":
            assert time.monotonic() < deadline, status
            time.sleep(0.05)
    finally:
        worker.stop()
        thread.join()

    assert waiting == "queued"


def test_a_worker_takes_nothing_while_shared_services_are_down(client, app_headers, new_worker):
    switch = Switch(OSError("down"))
    worker = new_worker(readiness=Readiness({Dependency.STORAGE: switch.check}))
    job_id = start_job(client, app_headers)

    worker.run_pending()

    assert get_job(client, app_headers, job_id)["status"] == "queued"


def test_an_engine_that_does_not_answer_does_not_hold_up_the_other_stages(
    client, app_headers, new_worker, look_often
):
    checks = []
    hangs, release = threading.Event(), threading.Event()

    def check() -> None:
        checks.append(1)
        if len(checks) > 1:
            hangs.set()
            release.wait(60)
        raise EngineUnavailableError("down")

    worker = new_worker(readiness=Readiness({Dependency.ENGINE: check}, timeout=60))
    thread = threading.Thread(target=worker.run)
    thread.start()
    try:
        assert hangs.wait(20)
        job_id = start_job(client, app_headers)
        deadline = time.monotonic() + 20
        while (stage := get_job(client, app_headers, job_id)["stage"]) != "parse":
            assert time.monotonic() < deadline, stage
            time.sleep(0.05)
    finally:
        release.set()
        worker.stop()
        thread.join()


def test_a_worker_shows_an_optional_dependency_without_needing_it(meter, log_lines):
    switch = Switch(OfficeConverterUnavailableError("no soffice in /opt/office"))
    readiness = Readiness({}, optional={Dependency.OFFICE_CONVERTER: switch.check})

    with serving_health(readiness, "127.0.0.1", 0) as port:
        status, _, body = fetch(f"http://127.0.0.1:{port}/readyz")
        assert status == 200 and "/opt/office" not in body
        assert json.loads(body) == {
            "status": "ready",
            "dependencies": {"office_converter": {"status": "unavailable", "optional": True}},
        }
        switch.up = True
        body = fetch(f"http://127.0.0.1:{port}/readyz")[2]
        assert json.loads(body)["dependencies"] == {
            "office_converter": {"status": "available", "optional": True}
        }

    changes = entries(log_lines, logger="ocrd_v2.telemetry.health")
    assert [entry["level"] for entry in changes] == ["WARNING", "INFO"]
    assert "/opt/office" in changes[0]["exception"]


def test_a_worker_can_serve_its_health_over_ipv6():
    if not socket.has_dualstack_ipv6():
        pytest.skip("needs IPv6")
    for host in ("::1", "::"):
        with serving_health(Readiness({}), host, 0) as port:
            assert fetch(f"http://[::1]:{port}/healthz")[0] == 200
            if host == "::":  # health checks on the same machine often use this
                assert fetch(f"http://127.0.0.1:{port}/healthz")[0] == 200


def test_the_worker_command_serves_its_health(
    client, worker_environ, signal_handlers, monkeypatch, queue
):
    monkeypatch.setattr("ocrd_v2.job_queue.RedisJobQueue.from_url", lambda url: queue)
    port = free_port()
    seen = []

    def probe() -> None:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            with contextlib.suppress(OSError):
                seen.append(fetch(f"http://127.0.0.1:{port}/readyz"))
                break
            time.sleep(0.05)
        signal.raise_signal(signal.SIGINT)

    watcher = threading.Thread(target=probe)
    watcher.start()
    arguments = ["--role", "cpu", "--role", "gpu", "--engine", "fixture"]
    assert main(["worker", *arguments, "--http-port", str(port)]) == 0
    watcher.join()

    ((status, _, body),) = seen
    assert status == 200, body
    found = json.loads(body)["dependencies"]
    assert found.pop("office_converter")["optional"] is True
    assert set(found) == {"database", "queue", "storage", "engine"}


def test_a_worker_whose_port_is_taken_does_not_start(client, worker_environ, capsys):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]

        assert main(["worker", "--role", "cpu", "--http-port", str(port)]) == 1

    assert "--http-port" in capsys.readouterr().err


def test_a_cpu_worker_needs_libreoffice_unless_told_otherwise(
    client, worker_environ, monkeypatch, capsys
):
    assert needs_office({}) is True
    assert needs_office({"OCRD_OFFICE_CONVERSION": "optional"}) is False
    monkeypatch.setenv("OCRD_OFFICE_CONVERSION", "sometimes")
    assert main(["worker", "--role", "cpu", "--http-port", "0"]) == 1
    assert "OCRD_OFFICE_CONVERSION" in capsys.readouterr().err


# --- the primary engine's readiness ---------------------------------------------------


@pytest.fixture
def vllm():
    """A stand-in for the pinned vLLM server; ``answers`` maps paths to JSON."""
    answers = {
        "/health": "",
        "/version": {"version": "0.19.0"},
        "/v1/models": {
            "data": [
                {
                    "id": "PaddleOCR-VL-1.8-0.9B@7ce6ff8e4aac449e61f6086641912161b09216ae"
                    "+gpu=0.5+seqs=16+batch=16384",
                    "max_model_len": 16384,
                }
            ]
        },
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200 if self.path in answers else 503)
            self.end_headers()
            self.wfile.write(json.dumps(answers.get(self.path)).encode())

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/v1", answers
    server.shutdown()
    server.server_close()


def test_the_primary_engine_reports_its_model_and_server(vllm, monkeypatch):
    url, answers = vllm
    monkeypatch.setattr("ocrd_v2.paddle_engine._check_packages", lambda: None)
    monkeypatch.setattr("ocrd_v2.paddle_engine._verify_model", lambda root, name, digest: root)
    engine = PaddleOCREngine(server_url=url)

    status = engine.check()

    assert status["name"] == "paddleocr-vl"
    assert status["model"] == "PaddlePaddle/PaddleOCR-VL-1.8"
    assert (status["version"], status["vllm"]) == (engine.version, "0.19.0")
    assert (status["gpu_memory_utilization"], status["max_num_seqs"]) == (0.5, 16)
    answers["/version"] = {"version": "0.20.0"}
    with pytest.raises(EngineUnavailableError, match="0.19.0"):
        engine.check()


def test_the_primary_engine_is_not_ready_without_its_packages_or_server(vllm):
    url, _ = vllm
    with pytest.raises(EngineUnavailableError):  # the test environment has no PaddleOCR
        PaddleOCREngine(server_url=url).check()


def test_the_primary_engine_is_not_ready_once_the_model_died_behind_its_server(vllm, monkeypatch):
    """vLLM then answers for some seconds more, and only its health check tells."""
    url, answers = vllm
    monkeypatch.setattr("ocrd_v2.paddle_engine._check_packages", lambda: None)
    monkeypatch.setattr("ocrd_v2.paddle_engine._verify_model", lambda root, name, digest: root)
    engine = PaddleOCREngine(server_url=url)
    engine.check()

    del answers["/health"]

    with pytest.raises(EngineUnavailableError, match="cannot verify the vLLM server"):
        engine.check()


def test_an_engine_that_failed_to_load_stays_unavailable(vllm, monkeypatch):
    """Its worker would otherwise take a job, fail it, look ready again and take the next."""
    url, _ = vllm
    monkeypatch.setattr("ocrd_v2.paddle_engine._check_packages", lambda: None)
    monkeypatch.setattr("ocrd_v2.paddle_engine._verify_model", lambda root, name, digest: root)
    engine = PaddleOCREngine(server_url=url)
    engine.check()
    with pytest.raises(EngineUnavailableError, match="cannot initialize"):
        engine.parse(EngineRequest(pages=()))

    def described() -> str:
        with pytest.raises(EngineUnavailableError, match="cannot initialize") as raised:
            engine.check()
        return "".join(traceback.format_exception(raised.value))

    reports = [described() for _ in range(3)]
    assert "ModuleNotFoundError" in reports[0]  # why it could not be loaded
    assert len(set(reports)) == 1  # a worker checks, and logs, for as long as it runs


def install_paddleocr(monkeypatch, pipeline) -> None:
    """Stand-ins for the packages that the primary engine loads."""
    paddleocr = types.ModuleType("paddleocr")
    paddleocr.PaddleOCRVL = pipeline
    langid = types.ModuleType("py3langid.langid")
    langid.MODEL_FILE = "model"
    langid.LanguageIdentifier = SimpleNamespace(
        from_model_file=lambda path: SimpleNamespace(set_languages=lambda languages: None)
    )
    for name, module in (
        ("paddleocr", paddleocr),
        ("paddle", types.ModuleType("paddle")),
        ("py3langid", types.ModuleType("py3langid")),
        ("py3langid.langid", langid),
    ):
        monkeypatch.setitem(sys.modules, name, module)


PADDLE_TAKES_SIGTERM = """
import ctypes, signal
set_handler = ctypes.CDLL(None).signal
set_handler.argtypes = [ctypes.c_int, ctypes.c_void_p]
set_handler(signal.SIGTERM, signal.SIG_IGN.value)
"""


@pytest.mark.skipif(os.name != "posix", reason="Windows cannot send SIGTERM")
def test_the_primary_engine_leaves_sigterm_to_the_worker_while_its_models_load(
    vllm, monkeypatch, signal_handlers, tmp_path
):
    """Paddle takes it over in C++ when it is imported, and ends the process at once."""
    url, _ = vllm
    monkeypatch.setattr("ocrd_v2.paddle_engine._check_packages", lambda: None)
    monkeypatch.setattr("ocrd_v2.paddle_engine._verify_model", lambda root, name, digest: root)
    received = []

    def pipeline(**options) -> None:
        import paddle  # noqa: F401  # the real one does so too

        os.kill(os.getpid(), signal.SIGTERM)
        assert received == ["SIGTERM"]
        received.append("loaded")
        raise RuntimeError("no such model")

    install_paddleocr(monkeypatch, pipeline)
    monkeypatch.delitem(sys.modules, "paddle")
    (tmp_path / "paddle.py").write_text(PADDLE_TAKES_SIGTERM)
    monkeypatch.syspath_prepend(tmp_path)
    signal.signal(signal.SIGTERM, lambda *_: received.append("SIGTERM"))

    with pytest.raises(EngineUnavailableError, match="cannot initialize"):
        PaddleOCREngine(server_url=url).parse(EngineRequest(pages=()))

    assert received == ["SIGTERM", "loaded"]


def test_the_primary_engines_libraries_log_as_the_service_does(vllm, monkeypatch, log_lines):
    """When they are imported, they send their own logs to stderr, which can quote a page."""
    url, _ = vllm
    monkeypatch.setattr("ocrd_v2.paddle_engine._check_packages", lambda: None)
    monkeypatch.setattr("ocrd_v2.paddle_engine._verify_model", lambda root, name, digest: root)
    own_output = io.StringIO()
    libraries = [logging.getLogger(name) for name in ("paddleocr", "paddlex")]
    for library in libraries:
        monkeypatch.setattr(library, "propagate", False)
        monkeypatch.setattr(library, "handlers", [logging.StreamHandler(own_output)])

    def pipeline(**options) -> None:
        for library in libraries:
            library.warning("read %s", "Monsieur Dupont")
        raise RuntimeError("no such model")

    install_paddleocr(monkeypatch, pipeline)

    with pytest.raises(EngineUnavailableError, match="cannot initialize"):
        PaddleOCREngine(server_url=url).parse(EngineRequest(pages=()))

    assert own_output.getvalue() == ""
    assert {entry["logger"] for entry in entries(log_lines)} >= {"paddleocr", "paddlex"}
    assert "Dupont" not in "".join(log_lines)


# --- export and real processes --------------------------------------------------------


class GrpcCollector:
    """An OTLP/gRPC collector that keeps what it receives."""

    def __init__(self) -> None:
        import grpc

        self.received: dict[str, list[bytes]] = {"/v1/traces": [], "/v1/logs": []}
        paths = {
            "/opentelemetry.proto.collector.trace.v1.TraceService/Export": "/v1/traces",
            "/opentelemetry.proto.collector.logs.v1.LogsService/Export": "/v1/logs",
        }
        collector = self

        class Handler(grpc.GenericRpcHandler):
            def service(self, call):
                def export(request, context):
                    collector.received[paths[call.method]].append(request)
                    return b""

                return grpc.unary_unary_rpc_method_handler(export)

        self.server = grpc.server(ThreadPoolExecutor(2))
        self.server.add_generic_rpc_handlers([Handler()])
        self.endpoint = f"http://127.0.0.1:{self.server.add_insecure_port('127.0.0.1:0')}"
        self.server.start()

    def close(self) -> None:
        self.server.stop(None)


TRACED_PROCESS = """
import logging
from ocrd_v2.telemetry.names import Span
from ocrd_v2.telemetry.setup import telemetry
from ocrd_v2.telemetry.tracing import span

with telemetry("ocrd-worker"):
    with span(Span.JOB_SUBMIT):
        logging.getLogger("ocrd_v2.test").warning("secret whsec_%s", "A" * 40)
"""


@pytest.mark.skipif(os.name != "posix", reason="Windows cannot send SIGTERM")
def test_the_api_exports_its_last_spans_before_sigterm_ends_it(database_url, storage_dir):
    """uvicorn raises the signal again after its shutdown, which would skip the export."""
    collector, port = Collector(), free_port()
    environ = os.environ | {
        "OCRD_DATABASE_URL": database_url,
        "OCRD_REDIS_URL": "redis://127.0.0.1:1/0",
        "OCRD_STORAGE_DIR": str(storage_dir),
        "OTEL_EXPORTER_OTLP_ENDPOINT": collector.endpoint,
        "OTEL_BSP_SCHEDULE_DELAY": "600000",  # nothing is sent before the shutdown
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "ocrd_v2", "serve", "--port", str(port)],
        env=environ, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                assert fetch(f"http://127.0.0.1:{port}/v1/jobs")[0] == 401
                break
            except OSError:
                assert time.monotonic() < deadline and process.poll() is None
                time.sleep(0.1)
        process.terminate()
        status = process.wait(30)
    finally:
        process.kill()
        collector.close()

    assert status == 0
    assert b"GET /v1/jobs" in b"".join(collector.received["/v1/traces"])
    assert b"answered with 401" in b"".join(collector.received["/v1/logs"])


@pytest.mark.parametrize("protocol", [None, "http/protobuf", "grpc"])
def test_spans_and_logs_are_exported_over_otlp(protocol):
    from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    collector = GrpcCollector() if protocol == "grpc" else Collector()
    environ = os.environ | {
        "OTEL_EXPORTER_OTLP_ENDPOINT": collector.endpoint,
        "OCRD_ENVIRONMENT": "staging",
    }
    if protocol is not None:
        environ["OTEL_EXPORTER_OTLP_PROTOCOL"] = protocol
    try:
        result = subprocess.run(
            [sys.executable, "-c", TRACED_PROCESS], env=environ, capture_output=True, text=True
        )
    finally:
        collector.close()

    assert result.returncode == 0, result.stderr
    (line,) = result.stderr.splitlines()
    (sent,) = collector.received["/v1/traces"]
    (exported,) = ExportTraceServiceRequest.FromString(sent).resource_spans
    resource = {item.key: item.value.string_value for item in exported.resource.attributes}
    assert resource["service.name"] == "ocrd-worker"
    assert resource["deployment.environment.name"] == "staging"
    (span,) = exported.scope_spans[0].spans
    assert span.name == Span.JOB_SUBMIT
    assert span.trace_id.hex() == json.loads(line)["trace_id"]
    (sent,) = collector.received["/v1/logs"]
    (record,) = ExportLogsServiceRequest.FromString(sent).resource_logs[0].scope_logs[0].log_records
    assert record.trace_id == span.trace_id
    assert record.body.string_value.startswith("secret whsec_")
    assert b"AAAA" not in sent and "AAAA" not in line


STOPPED_PROCESS = """
import time
from ocrd_v2.telemetry import setup

setup._FLUSH_SECONDS = 1.5
with setup.telemetry("ocrd-worker"):
    exec({work!r})
    stopped = time.perf_counter()
print(time.perf_counter() - stopped)
"""


def test_a_collector_that_does_not_answer_holds_up_a_process_only_once():
    """Not once for its spans and once more for its logs."""
    work = TRACED_PROCESS.split("with telemetry", 1)[0] + (
        "with span(Span.JOB_SUBMIT): logging.getLogger('ocrd_v2.test').warning('last')"
    )
    with socket.socket() as silent:  # takes connections and never answers
        silent.bind(("127.0.0.1", 0))
        silent.listen()
        environ = os.environ | {
            "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{silent.getsockname()[1]}"
        }
        result = subprocess.run(
            [sys.executable, "-c", STOPPED_PROCESS.format(work=work)],
            env=environ, capture_output=True, text=True, timeout=60,
        )  # fmt: skip

    assert result.returncode == 0, result.stderr
    assert 1.4 < float(result.stdout) < 2.5


def test_an_unknown_otlp_protocol_is_a_configuration_error(worker_environ, monkeypatch, capsys):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4318")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "carrier-pigeon")

    assert main(["worker", "--role", "cpu", "--http-port", "0"]) == 1
    assert "OTEL_EXPORTER_OTLP_PROTOCOL" in logged_error(capsys)["message"]


def logged_error(capsys) -> dict:
    """The only thing that a command wrote: one JSON log line."""
    captured = capsys.readouterr()
    (line,) = captured.err.splitlines()
    assert captured.out == ""
    entry = json.loads(line)
    assert entry["level"] == "ERROR"
    return entry


@pytest.mark.parametrize(
    ("command", "service", "setting"),
    [
        (["serve"], "ocrd-api", "OCRD_DATABASE_URL"),
        (["worker", "--role", "cpu"], "ocrd-worker", "OCRD_DATABASE_URL"),
        (["web"], "ocrd-web", "OCRD_WEB_API_URL"),
        (["mcp"], "ocrd-mcp", "OCRD_MCP_API_URL"),
    ],
)
def test_a_service_that_cannot_start_logs_why(
    command, service, setting, worker_environ, signal_handlers, monkeypatch, capsys
):
    monkeypatch.delenv("OCRD_DATABASE_URL")

    assert main(command) == 1

    entry = logged_error(capsys)
    assert (entry["service"], entry["error_code"]) == (service, "configuration_error")
    assert setting in entry["message"]


def test_a_service_whose_database_is_down_logs_it_without_the_password(
    worker_environ, signal_handlers, monkeypatch, capsys
):
    pytest.importorskip("psycopg")
    url = f"postgresql+psycopg://ocrd:hunter2@127.0.0.1:{free_port()}/ocrd"
    monkeypatch.setenv("OCRD_DATABASE_URL", url)

    assert main(["serve"]) == 1

    entry = logged_error(capsys)
    assert "OperationalError" in entry["exception"]
    assert "hunter2" not in json.dumps(entry)


@pytest.mark.parametrize(
    ("setting", "url"),
    [
        ("OCRD_REDIS_URL", "redis://:hunter/two@redis:6379/0"),
        ("OCRD_REDIS_URL", "redis://:hunter#two@redis:6379/0"),
        ("OCRD_REDIS_URL", "redis://:hunter?two@redis:6379/0"),
        ("OCRD_REDIS_URL", "redis://:12/hunter@redis:6379/0"),
        ("OCRD_REDIS_URL", "redis://:12?hunter@redis:6379/0"),
        ("OCRD_REDIS_URL", "redis://hunter/two:pw@redis:6379/0"),
        ("OCRD_REDIS_URL", "unix://:two/hunter@/run/redis.sock"),
        ("OCRD_DATABASE_URL", "postgresql+psycopg://ocrd:two@hunter@127.0.0.1:1/ocrd"),
        ("OCRD_DATABASE_URL", "postgresql+psycopg://ocrd:two@hunter/x@127.0.0.1:1/ocrd"),
        ("OCRD_DATABASE_URL", "postgresql+psycopg://ocrd:two@hunter?x@127.0.0.1:1/ocrd"),
        ("OCRD_DATABASE_URL", "postgresql+psycopg://ocrd:two@x:hunter@127.0.0.1:1/ocrd"),
        ("OCRD_DATABASE_URL", "postgresql+psycopg://ocrd:two@127.0.0.1:hunter/ocrd"),
    ],
)
def test_a_password_that_is_not_percent_encoded_is_explained_without_showing_it(
    setting, url, worker_environ, signal_handlers, monkeypatch, capsys
):
    """A parser takes part of it for the host or the port, which errors then quote."""
    monkeypatch.setattr("ocrd_v2.worker.Worker.run", lambda self: None)
    monkeypatch.setenv(setting, url)

    assert main(["worker", "--role", "cpu", "--http-port", "0"]) == 1

    entry = logged_error(capsys)
    assert entry["error_code"] == "configuration_error"
    assert setting in entry["message"] and "ercent-encode" in entry["message"]
    assert "hunter" not in json.dumps(entry)


def test_headers_for_the_collector_that_cannot_be_read_are_not_logged(monkeypatch, capsys):
    """They hold its credentials, and OpenTelemetry quotes what it cannot read."""
    environ = {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:1"}
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "api-key: hunter2")

    with telemetry("ocrd-test", environ):
        pass

    logged = capsys.readouterr().err
    assert "opentelemetry.util.re" in logged
    assert "hunter2" not in logged


def test_the_serve_command_logs_only_json(database_url, storage_dir, tmp_path):
    """Including uvicorn's own lines, and without its access log, which has addresses and queries."""
    port = free_port()
    environ = os.environ | {
        "OCRD_DATABASE_URL": database_url,
        "OCRD_REDIS_URL": "redis://127.0.0.1:1/0",
        "OCRD_STORAGE_DIR": str(storage_dir),
    }
    errors = tmp_path / "stderr"  # a pipe that nobody reads would fill up
    with errors.open("wb") as stderr:
        process = subprocess.Popen(
            [sys.executable, "-m", "ocrd_v2", "serve", "--port", str(port)],
            env=environ, stdout=subprocess.PIPE, stderr=stderr, text=True,
        )  # fmt: skip
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                assert fetch(f"{base}/healthz")[0] == 200
                break
            except OSError:
                assert time.monotonic() < deadline and process.poll() is None
                time.sleep(0.1)
        assert fetch(f"{base}/v1/jobs?cursor=private")[0] == 401
        status, _, body = fetch(f"{base}/readyz")
        assert status == 503
        assert json.loads(body)["dependencies"]["queue"] == {"status": "unavailable"}
    finally:
        process.terminate()
        stdout, _ = process.communicate(timeout=30)

    assert stdout == ""
    stderr = errors.read_text(encoding="utf-8")
    logged = [json.loads(line) for line in stderr.splitlines()]
    assert {entry["service"] for entry in logged} == {"ocrd-api"}
    assert any(entry["logger"].startswith("uvicorn") for entry in logged)
    (request,) = [entry for entry in logged if entry.get("route") == "/v1/jobs" and "status" in entry]
    assert (request["status"], request["error_code"]) == (401, "invalid_api_key")
    assert "private" not in stderr and "127.0.0.1:5" not in json.dumps(request)


def test_claims_carry_what_telemetry_needs(client, app_headers, database_url, queue, spans):
    job_id = start_job(client, app_headers)
    database = open_database(database_url)
    try:
        claim = JobClaims(database, queue).claim(job_id, Stage.INGEST)
    finally:
        database.dispose()

    assert claim is not None
    assert claim.key_prefix == app_headers["Authorization"].split("_")[1]
    assert re.fullmatch("00-[0-9a-f]{32}-[0-9a-f]{16}-0[13]", claim.traceparent or "")
