"""A parse that is interrupted goes on at the first page without a result, with each storage driver."""

import io
import json
from dataclasses import replace

import pytest
from api_helpers import BOOTSTRAP, bearer, create_key, get_job, scan, start_job, tiff
from engine_spies import GoesDown, RecordingEngine
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import Engine, event
from sqlalchemy.exc import OperationalError

from ocrd_v2 import (
    EngineRequest,
    EngineResult,
    EngineUnavailableError,
    FixtureEngine,
    canonical_to_json,
    canonical_to_markdown,
    canonical_to_searchable_pdf,
    canonical_to_txt,
    parse_bytes_with_pages,
)
from ocrd_v2.api import create_app
from ocrd_v2.database import open_database
from ocrd_v2.rate_limiter import RateLimiter
from ocrd_v2.retention import Retention
from ocrd_v2.storage import open_storage
from ocrd_v2.worker import CPU_STAGES, GPU_STAGES

ADMIN = bearer(BOOTSTRAP)
CHECKPOINTS = "work/checkpoints/"


class Crash(BaseException):
    """Stands in for the worker process dying: nothing in the worker may catch it."""


class Storage:
    """A storage driver that calls the functions in ``before`` with the key of each operation."""

    def __init__(self, driver) -> None:
        self._driver = driver
        self.before = {}

    def __getattr__(self, name: str):
        operation = getattr(self._driver, name)
        if name not in ("get", "put", "delete", "delete_all"):
            return operation

        def call(key, *content):
            if hook := self.before.get(name):
                hook(key)
            return operation(key, *content)

        return call


@pytest.fixture
def storage(storage_settings):
    return Storage(open_storage(storage_settings))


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
def app_headers(client):
    return bearer(create_key(client, "invoice-app", ["parse", "read", "delete"])["token"])


@pytest.fixture
def run(new_worker, storage):
    """Let a new worker do what it can, and return it."""

    def run(engine=None, stages=CPU_STAGES + GPU_STAGES, **options):
        worker = new_worker(stages, engine=engine, storage=storage, **options)
        worker.run_pending()
        return worker

    return run


@pytest.fixture
def retention(client, database_url, storage, clock):
    database = open_database(database_url)
    yield Retention(database, storage, clock=clock)
    database.dispose()


@pytest.fixture
def checkpoints(stored):
    """List the attempt and page index of every checkpoint in storage."""
    return lambda: [
        tuple(map(int, key.split("_")[-2:])) for key in stored() if key.startswith(CHECKPOINTS)
    ]


@pytest.fixture
def only_the_source(stored):
    """Whether storage holds nothing but documents and finished artifacts."""
    return lambda: not [key for key in stored() if key.startswith("work/")]


class Interrupted(RecordingEngine):
    """Records the pages it is asked for, and first calls ``interrupt`` on one of them, once."""

    def __init__(self, page: int, interrupt, inner=None) -> None:
        super().__init__(inner)
        self.page, self.interrupt = page, interrupt

    def parse(self, request: EngineRequest) -> EngineResult:
        if self.interrupt is not None and request.pages[0].index == self.page:
            interrupt, self.interrupt = self.interrupt, None
            self.seen_pages.append(self.page)
            interrupt()
            self.seen_pages.pop()
        return super().parse(request)


def crash() -> None:
    raise Crash


def fail() -> None:
    raise OSError("connection reset")


def pages(count: int) -> bytes:
    return tiff(*(scan(ink=f"Page {number}") for number in range(count)))


def contents(client, headers, job_id: str) -> dict[str, bytes]:
    """Every artifact of a job, by file name."""
    url = f"/v1/jobs/{job_id}/artifacts"
    artifacts = client.get(url, headers=headers).json()["artifacts"]
    return {
        item["filename"]: client.get(f"{url}/{item['id']}/content", headers=headers).content
        for item in artifacts
    }


def crash_at(page: int, run, clock, **options) -> RecordingEngine:
    """Let a worker die on a page, and wait until its claim has expired."""
    engine = Interrupted(page, crash, **options)
    with pytest.raises(Crash):
        run(engine)
    clock.advance(seconds=61)
    return engine


# --- the result --------------------------------------------------------------------------


