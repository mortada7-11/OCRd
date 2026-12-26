"""Jobs whose engine or LibreOffice goes down while they run: they wait until it is back."""

import sys
import textwrap
import threading
import time
from collections import Counter
from pathlib import Path

import pytest
from api_helpers import (
    BOOTSTRAP,
    bearer,
    get_job,
    png,
    scan,
    start_job,
    submit,
    tiff,
    upload_source,
)
from engine_spies import GoesDown, stays_down

from ocrd_v2 import (
    EngineUnavailableError,
    FixtureEngine,
    OfficeConversionError,
    OfficeConversionTimeoutError,
    OfficeConverter,
)
from ocrd_v2.database import open_database
from ocrd_v2.job_queue import Stage
from ocrd_v2.job_records import jobs_table
from ocrd_v2.telemetry.health import Dependency, Readiness, Report
from ocrd_v2.worker import CPU_STAGES, GPU_STAGES

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "ingestion"


def test_an_engine_that_goes_down_costs_no_job(client, app_headers, new_worker, clock):
    engine = GoesDown(page=1)
    jobs = [start_job(client, app_headers, tiff(scan(), scan())) for _ in range(3)]
    worker = new_worker(engine=engine, readiness=engine.readiness)

    worker.run_pending()

    waiting = [get_job(client, app_headers, job_id) for job_id in jobs]
    assert [job["status"] for job in waiting] == ["running"] * 3
    assert [job["waiting_for"] for job in waiting] == ["engine", None, None]

    engine.restart()
    clock.advance(seconds=31)
    worker.run_pending()

    finished = [get_job(client, app_headers, job_id) for job_id in jobs]
    assert [job["status"] for job in finished] == ["completed"] * 3
    assert [job["waiting_for"] for job in finished] == [None] * 3
    assert [job["page_reports"] for job in finished] == [[]] * 3


SOFFICE = """
import sys
from pathlib import Path

BROKEN, PDF = Path({broken!r}), Path({pdf!r})
args = sys.argv[1:]
if BROKEN.read_text() == "at the next document" and "--version" not in args:
    BROKEN.write_text("yes")
if BROKEN.read_text() == "yes":
    sys.exit("bwrap: setting up uid map: Permission denied")
if "--version" in args:
    print("LibreOffice 24.2.7.2 420(Build:2)")
else:
    out = Path(args[args.index("--outdir") + 1])
    (out / (Path(args[-1]).stem + ".pdf")).write_bytes(PDF.read_bytes())
"""


@pytest.fixture
def broken(tmp_path):
    """A file that says whether the sandbox of :func:`converter` is broken."""
    path = tmp_path / "broken"
    path.write_text("no")
    return path


@pytest.fixture
def converter(tmp_path, broken):
    """The real converter with a stand-in for LibreOffice."""
    script = tmp_path / "soffice.py"
    pdf = FIXTURES / "born-digital-fr-ar.pdf"
    script.write_text(textwrap.dedent(SOFFICE).format(broken=str(broken), pdf=str(pdf)))
    return OfficeConverter(soffice=(sys.executable, str(script)), sandbox="external")


def start_word_job(client, headers) -> str:
    return start_job(client, headers, (FIXTURES / "office-fr-ar.docx").read_bytes())


def test_a_converter_that_goes_down_costs_no_job(
    client, app_headers, new_worker, clock, converter, broken
):
    jobs = [start_word_job(client, app_headers) for _ in range(2)]
    readiness = Readiness({Dependency.OFFICE_CONVERTER: converter.check})
    worker = new_worker(office_converter=converter, readiness=readiness)
    broken.write_text("at the next document")

    worker.run_pending()

    waiting = [get_job(client, app_headers, job_id) for job_id in jobs]
    assert [job["status"] for job in waiting] == ["running", "queued"]
    assert [job["waiting_for"] for job in waiting] == ["office_converter", None]

    broken.write_text("no")
    clock.advance(seconds=31)
    worker.run_pending()

    finished = [get_job(client, app_headers, job_id) for job_id in jobs]
    assert [job["status"] for job in finished] == ["completed"] * 2


