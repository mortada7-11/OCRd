"""HTTP contract tests for parsing jobs: submit, run the workers, poll, download."""

import hashlib
import io
import json
import signal
import threading
import time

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
from engine_spies import RecordingEngine, WatchingEngine
from fastapi.testclient import TestClient
from PIL import Image
from verapdf import assert_verapdf_accepts, needs_verapdf

from ocrd_v2 import (
    EngineContractError,
    EngineUnavailableError,
    FixtureEngine,
    IngestLimits,
    canonical_to_json,
    canonical_to_markdown,
    canonical_to_reflowed_pdf,
    canonical_to_searchable_pdf,
    canonical_to_txt,
    parse_bytes_with_pages,
    pdfa_2b_problems,
    validate_canonical_document,
)
from ocrd_v2.api import create_app
from ocrd_v2.artifacts import ArtifactKind
from ocrd_v2.cli import main
from ocrd_v2.job_queue import Stage
from ocrd_v2.storage import LocalStorage
from ocrd_v2.worker import CPU_STAGES, GPU_STAGES

EVERY_OUTPUT = ["txt", "markdown", "json", "pdf_searchable", "pdf_reflowed", "figures"]


def wait_until_finished(client, headers, job_id: str, timeout: float = 30) -> dict:
    """Poll the job as a client would. Returns it unfinished once ``timeout`` has passed."""
    deadline = time.monotonic() + timeout
    while (job := get_job(client, headers, job_id))["finished_at"] is None:
        if time.monotonic() > deadline:
            break
        time.sleep(0.05)
    return job