class VariedEngine:
    """Gives every page its own text, languages and warnings, and page 4 no text lines."""

    name, version = "varied", "1"

    def parse(self, request: EngineRequest) -> EngineResult:
        result = FixtureEngine().parse(request)
        (page,) = result.pages
        page.languages = [["fra"], ["ara", "eng"], ["deu"], ["eng"]][page.index % 4]
        page.warnings = [f"page {page.index} is skewed"]
        page.blocks[0].text = f"Page {page.index}: عربي 0.1"
        page.blocks[0].confidence = 1 / (page.index + 3)
        if page.index == 3:
            page.text_lines = []
        result.languages = page.languages if page.index % 2 else []
        result.warnings = [f"document warning {page.index % 3}"]
        return result


def test_a_resumed_parse_gives_the_same_result_as_an_uninterrupted_one(
    client, app_headers, run, clock, only_the_source
):
    blank = Image.new("RGB", (300, 400), "white")
    document = tiff(scan(), scan(ink="B"), blank, scan(ink="D"), scan(ink="E"), scan(ink="F"))
    whole = parse_bytes_with_pages(
        document, name="scan.png", engine=VariedEngine(), language_hints=["fra"]
    )
    assert whole.document.languages == ["fra", "ara", "eng"]
    assert len(whole.document.warnings) == 4  # one is about the file name
    outputs = ["txt", "markdown", "json", "pdf_searchable", "figures"]
    job_id = start_job(client, app_headers, document, outputs, language_hints=["fra"])

    engine = crash_at(4, run, clock, inner=VariedEngine())
    run(engine)

    assert engine.seen_pages == [0, 1, 3, 4, 4, 5]
    job = get_job(client, app_headers, job_id)
    assert (job["status"], job["progress"]) == ("completed", {"pages_total": 6, "pages_done": 6})
    assert job["warnings"] == whole.document.warnings
    assert [report["warnings"] for report in job["page_reports"]] == [
        page.warnings for page in whole.document.pages
    ]
    files = contents(client, app_headers, job_id)
    markdown = canonical_to_markdown(whole.document, page_images=whole.page_images)
    assert files["document.json"].decode() == canonical_to_json(whole.document)
    assert files["document.txt"].decode() == canonical_to_txt(whole.document)
    assert files["document.md"].decode() == markdown.markdown
    assert files["document.searchable.pdf"] == canonical_to_searchable_pdf(
        whole.document, page_images=whole.page_images
    )
    figures = {name: content for name, content in files.items() if name.startswith("page-")}
    assert len(figures) == 5
    assert list(figures.values()) == [asset.content for asset in markdown.assets]
    assert only_the_source()


# --- the ways to be interrupted ------------------------------------------------------------


def test_a_parse_can_crash_more_than_once(client, app_headers, run, clock):
    job_id = start_job(client, app_headers, pages(5))

    first = crash_at(2, run, clock)
    second = crash_at(3, run, clock)
    last = RecordingEngine()
    run(last)

    assert [first.seen_pages, second.seen_pages, last.seen_pages] == [[0, 1, 2], [2, 3], [3, 4]]
    assert get_job(client, app_headers, job_id)["status"] == "completed"


def test_a_stopped_worker_interrupts_no_page(client, app_headers, new_worker, storage):
    job_id = start_job(client, app_headers, pages(5))
    seen = []
    for _ in range(5):  # more often than a stage may fail
        engine = Interrupted(len(seen), lambda: worker.stop())
        worker = new_worker(engine=engine, storage=storage)
        worker.run_pending()
        seen += engine.seen_pages
    assert seen == [0, 1, 2, 3, 4]

    last = RecordingEngine()
    new_worker(engine=last, storage=storage).run_pending()

    assert last.seen_pages == []
    assert get_job(client, app_headers, job_id)["status"] == "completed"


def test_an_outage_of_the_engine_costs_only_the_page_it_interrupts(
    client, app_headers, run, clock
):
    engine = GoesDown(page=3)
    engine.version = "1"
    job_id = start_job(client, app_headers, pages(5))
    worker = run(engine, readiness=engine.readiness)
    assert get_job(client, app_headers, job_id)["waiting_for"] == "engine"
    assert engine.calls == 4

    engine.restart()
    clock.advance(seconds=31)
    worker.run_pending()

    assert engine.calls == 6
    assert get_job(client, app_headers, job_id)["status"] == "completed"