def start_waiting(client, headers, new_worker, engine: GoesDown, *pages) -> tuple[str, object]:
    """Submit a job that loses ``engine``, and return its ID and the worker that ran it."""
    job_id = start_job(client, headers, tiff(*(pages or (scan(), scan()))))
    worker = new_worker(engine=engine, readiness=engine.readiness)
    worker.run_pending()
    assert get_job(client, headers, job_id)["waiting_for"] == "engine"
    return job_id, worker


def test_waiting_for_libreoffice_uses_up_no_attempt(
    client, app_headers, new_worker, clock, converter, broken
):
    """A stage has three attempts, and this one loses LibreOffice more often."""
    readiness = Readiness({Dependency.OFFICE_CONVERTER: converter.check})
    worker = new_worker(office_converter=converter, readiness=readiness)
    job_id = start_word_job(client, app_headers)
    for _ in range(5):
        broken.write_text("at the next document")
        worker.run_pending()
        assert get_job(client, app_headers, job_id)["waiting_for"] == "office_converter"
        assert broken.read_text() == "yes"
        clock.advance(seconds=31)

    broken.write_text("no")
    worker.run_pending()

    assert get_job(client, app_headers, job_id)["status"] == "completed"


UNAVAILABLE = {
    "engine": {
        "code": "engine_unavailable",
        "message": "The OCR engine is unavailable or failed."
        " Contact the operator if this keeps happening.",
    },
    "office_converter": {
        "code": "office_converter_unavailable",
        "message": "Word documents cannot be converted at the moment."
        " Contact the operator if this keeps happening.",
    },
}


def test_a_job_fails_after_waiting_for_an_hour(
    client, app_headers, new_worker, clock, storage_dir
):
    job_id, worker = start_waiting(client, app_headers, new_worker, engine := GoesDown())

    stays_down(worker, clock, minutes=59)
    assert get_job(client, app_headers, job_id)["waiting_for"] == "engine"
    stays_down(worker, clock, minutes=1)

    job = get_job(client, app_headers, job_id)
    assert (job["status"], job["stage"], job["waiting_for"]) == ("failed", "parse", None)
    assert job["error"] == UNAVAILABLE["engine"]
    assert engine.calls == 1
    assert not [path for path in (storage_dir / "work").rglob("*") if path.is_file()]


@pytest.mark.parametrize("still_down", [False, True], ids=["back", "still-down"])
def test_time_in_which_no_worker_saw_the_outage_does_not_count(
    client, app_headers, new_worker, clock, still_down
):
    """A CPU worker cannot tell, and all workers can be stopped for longer than the outage."""
    engine = GoesDown()
    job_id, worker = start_waiting(client, app_headers, new_worker, engine)
    cpu_worker = new_worker(CPU_STAGES)
    clock.advance(hours=3)
    cpu_worker.run_pending()
    stays_down(cpu_worker, clock, minutes=5)
    assert get_job(client, app_headers, job_id)["waiting_for"] == "engine"

    if still_down:  # such as a server that starts together with the worker
        worker.run_pending()
        assert get_job(client, app_headers, job_id)["waiting_for"] == "engine"
    engine.restart()
    worker.run_pending()
    cpu_worker.run_pending()

    assert get_job(client, app_headers, job_id)["status"] == "completed"


def test_a_word_document_fails_after_waiting_for_an_hour(
    client, app_headers, new_worker, clock, converter, broken
):
    readiness = Readiness({Dependency.OFFICE_CONVERTER: converter.check})
    worker = new_worker(office_converter=converter, readiness=readiness)
    job_id = start_word_job(client, app_headers)
    broken.write_text("at the next document")
    worker.run_pending()

    stays_down(worker, clock, minutes=60)

    job = get_job(client, app_headers, job_id)
    assert (job["status"], job["stage"]) == ("failed", "ingest")
    assert job["error"] == UNAVAILABLE["office_converter"]