def list_artifacts(client, headers, job_id: str) -> list[dict]:
    response = client.get(f"/v1/jobs/{job_id}/artifacts", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["artifacts"]


def download(client, headers, job_id: str, artifact_id: str):
    return client.get(f"/v1/jobs/{job_id}/artifacts/{artifact_id}/content", headers=headers)


def contents(client, headers, job_id: str) -> dict[str, bytes]:
    """Every artifact of a job, by file name."""
    return {
        artifact["filename"]: download(client, headers, job_id, artifact["id"]).content
        for artifact in list_artifacts(client, headers, job_id)
    }


def test_a_submitted_document_is_parsed_into_a_downloadable_artifact(
    client, app_headers, new_worker
):
    source_id = upload_source(client, app_headers, png())

    submitted = submit(client, app_headers, source_id, ["txt"])

    assert submitted.status_code == 202
    job = submitted.json()
    assert job["id"].startswith("job_")
    assert submitted.headers["location"] == f"/v1/jobs/{job['id']}"
    assert job["status"] == "queued"
    assert job["source_id"] == source_id
    assert job["outputs"] == ["txt"]
    assert get_job(client, app_headers, job["id"]) == job
    assert list_artifacts(client, app_headers, job["id"]) == []

    new_worker().run_pending()

    finished = get_job(client, app_headers, job["id"])
    assert finished["status"] == "completed"
    assert finished["progress"] == {"pages_total": 1, "pages_done": 1}
    assert finished["error"] is None
    assert finished["finished_at"] >= finished["started_at"] >= finished["created_at"]
    (artifact,) = list_artifacts(client, app_headers, job["id"])
    response = download(client, app_headers, job["id"], artifact["id"])
    assert response.status_code == 200
    assert "Ceci est un document de test" in response.text
    assert artifact["kind"] == "txt"
    assert artifact["size_bytes"] == len(response.content)
    assert artifact["sha256"] == hashlib.sha256(response.content).hexdigest()
    assert artifact["content_type"] == response.headers["content-type"] == "text/plain; charset=utf-8"
    assert artifact["created_at"]
    assert response.headers["content-disposition"] == 'attachment; filename="document.txt"'
    assert response.headers["x-content-type-options"] == "nosniff"


def stored(storage_dir) -> set[str]:
    """The kind of every stored object, i.e. its key without the ID."""
    return {
        path.relative_to(storage_dir).parent.as_posix()
        for path in storage_dir.rglob("*")
        if path.is_file()
    }


@pytest.mark.parametrize(
    ("outputs", "files"),
    [
        (["txt"], ["document.txt"]),
        (["json", "markdown", "json"], ["document.md", "document.json"]),
        (["pdf_searchable"], ["document.searchable.pdf"]),
        (["pdf_reflowed", "figures"], ["document.reflowed.pdf", "page-001-figure-01.png"]),
    ],
)
def test_only_the_requested_outputs_are_stored(
    client, app_headers, new_worker, storage_dir, outputs, files
):
    job_id = start_job(client, app_headers, outputs=outputs)

    new_worker().run_pending()

    artifacts = list_artifacts(client, app_headers, job_id)
    assert [artifact["filename"] for artifact in artifacts] == files
    assert {artifact["kind"] for artifact in artifacts} == set(outputs)
    assert get_job(client, app_headers, job_id)["outputs"] == [
        kind for kind in EVERY_OUTPUT if kind in outputs
    ]
    assert stored(storage_dir) == {"documents/source"} | {f"artifacts/{kind}" for kind in outputs}


def test_artifacts_match_what_the_library_produces(client, app_headers, new_worker):
    """The stages hand over everything: a JPEG scan is embedded without being re-encoded."""
    buffer = io.BytesIO()
    scan((600, 800)).save(buffer, format="JPEG", dpi=(150, 150))
    job_id = start_job(client, app_headers, buffer.getvalue(), EVERY_OUTPUT)
    parsed = parse_bytes_with_pages(buffer.getvalue(), name="scan.png")

    new_worker().run_pending()

    files = contents(client, app_headers, job_id)
    markdown = canonical_to_markdown(parsed.document, page_images=parsed.page_images)
    assert files == {
        "document.txt": canonical_to_txt(parsed.document).encode(),
        "document.md": markdown.markdown.encode(),
        "document.json": canonical_to_json(parsed.document).encode(),
        "document.searchable.pdf": canonical_to_searchable_pdf(
            parsed.document, page_images=parsed.page_images
        ),
        "document.reflowed.pdf": canonical_to_reflowed_pdf(
            parsed.document, page_images=parsed.page_images
        ),
        "page-001-figure-01.png": markdown.assets[0].content,
    }
    validate_canonical_document(json.loads(files["document.json"]))
    assert b"DCTDecode" in files["document.searchable.pdf"]


def test_markdown_links_to_figures_only_when_they_are_requested(client, app_headers, new_worker):
    with_figures = start_job(client, app_headers, outputs=["markdown", "figures"])
    without = start_job(client, app_headers, outputs=["markdown"])

    new_worker().run_pending()

    linked = contents(client, app_headers, with_figures)["document.md"].decode()
    assert "](figures/page-001-figure-01.png)" in linked
    unlinked = contents(client, app_headers, without)["document.md"].decode()
    assert "figures/" not in unlinked
    assert "_[Figure: " in unlinked


def test_language_hints_reach_the_engine(client, app_headers, new_worker):
    job_id = start_job(
        client, app_headers, outputs=["json"], language_hints=["ara", "fra", "ara"]
    )

    new_worker().run_pending()

    assert get_job(client, app_headers, job_id)["language_hints"] == ["ara", "fra"]
    document = json.loads(contents(client, app_headers, job_id)["document.json"])
    assert document["engine"]["config"]["language_hints"] == ["ara", "fra"]


def test_the_searchable_pdf_is_pdfa_2b_when_the_job_asks_for_it(client, app_headers, new_worker):
    source_id = upload_source(client, app_headers, tiff(scan(), scan()))
    submitted = submit(client, app_headers, source_id, ["pdf_searchable"], pdfa=True).json()

    new_worker().run_pending()

    assert submitted["pdfa"] is True
    job = get_job(client, app_headers, submitted["id"])
    assert (job["status"], job["pdfa"]) == ("completed", True)
    pdf_bytes = contents(client, app_headers, job["id"])["document.searchable.pdf"]
    assert pdfa_2b_problems(pdf_bytes) == []


@needs_verapdf
def test_verapdf_accepts_the_pdfa_a_job_produces(client, app_headers, new_worker, tmp_path):
    job_id = start_job(client, app_headers, outputs=["pdf_searchable"], pdfa=True)

    new_worker().run_pending()

    pdf_bytes = contents(client, app_headers, job_id)["document.searchable.pdf"]
    assert_verapdf_accepts(pdf_bytes, tmp_path / "searchable.pdf")


@pytest.mark.parametrize("options", [{}, {"pdfa": False}], ids=["omitted", "false"])
def test_the_searchable_pdf_is_a_plain_pdf_otherwise(client, app_headers, new_worker, options):
    job_id = start_job(client, app_headers, outputs=["pdf_searchable"], **options)
    parsed = parse_bytes_with_pages(png(), name="scan.png")

    new_worker().run_pending()

    assert get_job(client, app_headers, job_id)["pdfa"] is False
    assert contents(client, app_headers, job_id) == {
        "document.searchable.pdf": canonical_to_searchable_pdf(
            parsed.document, page_images=parsed.page_images
        )
    }


@pytest.mark.parametrize(
    "change",
    [
        {"outputs": []},
        {"outputs": ["docx"]},
        {"outputs": None},
        {"source_id": None},
        {"language_hints": ["not a language"]},
        {"language_hints": ["fra"] * 11},
    ],
    ids=["no-outputs", "unknown-output", "null-outputs", "no-source", "bad-hint", "many-hints"],
)
def test_an_invalid_submission_is_refused(client, app_headers, change):
    body = {"source_id": upload_source(client, app_headers, png()), "outputs": ["txt"]} | change

    response = client.post("/v1/jobs", json=body, headers=app_headers)

    assert error_of(response, 422)["code"] == "invalid_request"
    assert client.get("/v1/jobs", headers=app_headers).json()["jobs"] == []


def test_pdfa_without_the_searchable_pdf_is_refused(client, app_headers):
    source_id = upload_source(client, app_headers, png())

    response = submit(client, app_headers, source_id, ["txt", "pdf_reflowed"], pdfa=True)

    error = error_of(response, 422)
    assert error["code"] == "invalid_request"
    (detail,) = error["details"]
    assert detail["loc"] == ["body", "pdfa"]
    assert "`pdfa`" in detail["message"] and "`pdf_searchable`" in detail["message"]
    assert "`outputs`" in detail["message"]
    assert client.get("/v1/jobs", headers=app_headers).json()["jobs"] == []


def test_the_job_service_refuses_pdfa_without_the_searchable_pdf_too(client, app_headers):
    """For callers that do not go through HTTP."""
    source_id = upload_source(client, app_headers, png())
    key = client.app.state.key_store.authenticate(BOOTSTRAP)

    with pytest.raises(ValueError, match="add `pdf_searchable` to `outputs`"):
        client.app.state.jobs.submit(
            key, source_id=source_id, outputs=[ArtifactKind.TXT], pdfa=True
        )

    assert client.get("/v1/jobs", headers=bearer(BOOTSTRAP)).json()["jobs"] == []


# --- ownership and scopes -------------------------------------------------------


def test_another_keys_job_does_not_exist_except_for_admins(client, app_headers, new_worker):
    job_id = start_job(client, app_headers)
    new_worker().run_pending()
    (artifact,) = list_artifacts(client, app_headers, job_id)
    other = bearer(create_key(client, "other-app", ["parse", "read"])["token"])
    own_job = start_job(client, other)
    urls = [
        f"/v1/jobs/{job_id}",
        f"/v1/jobs/{job_id}/artifacts",
        f"/v1/jobs/{job_id}/artifacts/{artifact['id']}/content",
    ]

    for url in urls:
        assert error_of(client.get(url, headers=other), 404)["code"] == "job_not_found"
        assert client.get(url, headers=bearer(BOOTSTRAP)).status_code == 200
    # An artifact is only reachable through its own job.
    stolen = download(client, other, own_job, artifact["id"])
    assert error_of(stolen, 404)["code"] == "artifact_not_found"

    def listed(headers) -> list[str]:
        return [job["id"] for job in client.get("/v1/jobs", headers=headers).json()["jobs"]]

    assert listed(app_headers) == [job_id]
    assert listed(other) == [own_job]
    assert listed(bearer(BOOTSTRAP)) == [own_job, job_id]


def test_only_the_uploader_and_admins_can_submit_a_source(client, app_headers):
    source_id = upload_source(client, app_headers, png())
    other = bearer(create_key(client, "other-app", ["parse", "read"])["token"])

    assert error_of(submit(client, other, source_id), 404)["code"] == "source_not_found"

    submitted = submit(client, bearer(BOOTSTRAP), source_id)
    assert submitted.status_code == 202
    # The job belongs to the key that submitted it, not to the uploader.
    response = client.get(f"/v1/jobs/{submitted.json()['id']}", headers=app_headers)
    assert error_of(response, 404)["code"] == "job_not_found"


def test_unknown_ids_are_not_found(client, app_headers, new_worker):
    for source_id in ["src_missing", "src_" + "0" * 32, "src_\0"]:  # PostgreSQL rejects NUL
        error = error_of(submit(client, app_headers, source_id), 404)
        assert error["code"] == "source_not_found"
    for job_id in ["job_missing", "job_" + "0" * 32, "job_%00"]:
        for path in ["", "/artifacts", "/artifacts/art_x/content"]:
            response = client.get(f"/v1/jobs/{job_id}{path}", headers=app_headers)
            assert error_of(response, 404)["code"] == "job_not_found"
    job_id = start_job(client, app_headers)
    new_worker().run_pending()
    missing = download(client, app_headers, job_id, "art_%00")
    assert error_of(missing, 404)["code"] == "artifact_not_found"


def test_submitting_needs_parse_and_reading_needs_read(client, app_headers):
    source_id = upload_source(client, app_headers, png())
    job_id = submit(client, app_headers, source_id).json()["id"]
    reader = bearer(create_key(client, "reader", ["read", "delete"])["token"])
    writer = bearer(create_key(client, "writer", ["parse"])["token"])
    reads = ["", f"/{job_id}", f"/{job_id}/artifacts", f"/{job_id}/artifacts/art_x/content"]

    assert error_of(submit(client, reader, source_id), 403)["code"] == "insufficient_scope"
    assert error_of(submit(client, {}, source_id), 401)["code"] == "invalid_api_key"
    for path in reads:
        response = client.get(f"/v1/jobs{path}", headers=writer)
        assert error_of(response, 403)["code"] == "insufficient_scope"
        response = client.get(f"/v1/jobs{path}")
        assert error_of(response, 401)["code"] == "invalid_api_key"


def test_jobs_are_listed_in_pages_newest_first(client, app_headers):
    source_id = upload_source(client, app_headers, png())
    submitted = [submit(client, app_headers, source_id).json()["id"] for _ in range(5)]

    listed, params = [], {"limit": 2}
    for size in (2, 2, 1):
        page = client.get("/v1/jobs", params=params, headers=app_headers).json()
        assert len(page["jobs"]) == size
        listed += [job["id"] for job in page["jobs"]]
        params["cursor"] = page["next_cursor"]

    assert listed == submitted[::-1]
    assert page["next_cursor"] is None
    for bad in [{"cursor": "x"}, {"limit": 0}, {"limit": 101}]:
        response = client.get("/v1/jobs", params=bad, headers=app_headers)
        assert error_of(response, 422)["code"] == "invalid_request"


# --- stages, progress and worker roles --------------------------------------------


def test_progress_is_visible_page_by_page(client, app_headers, new_worker):
    job_id = start_job(client, app_headers, tiff(scan(), scan(), scan()))
    seen = []

    def watch(index: int) -> None:
        job = get_job(client, app_headers, job_id)
        seen.append((job["status"], job["stage"], job["progress"]["pages_done"]))
        assert job["progress"]["pages_total"] == 3

    assert get_job(client, app_headers, job_id)["progress"] == {"pages_total": None, "pages_done": 0}
    new_worker(engine=WatchingEngine(watch)).run_pending()

    assert seen == [("running", "parse", 0), ("running", "parse", 1), ("running", "parse", 2)]
    assert get_job(client, app_headers, job_id)["progress"] == {"pages_total": 3, "pages_done": 3}


def test_each_worker_role_runs_only_its_own_stages(client, app_headers, new_worker):
    job_id = start_job(client, app_headers)
    cpu, gpu = new_worker(CPU_STAGES), new_worker(GPU_STAGES)

    def where() -> tuple[str, str]:
        job = get_job(client, app_headers, job_id)
        return job["status"], job["stage"]

    gpu.run_pending()
    assert where() == ("queued", "ingest")
    cpu.run_pending()
    assert where() == ("running", "parse")
    assert list_artifacts(client, app_headers, job_id) == []
    gpu.run_pending()
    assert where() == ("running", "export")
    cpu.run_pending()
    assert where() == ("completed", "export")


def test_jobs_run_in_the_order_they_were_submitted(client, app_headers, new_worker):
    jobs = [start_job(client, app_headers) for _ in range(3)]
    parsed_before_each = []

    def note(index: int) -> None:
        done = [id for id in jobs if get_job(client, app_headers, id)["stage"] == "export"]
        parsed_before_each.append(done)

    new_worker(CPU_STAGES).run_pending()
    new_worker(GPU_STAGES, engine=WatchingEngine(note)).run_pending()

    started = [get_job(client, app_headers, id)["started_at"] for id in jobs]
    assert started == sorted(started)
    assert parsed_before_each == [[], jobs[:1], jobs[:2]]


def test_a_running_worker_picks_up_jobs_until_it_is_stopped(client, app_headers, new_worker):
    worker = new_worker()
    thread = threading.Thread(target=worker.run)
    thread.start()
    try:
        job = wait_until_finished(client, app_headers, start_job(client, app_headers))
    finally:
        worker.stop()
        thread.join(timeout=30)
    assert not thread.is_alive()
    assert job["status"] == "completed"


# --- documents that fail, wholly or in part ------------------------------------------


def encrypted_pdf() -> bytes:
    buffer = io.BytesIO()
    with pikepdf.new() as pdf:
        pdf.add_blank_page()
        pdf.save(buffer, encryption=pikepdf.Encryption(owner="owner", user="secret"))
    return buffer.getvalue()


@pytest.mark.parametrize(
    ("content", "code", "message"),
    [
        (encrypted_pdf(), "encrypted_input", "remove the password"),
        (b"%PDF-1.7 truncated", "invalid_input", "corrupt or truncated"),
        (png()[:-60], "invalid_input", "could not decode image/png"),
        (tiff(scan(), scan(), scan()), "too_many_pages", "more than 2 TIFF frames"),
    ],
    ids=["password-protected-pdf", "damaged-pdf", "damaged-image", "too-many-pages"],
)
def test_an_unreadable_source_fails_its_job_with_the_parsers_error(
    client, app_headers, new_worker, storage_dir, content, code, message
):
    job_id = start_job(client, app_headers, content)

    new_worker(limits=IngestLimits(max_pages=2)).run_pending()

    job = get_job(client, app_headers, job_id)
    assert job["status"] == "failed"
    assert job["stage"] == "ingest"
    assert job["error"]["code"] == code
    assert message in job["error"]["message"]
    assert job["finished_at"]
    assert list_artifacts(client, app_headers, job_id) == []
    assert stored(storage_dir) == {"documents/source"}


ENGINE_UNAVAILABLE = {
    "code": "engine_unavailable",
    "message": "The OCR engine is unavailable or failed."
    " Contact the operator if this keeps happening.",
}


class FailsOnPages:
    """Engine that raises ``error`` on some page indices and reads the rest with the fixture."""

    def __init__(self, *pages: int, error: Exception) -> None:
        self.pages, self.error = pages, error
        self.fallback = FixtureEngine()

    def parse(self, request):
        if request.pages[0].index in self.pages:
            raise self.error
        return self.fallback.parse(request)


def test_a_failed_page_is_reported_and_the_others_are_kept(client, app_headers, new_worker):
    blank = Image.new("RGB", (300, 400), "white")
    job_id = start_job(client, app_headers, tiff(scan(), scan(), blank), ["txt", "json"])
    engine = FailsOnPages(1, error=EngineUnavailableError("inference failed for page 1"))

    new_worker(engine=engine).run_pending()

    job = get_job(client, app_headers, job_id)
    assert job["status"] == "partially_completed"
    assert job["error"] is None
    assert job["failed_outputs"] == []
    assert job["page_reports"] == [
        {
            "page": 2,
            "warnings": ["OCR parse failed (EngineUnavailableError)"],
            "error": ENGINE_UNAVAILABLE,
        },
        {"page": 3, "warnings": ["Blank page"], "error": None},
    ]
    files = contents(client, app_headers, job_id)
    assert files["document.txt"].decode().count("Rapport de démonstration") == 1
    assert len(json.loads(files["document.json"])["pages"]) == 3


def test_a_blank_page_is_reported_but_is_not_a_failure(client, app_headers, new_worker):
    job_id = start_job(client, app_headers, png(Image.new("RGB", (300, 400), "white")))

    new_worker().run_pending()

    job = get_job(client, app_headers, job_id)
    assert job["status"] == "completed"
    assert job["page_reports"] == [{"page": 1, "warnings": ["Blank page"], "error": None}]


def test_document_warnings_are_reported(client, app_headers, new_worker):
    source_id = upload_source(client, app_headers, png(), filename="scan.pdf")
    job_id = submit(client, app_headers, source_id).json()["id"]

    new_worker().run_pending()

    (warning,) = get_job(client, app_headers, job_id)["warnings"]
    assert "extension .pdf suggests application/pdf but content is image/png" in warning


def test_a_job_fails_when_no_page_can_be_read(client, app_headers, new_worker, storage_dir):
    job_id = start_job(client, app_headers, tiff(scan(), scan()))
    first = FailsOnPages(0, error=EngineUnavailableError("no such file: /srv/models/x"))
    first.fallback = FailsOnPages(1, error=EngineContractError("input_value=..."))

    new_worker(engine=first).run_pending()

    job = get_job(client, app_headers, job_id)
    assert (job["status"], job["stage"]) == ("failed", "parse")
    assert job["error"] == ENGINE_UNAVAILABLE  # the operator's message stays in the log
    codes = [(report["page"], report["error"]["code"]) for report in job["page_reports"]]
    assert codes == [(1, "engine_unavailable"), (2, "engine_contract_violation")]
    assert "/srv/models" not in json.dumps(job) and "input_value" not in json.dumps(job)
    assert stored(storage_dir) == {"documents/source"}


THIN = (300, 10)
"""A scan 2.4 pt high at the default 300 dpi: too small to be a PDF page."""


def test_an_output_that_fails_does_not_discard_the_others(client, app_headers, new_worker):
    job_id = start_job(client, app_headers, png(scan(THIN)), ["txt", "pdf_searchable"])

    new_worker().run_pending()

    job = get_job(client, app_headers, job_id)
    assert job["status"] == "partially_completed"
    (failed,) = job["failed_outputs"]
    assert failed["output"] == "pdf_searchable"
    assert failed["error"]["code"] == "export_failed"
    assert list(contents(client, app_headers, job_id)) == ["document.txt"]


def test_a_pdf_that_does_not_conform_to_pdfa_is_not_published(
    client, app_headers, new_worker, storage_dir, monkeypatch
):
    # No upload is known to make the export non-conforming, so the checker reports a problem.
    monkeypatch.setattr(
        "ocrd_v2.searchable_pdf.pdfa_2b_problems", lambda pdf_bytes: ["trailer has no /ID"]
    )
    job_id = start_job(client, app_headers, outputs=["txt", "pdf_searchable"], pdfa=True)

    new_worker().run_pending()

    job = get_job(client, app_headers, job_id)
    assert job["status"] == "partially_completed"
    (failed,) = job["failed_outputs"]
    assert (failed["output"], failed["error"]["code"]) == ("pdf_searchable", "export_failed")
    assert "trailer has no /ID" in failed["error"]["message"]
    assert list(contents(client, app_headers, job_id)) == ["document.txt"]
    assert stored(storage_dir) == {"documents/source", "artifacts/txt"}


@pytest.mark.parametrize("outputs", [["pdf_searchable"], ["pdf_searchable", "figures"]])
def test_a_job_that_produces_nothing_fails(client, app_headers, new_worker, storage_dir, outputs):
    """The page is blank, so exporting its figures succeeds without producing a file."""
    job_id = start_job(client, app_headers, png(Image.new("RGB", THIN, "white")), outputs)

    new_worker().run_pending()

    job = get_job(client, app_headers, job_id)
    assert (job["status"], job["error"]["code"]) == ("failed", "export_failed")
    assert [failed["output"] for failed in job["failed_outputs"]] == ["pdf_searchable"]
    assert stored(storage_dir) == {"documents/source"}


# --- service faults: crashes, outages, lost queue entries ----------------------------


class Crash(BaseException):
    """Stands in for the worker process dying: nothing in the worker may catch it."""


def fail_times(count: int, error: BaseException) -> WatchingEngine:
    """An engine that raises ``error`` the first ``count`` times it is called."""
    remaining = [error] * count

    def on_page(index: int) -> None:
        if remaining:
            raise remaining.pop()

    return WatchingEngine(on_page)


def test_a_job_whose_worker_died_is_finished_by_another(client, app_headers, new_worker, clock):
    job_id = start_job(client, app_headers)
    with pytest.raises(Crash):
        new_worker(engine=fail_times(1, Crash())).run_pending()

    new_worker().run_pending()
    assert get_job(client, app_headers, job_id)["status"] == "running"  # still claimed

    clock.advance(seconds=61)
    new_worker(CPU_STAGES).run_pending()
    new_worker().run_pending()
    assert get_job(client, app_headers, job_id)["status"] == "completed"


def test_progress_never_goes_back(client, app_headers, new_worker, clock):
    """This engine does not say its version, so the second attempt reads every page again."""
    job_id = start_job(client, app_headers, tiff(scan(), scan(), scan()))
    with pytest.raises(Crash):
        new_worker(engine=FailsOnPages(2, error=Crash())).run_pending()
    assert get_job(client, app_headers, job_id)["progress"]["pages_done"] == 2
    clock.advance(seconds=61)
    seen = []

    def watch(index: int) -> None:
        seen.append(get_job(client, app_headers, job_id)["progress"]["pages_done"])

    new_worker(engine=WatchingEngine(watch)).run_pending()

    assert seen == [2, 2, 2]
    assert get_job(client, app_headers, job_id)["progress"]["pages_done"] == 3


def test_a_document_that_keeps_killing_workers_fails(client, app_headers, new_worker, clock):
    job_id = start_job(client, app_headers)
    engine = fail_times(99, Crash())
    for _ in range(3):
        with pytest.raises(Crash):
            new_worker(engine=engine).run_pending()
        clock.advance(seconds=61)

    new_worker(engine=engine).run_pending()

    job = get_job(client, app_headers, job_id)
    assert (job["status"], job["error"]["code"]) == ("failed", "internal_error")


def test_page_images_that_kill_the_worker_cost_only_the_outputs_that_need_them(
    client, app_headers, new_worker, clock, monkeypatch
):
    job_id = start_job(client, app_headers, outputs=["txt", "pdf_searchable"])

    def crash(bundle):
        raise Crash

    monkeypatch.setattr("ocrd_v2.page_bundle.PageBundle.page_images", crash)
    for _ in range(3):
        with pytest.raises(Crash):
            new_worker().run_pending()
        clock.advance(seconds=61)
    new_worker().run_pending()

    job = get_job(client, app_headers, job_id)
    assert job["status"] == "partially_completed"
    assert [failed["output"] for failed in job["failed_outputs"]] == ["pdf_searchable"]
    assert list(contents(client, app_headers, job_id)) == ["document.txt"]


def run_through_retries(new_worker, clock, **options) -> None:
    """Run a worker now and after each of the waits between attempts."""
    new_worker(**options).run_pending()
    for wait in (30, 300):
        clock.advance(seconds=wait)
        new_worker(**options).run_pending()


def test_an_unexpected_error_is_retried_after_a_wait(client, app_headers, new_worker, clock):
    job_id = start_job(client, app_headers)
    engine = fail_times(2, OSError("connection reset"))

    new_worker(engine=engine).run_pending()
    for wait in (30, 300):
        clock.advance(seconds=wait - 1)
        new_worker(engine=engine).run_pending()
        assert get_job(client, app_headers, job_id)["status"] == "running"
        clock.advance(seconds=2)
        new_worker(engine=engine).run_pending()
    assert get_job(client, app_headers, job_id)["status"] == "completed"


class UnreliableStorage(LocalStorage):
    """Local storage that refuses to read or write while ``down``."""

    down = False

    def put(self, key, content):
        if self.down:
            raise OSError("storage is down")
        super().put(key, content)

    def get(self, key):
        if self.down:
            raise OSError("storage is down")
        return super().get(key)


@pytest.mark.parametrize("stages", [[Stage.INGEST], [Stage.PARSE], [Stage.EXPORT]])
def test_a_job_outlasts_a_short_storage_outage(
    client, app_headers, new_worker, storage_dir, clock, stages
):
    job_id = start_job(client, app_headers)
    order = [Stage.INGEST, Stage.PARSE, Stage.EXPORT]
    for earlier in order[: order.index(stages[0])]:
        new_worker([earlier]).run_pending()
    storage = UnreliableStorage(storage_dir)

    storage.down = True
    new_worker(storage=storage).run_pending()
    clock.advance(seconds=31)
    new_worker(storage=storage).run_pending()
    storage.down = False
    clock.advance(seconds=301)
    new_worker(storage=storage).run_pending()

    assert get_job(client, app_headers, job_id)["status"] == "completed"


def test_an_unexpected_error_on_one_page_costs_only_that_page(
    client, app_headers, new_worker, clock
):
    job_id = start_job(client, app_headers, tiff(scan(), scan(), scan()))
    engine = FailsOnPages(1, error=KeyError("secret"))

    run_through_retries(new_worker, clock, engine=engine)

    job = get_job(client, app_headers, job_id)
    assert job["status"] == "partially_completed"
    (report,) = job["page_reports"]
    assert (report["page"], report["error"]["code"]) == (2, "internal_error")
    assert "secret" not in json.dumps(job)
    text = contents(client, app_headers, job_id)["document.txt"].decode()
    assert text.count("Rapport de démonstration") == 2


def test_a_persistent_unexpected_error_fails_the_job_without_details(
    client, app_headers, new_worker, clock
):
    job_id = start_job(client, app_headers)

    run_through_retries(new_worker, clock, engine=fail_times(99, KeyError("secret")))

    job = get_job(client, app_headers, job_id)
    assert (job["status"], job["error"]["code"]) == ("failed", "internal_error")
    assert "secret" not in json.dumps(job)


def test_an_export_that_keeps_killing_workers_costs_only_its_output(
    client, app_headers, new_worker, storage_dir, clock, monkeypatch
):
    job_id = start_job(client, app_headers, outputs=["txt", "pdf_searchable", "pdf_reflowed"])

    def crash(*args, **options):
        raise Crash

    monkeypatch.setattr("ocrd_v2.artifacts.canonical_to_searchable_pdf", crash)
    for _ in range(3):
        with pytest.raises(Crash):
            new_worker().run_pending()
        assert list_artifacts(client, app_headers, job_id) == []  # none until it has finished
        clock.advance(seconds=61)
    new_worker().run_pending()

    job = get_job(client, app_headers, job_id)
    assert job["status"] == "partially_completed"
    (failed,) = job["failed_outputs"]
    assert (failed["output"], failed["error"]["code"]) == ("pdf_searchable", "internal_error")
    files = contents(client, app_headers, job_id)
    assert list(files) == ["document.txt", "document.reflowed.pdf"]
    assert not any(kind.startswith("work/") for kind in stored(storage_dir))


def test_the_pdfa_option_survives_a_change_of_worker(
    client, app_headers, new_worker, clock, monkeypatch
):
    job_id = start_job(client, app_headers, outputs=["pdf_searchable"], pdfa=True)

    def crash(*args, **options):
        raise Crash

    with monkeypatch.context() as patched:
        patched.setattr("ocrd_v2.artifacts.canonical_to_searchable_pdf", crash)
        with pytest.raises(Crash):
            new_worker().run_pending()
    clock.advance(seconds=61)
    new_worker().run_pending()

    job = get_job(client, app_headers, job_id)
    assert (job["status"], job["pdfa"]) == ("completed", True)
    pdf_bytes = contents(client, app_headers, job_id)["document.searchable.pdf"]
    assert pdfa_2b_problems(pdf_bytes) == []


def test_a_source_missing_from_storage_does_not_reveal_its_key(
    client, app_headers, new_worker, storage_dir, clock
):
    job_id = start_job(client, app_headers)
    for path in (storage_dir / "documents" / "source").iterdir():
        path.unlink()

    run_through_retries(new_worker, clock)

    job = get_job(client, app_headers, job_id)
    assert job["error"]["code"] == "internal_error"
    assert "documents/source" not in json.dumps(job)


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


def test_a_replaced_worker_cannot_overwrite_the_document(
    client, app_headers, new_worker, storage_dir, clock
):
    """The slow worker read no text on page 2; its replacement did, and finished parsing first."""
    job_id = start_job(client, app_headers, tiff(scan(), scan()))
    new_worker(CPU_STAGES).run_pending()

    def overtake() -> None:
        clock.advance(seconds=61)
        new_worker(GPU_STAGES).run_pending()

    slow = HookedStorage(storage_dir, "work/document/", overtake)
    failing = FailsOnPages(1, error=EngineUnavailableError("slow"))
    new_worker(GPU_STAGES, storage=slow, engine=failing).run_pending()
    new_worker(CPU_STAGES).run_pending()

    assert slow.hook is None
    assert get_job(client, app_headers, job_id)["status"] == "completed"
    text = contents(client, app_headers, job_id)["document.txt"].decode()
    assert text.count("Rapport de démonstration") == 2


def test_a_worker_that_lost_its_claim_changes_nothing(client, app_headers, new_worker, clock):
    job_id = start_job(client, app_headers)
    finished = []

    def overtake(index: int) -> None:
        clock.advance(seconds=61)
        new_worker().run_pending()
        finished.append(get_job(client, app_headers, job_id))
        raise EngineUnavailableError("the slow worker's own result: a failure")

    new_worker(engine=WatchingEngine(overtake)).run_pending()

    assert [job["status"] for job in finished] == ["completed"]
    assert get_job(client, app_headers, job_id) == finished[0]
    assert len(list_artifacts(client, app_headers, job_id)) == 1


def test_a_stopped_worker_hands_its_job_back_at_once(client, app_headers, new_worker):
    job_id = start_job(client, app_headers, tiff(scan(), scan(), scan()))
    pages = []

    for _ in range(4):  # more often than a stage may fail

        def stop(index: int) -> None:
            pages.append(index)
            worker.stop()

        worker = new_worker(engine=WatchingEngine(stop))
        worker.run_pending()
        assert get_job(client, app_headers, job_id)["status"] == "running"

    assert pages == [0, 0, 0, 0]
    new_worker().run_pending()
    assert get_job(client, app_headers, job_id)["status"] == "completed"


def test_a_stage_that_is_running_is_not_started_twice(client, app_headers, new_worker, queue):
    job_id = start_job(client, app_headers)
    second = RecordingEngine()

    def queue_again(index: int) -> None:
        queue.push(Stage.PARSE, job_id)
        new_worker(engine=second).run_pending()

    new_worker(engine=WatchingEngine(queue_again)).run_pending()

    assert second.seen_pages == []
    assert get_job(client, app_headers, job_id)["status"] == "completed"


def test_a_stage_that_is_done_is_not_started_again(client, app_headers, new_worker, queue):
    job_id = start_job(client, app_headers)
    new_worker(CPU_STAGES).run_pending()
    new_worker(GPU_STAGES).run_pending()
    queue.push(Stage.INGEST, job_id)

    new_worker([Stage.INGEST]).run_pending()

    assert get_job(client, app_headers, job_id)["stage"] == "export"


def test_a_job_lost_by_the_queue_is_queued_again(
    client, app_headers, new_worker, redis_client, clock
):
    job_id = start_job(client, app_headers)
    redis_client.flushdb()

    clock.advance(seconds=31)
    new_worker().run_pending()

    assert get_job(client, app_headers, job_id)["status"] == "completed"


def test_a_job_submitted_while_the_queue_is_down_runs_later(settings, new_worker, clock):
    """``settings`` points the API at a Redis server that does not exist."""
    headers = bearer(BOOTSTRAP)
    with TestClient(create_app(settings)) as client:
        job_id = start_job(client, headers)
        assert get_job(client, headers, job_id)["status"] == "queued"

        clock.advance(seconds=31)
        new_worker().run_pending()

        assert get_job(client, headers, job_id)["status"] == "completed"


def test_a_job_that_waits_long_is_not_queued_twice(client, app_headers, new_worker, queue, clock):
    job_id = start_job(client, app_headers)
    clock.advance(hours=1)

    new_worker(GPU_STAGES).run_pending()
    new_worker(GPU_STAGES).run_pending()

    assert queue.pop([Stage.INGEST]) == (Stage.INGEST, job_id)
    assert queue.pop([Stage.INGEST]) is None


# --- operator interface and documentation --------------------------------------------


def test_the_gpu_role_and_its_engine_go_together(capsys):
    """No default engine: a worker must never serve fixture text by accident."""
    for arguments in (["--role", "gpu"], ["--role", "cpu", "--engine", "fixture"]):
        assert main(["worker", *arguments]) == 2
        assert "--engine" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("OCRD_DATABASE_URL", ""),
        ("OCRD_REDIS_URL", ""),
        ("OCRD_REDIS_URL", "http://not-redis"),
        ("OCRD_STORAGE_DIR", ""),
        ("OCRD_WEBHOOK_ALLOWED_NETWORKS", "10.0.0.0/8,everything"),
        ("OCRD_WEBHOOK_ALLOWED_NETWORKS", "10.1.0.0/8"),
    ],
)
def test_a_worker_refuses_to_start_without_valid_settings(
    worker_environ, monkeypatch, capsys, setting, value
):
    monkeypatch.setenv(setting, value)

    assert main(["worker", "--role", "cpu"]) == 1
    assert setting in capsys.readouterr().err