def test_an_unexpected_error_costs_only_the_page_it_interrupts(client, app_headers, run, clock):
    engine = Interrupted(2, fail)
    job_id = start_job(client, app_headers, pages(4))
    run(engine)
    clock.advance(seconds=31)
    run(engine)

    assert engine.seen_pages == [0, 1, 2, 2, 3]
    assert get_job(client, app_headers, job_id)["status"] == "completed"


def test_a_page_that_the_engine_failed_on_gets_another_chance(client, app_headers, run, clock):
    """The failure may have been the first sign of the outage that interrupted the parse."""

    class Failing(Interrupted):
        def parse(self, request):
            if self.interrupt is not None and request.pages[0].index == 1:
                self.seen_pages.append(1)
                raise EngineUnavailableError("inference failed for page 1")
            return super().parse(request)

    engine = Failing(3, crash)
    job_id = start_job(client, app_headers, pages(4))
    with pytest.raises(Crash):
        run(engine)
    clock.advance(seconds=61)
    run(engine)

    assert engine.seen_pages == [0, 1, 2, 3, 1, 3]
    job = get_job(client, app_headers, job_id)
    assert (job["status"], job["page_reports"]) == ("completed", [])


def test_progress_does_not_go_back_when_the_parse_goes_on(client, app_headers, run, clock):
    job_id = start_job(client, app_headers, pages(4))
    crash_at(2, run, clock)
    seen = []

    class Watching(RecordingEngine):
        def parse(self, request):
            seen.append(get_job(client, app_headers, job_id)["progress"]["pages_done"])
            return super().parse(request)

    seen.append(get_job(client, app_headers, job_id)["progress"]["pages_done"])
    run(Watching())

    assert seen == [2, 2, 3]


# --- whose results may be used ---------------------------------------------------------------


class Configured(RecordingEngine):
    """Records how it is configured, which does not change its version."""

    def __init__(self, *, primary: int = 1, overlay: int = 1, interrupted_at: int = 99) -> None:
        super().__init__(Interrupted(interrupted_at, crash))
        self.primary, self.overlay = primary, overlay

    def parse(self, request):
        result = super().parse(request)
        result.engine.config["cpu_threads"] = self.primary
        result.overlay_engine.config["cpu_threads"] = self.overlay
        return result


@pytest.mark.parametrize("changed", ["release", "engine"])
def test_a_parse_starts_again_with_another_pipeline_version(
    client, app_headers, run, clock, monkeypatch, changed
):
    job_id = start_job(client, app_headers, pages(4), ["json"])
    crash_at(2, run, clock)

    if changed == "release":
        monkeypatch.setattr("ocrd_v2.worker.__version__", "99.0")
    engine = Interrupted(3, crash)
    if changed == "engine":
        engine.version = "fixture-2"
    with pytest.raises(Crash):
        run(engine)
    clock.advance(seconds=61)
    run(engine)

    assert engine.seen_pages == [0, 1, 2, 3, 3]
    assert get_job(client, app_headers, job_id)["status"] == "completed"


@pytest.mark.parametrize("change", [{"primary": 2}, {"overlay": 2}], ids=["primary", "overlay"])
def test_a_document_never_mixes_configurations_of_the_same_version(
    client, app_headers, run, clock, change
):
    """Only the next page shows how the engine is configured now. It is still read only once."""
    job_id = start_job(client, app_headers, pages(4), ["json"])
    with pytest.raises(Crash):
        run(Configured(interrupted_at=2))
    clock.advance(seconds=61)

    engine = Configured(**change)
    run(engine)

    assert engine.seen_pages == [2, 0, 1, 3]
    job = get_job(client, app_headers, job_id)
    assert (job["status"], job["progress"]["pages_done"]) == ("completed", 4)
    document = json.loads(contents(client, app_headers, job_id)["document.json"])
    threads = [document[name]["config"]["cpu_threads"] for name in ("engine", "overlay_engine")]
    assert threads == [change.get("primary", 1), change.get("overlay", 1)]


def test_checkpoints_of_several_configurations_are_told_apart(client, app_headers, run, clock):
    job_id = start_job(client, app_headers, pages(5))
    with pytest.raises(Crash):
        run(Configured(interrupted_at=3))
    clock.advance(seconds=61)
    second = Configured(primary=2, interrupted_at=1)
    with pytest.raises(Crash):
        run(second)
    assert second.seen_pages == [3, 0, 1]
    clock.advance(seconds=61)

    third = Configured(primary=2)
    run(third)

    assert third.seen_pages == [1, 2, 4]
    assert get_job(client, app_headers, job_id)["status"] == "completed"