def test_the_hour_is_for_all_waits_together(client, app_headers, new_worker, clock):
    engine = GoesDown()
    job_id, worker = start_waiting(client, app_headers, new_worker, engine)
    stays_down(worker, clock, minutes=35)
    engine.up = True
    clock.advance(minutes=1)
    worker.run_pending()
    assert engine.calls == 2

    stays_down(worker, clock, minutes=24)
    assert get_job(client, app_headers, job_id)["waiting_for"] == "engine"
    stays_down(worker, clock, minutes=1)

    job = get_job(client, app_headers, job_id)
    assert (job["status"], job["error"]) == ("failed", UNAVAILABLE["engine"])


def test_a_document_that_brings_the_engine_down_every_time_fails_at_the_third(
    client, app_headers, new_worker, clock, storage_dir
):
    """Every time interrupts all other jobs on that server, too."""
    engine = GoesDown(page=1)
    job_id, worker = start_waiting(client, app_headers, new_worker, engine)
    for engine_losses in (2, 3):
        assert get_job(client, app_headers, job_id)["waiting_for"] == "engine"
        engine.up = True
        clock.advance(seconds=31)
        worker.run_pending()
        assert engine.calls == 2 * engine_losses

    job = get_job(client, app_headers, job_id)
    assert (job["status"], job["stage"], job["waiting_for"]) == ("failed", "parse", None)
    assert job["error"] == UNAVAILABLE["engine"]
    assert not [path for path in (storage_dir / "work").rglob("*") if path.is_file()]


def test_one_outage_counts_once_however_often_workers_look(
    client, app_headers, new_worker, clock
):
    engine = GoesDown()
    job_id, worker = start_waiting(client, app_headers, new_worker, engine)
    other_worker = new_worker(engine=engine, readiness=engine.readiness)
    for _ in range(5):
        stays_down(worker, clock, minutes=1)
        stays_down(other_worker, clock, minutes=1)

    engine.restart()
    worker.run_pending()

    assert get_job(client, app_headers, job_id)["status"] == "completed"
    assert engine.calls == 3


def test_a_job_that_a_worker_of_the_release_before_left_waiting_goes_on(
    client, app_headers, new_worker, clock, database_url
):
    """During an update. That release does not record when it saw the outage."""
    engine = GoesDown()
    job_id, worker = start_waiting(client, app_headers, new_worker, engine)
    database = open_database(database_url)
    with database.begin() as conn:
        conn.execute(jobs_table.update().values(outage_seen_at=None))
    database.dispose()

    stays_down(worker, clock, minutes=59)
    assert get_job(client, app_headers, job_id)["waiting_for"] == "engine"
    engine.restart()
    worker.run_pending()

    assert get_job(client, app_headers, job_id)["status"] == "completed"


class HeldUp(GoesDown):
    """Loses its first page, and later takes as long for the page as the test wants."""

    def __init__(self) -> None:
        super().__init__()
        self.reading, self.go_on = threading.Event(), threading.Event()

    def parse(self, request):
        if self.calls == 1:
            self.reading.set()
            assert self.go_on.wait(30)
        return super().parse(request)


def test_a_job_stops_waiting_while_the_only_worker_reads_a_long_document(
    client, app_headers, new_worker, clock, look_often
):
    """Otherwise a short outage would last as long as that document takes."""
    engine = HeldUp()
    job_id = start_job(client, app_headers)
    long_job = start_job(client, app_headers, png(scan(ink="Long")))
    worker = new_worker(engine=engine, readiness=engine.readiness)

    thread = threading.Thread(target=worker.run)
    thread.start()
    try:
        until(lambda: get_job(client, app_headers, job_id)["waiting_for"] == "engine")
        engine.restart()
        assert engine.reading.wait(20)
        clock.advance(seconds=31)
        until(lambda: get_job(client, app_headers, job_id)["waiting_for"] is None)
        assert get_job(client, app_headers, long_job)["finished_at"] is None
        clock.advance(hours=2)
        engine.go_on.set()
        until(lambda: get_job(client, app_headers, job_id)["status"] == "completed")
    finally:
        engine.go_on.set()
        worker.stop()
        thread.join()