def test_the_worker_command_runs_jobs_until_it_is_interrupted(
    client, app_headers, worker_environ, signal_handlers, monkeypatch, queue
):
    monkeypatch.setattr("ocrd_v2.job_queue.RedisJobQueue.from_url", lambda url: queue)
    job_id = start_job(client, app_headers)
    finished = []

    def interrupt_when_finished() -> None:
        finished.append(wait_until_finished(client, app_headers, job_id))
        signal.raise_signal(signal.SIGINT)

    watcher = threading.Thread(target=interrupt_when_finished)
    watcher.start()
    arguments = ["--role", "cpu", "--role", "gpu", "--engine", "fixture", "--http-port", "0"]
    status = main(["worker", *arguments])
    watcher.join()

    assert status == 0
    assert finished[0]["status"] == "completed"


def test_openapi_documents_the_job_routes(client):
    paths = client.get("/openapi.json").json()["paths"]
    jobs, job = paths["/v1/jobs"], paths["/v1/jobs/{job_id}"]
    artifacts = paths["/v1/jobs/{job_id}/artifacts"]
    content = paths["/v1/jobs/{job_id}/artifacts/{artifact_id}/content"]
    operations = [
        (jobs["post"], "parse", ["source_not_found"]),
        (jobs["get"], "read", []),
        (job["get"], "read", ["job_not_found"]),
        (artifacts["get"], "read", ["job_not_found"]),
        (content["get"], "read", ["job_not_found", "artifact_not_found"]),
    ]

    for operation, scope, not_found in operations:
        assert operation["security"] == [{"ApiKey": [scope]}]
        assert f"`{scope}`" in operation["description"]
        assert {"401", "403", "422"} <= set(operation["responses"])
        for code in not_found:
            assert f"`{code}`" in operation["responses"]["404"]["description"]
    assert "202" in jobs["post"]["responses"]
    assert list(content["get"]["responses"]["200"]["content"]) == ["application/octet-stream"]


def test_openapi_documents_the_pdfa_option(client):
    schemas = client.get("/openapi.json").json()["components"]["schemas"]

    option = schemas["SubmitJob"]["properties"]["pdfa"]
    assert (option["type"], option["default"]) == ("boolean", False)
    assert "pdfa" not in schemas["SubmitJob"]["required"]
    for term in ("PDF/A-2b", "`pdf_searchable`", "`outputs`", "`export_failed`"):
        assert term in option["description"]
    assert "PDF/A-2b" in schemas["JobOut"]["properties"]["pdfa"]["description"]

def test_a_job_shows_the_file_name_of_its_source(client, app_headers):
    named = start_job(client, app_headers)
    unnamed = submit(client, app_headers, upload_source(client, app_headers, png(), None))

    assert get_job(client, app_headers, named)["filename"] == "scan.png"
    assert unnamed.json()["filename"] is None
    listed = client.get("/v1/jobs", headers=app_headers).json()["jobs"]
    assert [job["filename"] for job in listed] == [None, "scan.png"]