def test_an_engine_that_does_not_say_its_version_starts_again(
    client, app_headers, run, clock, checkpoints
):
    engine = Interrupted(2, crash)
    engine.version = None
    job_id = start_job(client, app_headers, pages(3))
    with pytest.raises(Crash):
        run(engine)
    assert checkpoints() == []
    clock.advance(seconds=61)
    run(engine)

    assert engine.seen_pages == [0, 1, 2, 0, 1, 2]
    assert get_job(client, app_headers, job_id)["status"] == "completed"


# --- workers that lost their claim -----------------------------------------------------------


def test_a_replaced_worker_leaves_the_checkpoints_of_its_replacement_alone(
    client, app_headers, run, clock, checkpoints, only_the_source
):
    """The first worker hangs on page 3, and goes on while the second one reads page 4."""
    job_id = start_job(client, app_headers, pages(5))
    seen = {}

    class Replacement(RecordingEngine):
        def parse(self, request):
            if request.pages[0].index == 3:
                raise Crash
            return super().parse(request)

    def replaced() -> None:
        clock.advance(seconds=61)
        engine = Replacement()
        with pytest.raises(Crash):
            run(engine)
        seen["replacement"] = engine.seen_pages

    slow = Interrupted(2, replaced)
    run(slow)

    assert slow.seen_pages == [0, 1, 2]
    assert seen == {"replacement": [2]}
    # (1, 2) came too late to be needed, and goes with the others when the job ends.
    assert checkpoints() == [(1, 0), (1, 1), (1, 2), (2, 2)]
    clock.advance(seconds=61)
    last = RecordingEngine()
    run(last)
    assert last.seen_pages == [3, 4]
    assert get_job(client, app_headers, job_id)["status"] == "completed"
    assert only_the_source()


def test_a_replaced_worker_leaves_what_it_stored_in_time(
    client, app_headers, run, clock, checkpoints
):
    """It fails on the page during which it was replaced, so it has stored nothing since."""
    job_id = start_job(client, app_headers, pages(4))

    def replaced() -> None:
        clock.advance(seconds=61)
        with pytest.raises(Crash):
            run(Interrupted(2, crash))
        raise EngineUnavailableError("inference failed for page 2")

    run(Interrupted(2, replaced))

    assert checkpoints() == [(1, 0), (1, 1)]
    clock.advance(seconds=61)
    last = RecordingEngine()
    run(last)
    assert last.seen_pages == [2, 3]
    assert get_job(client, app_headers, job_id)["status"] == "completed"


@pytest.mark.parametrize(
    "written", ["work/pages/", CHECKPOINTS, "work/document/"], ids=["pages", "checkpoint", "document"]
)
def test_what_a_replaced_worker_stores_after_the_job_has_finished_is_deleted(
    client, app_headers, run, clock, storage, stored, written
):
    job_id = start_job(client, app_headers, pages(2))
    before = stored()

    def overtake(key: str) -> None:
        if key.startswith(written):
            del storage.before["put"]
            clock.advance(seconds=61)
            run()

    storage.before["put"] = overtake
    run()

    assert get_job(client, app_headers, job_id)["status"] == "completed"
    left = [key for key in stored() if key not in before]
    assert [key.rpartition("/")[0] for key in left] == ["artifacts/txt"]


def test_everything_that_a_replaced_worker_stores_too_late_is_deleted(
    client, app_headers, run, clock, storage, only_the_source
):
    """It keeps the page that shows a new configuration, starts again, and only then finds out."""
    job_id = start_job(client, app_headers, pages(4))
    with pytest.raises(Crash):
        run(Configured(interrupted_at=2))
    clock.advance(seconds=61)

    def overtake(key: str) -> None:
        if key.startswith(CHECKPOINTS):
            del storage.before["put"]
            clock.advance(seconds=61)
            run(Configured(primary=2))

    storage.before["put"] = overtake
    run(Configured(primary=2))

    assert get_job(client, app_headers, job_id)["status"] == "completed"
    assert only_the_source()


# --- a database whose answer is lost ---------------------------------------------------------