def until(condition) -> None:
    deadline = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.05)


def test_a_worker_with_nothing_to_run_leaves_the_checks_to_its_other_thread(
    client, new_worker, look_often, monkeypatch
):
    """A check of something that hangs takes seconds, for which stopping the worker would wait."""
    # While nothing is known to be down.
    monkeypatch.setattr("ocrd_v2.dependency_watch._CHECK_SECONDS", 1000)
    checks = Counter()

    class Down:
        def check(self) -> Report:
            checks[threading.current_thread().name] += 1
            return Report({}, frozenset({Dependency.ENGINE}))

    worker = new_worker(GPU_STAGES, readiness=Down())
    thread = threading.Thread(target=worker.run, name="worker")
    thread.start()
    try:
        until(lambda: checks.total() > 10)
    finally:
        worker.stop()
        thread.join()

    assert checks["worker"] == 1


def test_a_job_is_not_failed_for_waiting_behind_others_once_the_engine_is_back(
    client, app_headers, new_worker, clock
):
    """Only the outage counts, not the queue that it left behind."""
    engine = GoesDown()
    job_id, worker = start_waiting(client, app_headers, new_worker, engine)
    engine.restart()
    clock.advance(minutes=50)
    claims_only = new_worker([Stage.EXPORT], readiness=engine.readiness)
    claims_only.run_pending()  # queues the job, but cannot parse it

    clock.advance(minutes=50)
    worker.run_pending()

    assert get_job(client, app_headers, job_id)["status"] == "completed"


def test_a_waiting_job_that_expires_is_not_started_again(client, app_headers, new_worker, clock):
    clock.advance(days=6, hours=23, minutes=45)
    engine = GoesDown()
    job_id, worker = start_waiting(client, app_headers, new_worker, engine)
    engine.restart()
    clock.advance(minutes=16)

    worker.run_pending()

    assert engine.calls == 1
    assert get_job(client, app_headers, job_id)["status"] == "running"  # the API's clock is behind


def test_a_waiting_job_can_be_cancelled(client, app_headers, new_worker, clock):
    engine = GoesDown()
    job_id, worker = start_waiting(client, app_headers, new_worker, engine)

    cancelled = client.post(f"/v1/jobs/{job_id}/cancel", headers=bearer(BOOTSTRAP)).json()
    engine.restart()
    clock.advance(hours=2)
    worker.run_pending()

    assert (cancelled["status"], cancelled["waiting_for"]) == ("cancelled", None)
    assert get_job(client, app_headers, job_id) == cancelled
    assert engine.calls == 1


def test_a_waiting_job_is_returned_to_a_retry_but_its_result_is_not_reused_yet(
    client, app_headers, new_worker, clock
):
    engine = GoesDown()
    engine.version = "1"  # results of an engine that does not say are never reused
    source_id = upload_source(client, app_headers, png())
    retry = app_headers | {"Idempotency-Key": "invoice-17"}
    job_id = submit(client, retry, source_id).json()["id"]
    worker = new_worker(engine=engine, readiness=engine.readiness)
    worker.run_pending()

    again = submit(client, retry, source_id).json()
    other = submit(client, app_headers, source_id).json()

    assert (again["id"], again["status"], again["waiting_for"]) == (job_id, "running", "engine")
    assert again == get_job(client, app_headers, job_id)
    assert (other["status"], other["waiting_for"]) == ("queued", None)
    assert other["id"] != job_id

    engine.restart()
    clock.advance(seconds=31)
    worker.run_pending()
    assert submit(client, retry, source_id).json()["status"] == "completed"
    calls = engine.calls
    reused = submit(client, app_headers, source_id).json()
    assert (reused["status"], reused["waiting_for"]) == ("completed", None)
    worker.run_pending()
    assert engine.calls == calls


def test_an_engine_error_on_one_page_is_not_an_outage(client, app_headers, new_worker, clock):
    class FailsOnThePage(GoesDown):
        def parse(self, request):
            self.calls += 1
            if request.pages[0].index == 1:
                raise EngineUnavailableError("inference failed for page 1")
            return FixtureEngine().parse(request)

    engine = FailsOnThePage()
    job_id = start_job(client, app_headers, tiff(scan(), scan(), scan()))

    new_worker(engine=engine, readiness=engine.readiness).run_pending()

    job = get_job(client, app_headers, job_id)
    assert (job["status"], job["waiting_for"]) == ("partially_completed", None)
    assert [(report["page"], report["error"]["code"]) for report in job["page_reports"]] == [
        (2, "engine_unavailable")
    ]
    assert engine.calls == 3


@pytest.mark.parametrize(
    "error", [OfficeConversionError("corrupt"), OfficeConversionTimeoutError("slow")]
)
def test_a_document_that_cannot_be_converted_does_not_wait(
    client, app_headers, new_worker, monkeypatch, converter, error
):
    def convert(self, data, mime):
        raise error

    monkeypatch.setattr(OfficeConverter, "convert", convert)
    readiness = Readiness({Dependency.OFFICE_CONVERTER: converter.check})
    job_id = start_word_job(client, app_headers)

    new_worker(office_converter=converter, readiness=readiness).run_pending()

    job = get_job(client, app_headers, job_id)
    assert (job["status"], job["error"]["code"]) == ("failed", error.code)


def test_word_documents_fail_at_once_where_libreoffice_is_optional(
    client, app_headers, new_worker, converter, broken
):
    """Such a worker runs without it on purpose, so the wait might never be over."""
    broken.write_text("yes")
    job_id = start_word_job(client, app_headers)
    readiness = Readiness({}, optional={Dependency.OFFICE_CONVERTER: converter.check})

    new_worker(office_converter=converter, readiness=readiness).run_pending()

    job = get_job(client, app_headers, job_id)
    assert (job["status"], job["error"]) == ("failed", UNAVAILABLE["office_converter"])


@pytest.mark.parametrize("works_again", [False, True], ids=["still-broken", "works-again"])
def test_a_waiting_word_document_goes_on_once_libreoffice_is_optional(
    client, app_headers, new_worker, clock, converter, broken, works_again
):
    """The log advises the operator to make it optional, so that other documents are taken."""
    needed = Readiness({Dependency.OFFICE_CONVERTER: converter.check})
    job_id = start_word_job(client, app_headers)
    broken.write_text("at the next document")
    new_worker(office_converter=converter, readiness=needed).run_pending()
    assert get_job(client, app_headers, job_id)["waiting_for"] == "office_converter"

    if works_again:
        broken.write_text("no")
    clock.advance(seconds=31)
    optional = Readiness({}, optional={Dependency.OFFICE_CONVERTER: converter.check})
    new_worker(office_converter=converter, readiness=optional).run_pending()

    job = get_job(client, app_headers, job_id)
    ended = ("completed", None) if works_again else ("failed", UNAVAILABLE["office_converter"])
    assert (job["status"], job["error"]) == ended


def test_a_running_worker_resumes_a_job_when_its_engine_is_back(
    client, app_headers, new_worker, clock, look_often
):
    engine = GoesDown()
    job_id = start_job(client, app_headers)
    worker = new_worker(engine=engine, readiness=engine.readiness)

    thread = threading.Thread(target=worker.run)
    thread.start()
    try:
        until(lambda: get_job(client, app_headers, job_id)["waiting_for"] == "engine")
        engine.restart()
        clock.advance(seconds=31)
        until(lambda: get_job(client, app_headers, job_id)["status"] == "completed")
    finally:
        worker.stop()
        thread.join()