@pytest.fixture
def listen():
    """Listen to an event of every database until the test ends."""
    listening = []

    def listen(name: str, listener) -> None:
        event.listen(Engine, name, listener)
        listening.append((name, listener))

    yield listen
    for name, listener in listening:
        event.remove(Engine, name, listener)


@pytest.fixture
def lose_the_answer_to(listen):
    """Let the database commit the first change of a column of a job, but lose its answer."""

    def lose(column: str) -> list[str]:
        changing, lost = [], []

        def note(connection, cursor, statement, *_) -> None:
            changed = statement.partition(" WHERE ")[0]
            if changed.startswith("UPDATE jobs SET") and f"{column}=" in changed:
                changing.append(connection)

        def commit_without_an_answer(connection) -> None:
            if lost or connection not in changing:
                return
            lost.append(column)
            connection.connection.driver_connection.commit()
            raise OperationalError("COMMIT", {}, Exception("connection lost"))

        listen("before_cursor_execute", note)
        listen("commit", commit_without_an_answer)
        return lost

    return lose


@pytest.mark.parametrize(
    "step",
    ["pages_total", "pages_done", "document_attempt", "finished_at"],
    ids=["ingest", "progress", "parse", "export"],
)
def test_a_job_goes_on_when_the_answer_to_a_commit_is_lost(
    client, app_headers, run, clock, only_the_source, lose_the_answer_to, step
):
    """The worker cannot tell that from a commit that failed, so it must delete nothing."""
    lost = lose_the_answer_to(step)
    job_id = start_job(client, app_headers, pages(2))

    for _ in range(3):
        run()
        clock.advance(seconds=301)

    assert lost == [step]
    job = get_job(client, app_headers, job_id)
    assert (job["status"], job["error"]) == ("completed", None)
    assert only_the_source()


def test_a_failed_job_leaves_nothing_when_the_answer_to_the_commit_is_lost(
    client, app_headers, run, only_the_source, lose_the_answer_to
):
    class Failing(RecordingEngine):
        def parse(self, request):
            raise EngineUnavailableError("inference failed")

    lost = lose_the_answer_to("finished_at")
    job_id = start_job(client, app_headers, pages(2))
    run(Failing())

    assert lost == ["finished_at"]
    assert get_job(client, app_headers, job_id)["status"] == "failed"
    assert only_the_source()


@pytest.mark.parametrize("question", [1, 2], ids=["withdrawn", "ended"])
def test_a_replaced_worker_deletes_its_late_checkpoint_after_an_outage_of_the_database(
    client, app_headers, run, new_worker, clock, storage, only_the_source, listen, question
):
    """The database fails when the worker asks whether the job still needs the checkpoint."""
    job_id = start_job(client, app_headers, pages(2))
    questions = []

    def overtake(key: str) -> None:
        if key.startswith(CHECKPOINTS):
            del storage.before["put"]
            clock.advance(seconds=61)
            run()
            listen("rollback", lambda connection: questions.append(0))  # the claim is lost
            listen("before_cursor_execute", fail_at_the_question)

    def fail_at_the_question(*_) -> None:
        if questions:
            questions[0] += 1
            if questions[0] == question:
                raise OperationalError("SELECT", {}, Exception("connection lost"))

    storage.before["put"] = overtake
    worker = new_worker(storage=storage)
    with pytest.raises(OperationalError):
        worker.run_pending()
    assert get_job(client, app_headers, job_id)["status"] == "completed"
    assert not only_the_source()

    worker.run_pending()

    assert only_the_source()


# --- the end of a job ------------------------------------------------------------------------


def end(client, headers, job_id: str, action: str) -> None:
    url = f"/v1/jobs/{job_id}"
    if action == "cancel":
        assert client.post(f"{url}/cancel", headers=headers).status_code == 200
    else:
        assert client.delete(url, headers=headers).status_code == 204


@pytest.mark.parametrize("action", ["cancel", "delete"])
@pytest.mark.parametrize("running", [True, False], ids=["running", "interrupted"])
def test_ending_a_job_deletes_its_checkpoints(
    client, app_headers, run, clock, checkpoints, only_the_source, action, running
):
    job_id = start_job(client, app_headers, pages(4))
    kept = []

    def interrupt() -> None:
        kept.extend(checkpoints())
        if not running:
            raise Crash
        end(client, app_headers, job_id, action)

    engine = Interrupted(2, interrupt)
    if running:
        run(engine)
    else:
        with pytest.raises(Crash):
            run(engine)
        end(client, app_headers, job_id, action)

    assert kept == [(1, 0), (1, 1)]
    assert engine.seen_pages == [0, 1, 2]
    assert only_the_source()


@pytest.mark.parametrize("action", ["cancel", "delete"])
def test_checkpoints_that_cannot_be_deleted_yet_are_deleted_later(
    client, app_headers, run, clock, storage, retention, only_the_source, checkpoints, action
):
    job_id = start_job(client, app_headers, pages(3))
    crash_at(2, run, clock)

    def down(key: str) -> None:
        raise OSError("storage is down")

    storage.before = {"delete": down, "delete_all": down}
    end(client, app_headers, job_id, action)
    assert retention.collect_garbage().failed > 0
    assert len(checkpoints()) == 2
    storage.before = {}

    assert retention.collect_garbage().failed == 0

    assert only_the_source()


def test_checkpoints_expire_with_their_job(client, app_headers, run, clock, retention, stored):
    start_job(client, app_headers, pages(3))
    crash_at(2, run, clock)
    clock.advance(days=7)

    retention.collect_garbage()

    assert stored() == []


def test_a_job_that_fails_deletes_its_checkpoints(client, app_headers, run, clock, only_the_source):
    job_id = start_job(client, app_headers, pages(3))
    for _ in range(3):
        crash_at(2, run, clock)
    run()

    assert get_job(client, app_headers, job_id)["status"] == "failed"
    assert only_the_source()


def test_checkpoints_do_not_count_against_the_storage_quota(client, run, clock, checkpoints):
    """Like the other temporary files of a running job."""
    created = create_key(client, "app", ["parse", "read"])
    headers, document = bearer(created["token"]), pages(3)
    start_job(client, headers, document)
    crash_at(2, run, clock)
    assert len(checkpoints()) == 2
    client.patch(
        f"/v1/admin/keys/{created['key']['id']}",
        json={"limit_overrides": {"storage_bytes": len(document) + 10}},
        headers=ADMIN,
    )

    def declare(size: int) -> int:
        body = {"size_bytes": size, "sha256": "0" * 64}
        return client.post("/v1/uploads", json=body, headers=headers).status_code

    assert (declare(11), declare(10)) == (409, 201)


# --- faults of the storage -------------------------------------------------------------------


def test_a_checkpoint_that_cannot_be_stored_costs_nothing_but_reading_the_page_again(
    client, app_headers, run, clock, storage
):
    """While the parse is not interrupted, it does not even cost an attempt."""
    job_id = start_job(client, app_headers, pages(4))

    def fail_for_page_two(key: str) -> None:
        if key.startswith(CHECKPOINTS) and key.endswith("_1"):
            raise OSError("storage is down")

    storage.before["put"] = fail_for_page_two
    engine = crash_at(3, run, clock)
    run(engine)

    assert engine.seen_pages == [0, 1, 2, 3, 1, 3]
    assert get_job(client, app_headers, job_id)["status"] == "completed"


def test_a_checkpoint_that_cannot_be_understood_is_read_again(
    client, app_headers, run, clock, storage, stored
):
    job_id = start_job(client, app_headers, pages(3))
    engine = crash_at(2, run, clock)
    (first, _) = [key for key in stored() if key.startswith(CHECKPOINTS)]
    storage.put(first, io.BytesIO(b'{"pipeline_version": "1", "pages": []}'))
    run(engine)

    assert engine.seen_pages == [0, 1, 2, 0, 2]
    assert get_job(client, app_headers, job_id)["status"] == "completed"


def test_a_short_outage_while_checkpoints_are_loaded_costs_only_time(
    client, app_headers, run, clock, storage
):
    job_id = start_job(client, app_headers, pages(3))
    engine = crash_at(2, run, clock)

    def down(key: str) -> None:
        if key.startswith(CHECKPOINTS):
            raise OSError("storage is down")

    storage.before["get"] = down
    run(engine)
    assert get_job(client, app_headers, job_id)["status"] == "running"
    storage.before = {}
    clock.advance(seconds=301)
    run(engine)

    assert engine.seen_pages == [0, 1, 2, 2]
    assert get_job(client, app_headers, job_id)["status"] == "completed"
