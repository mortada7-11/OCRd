"""The worker process: takes jobs from the queue and runs their stages.

A CPU worker ingests documents and exports artifacts; a GPU worker runs the engine
port. Stages pass their results on through object storage. CPU workers also deliver
webhooks, with ``ocrd_v2.webhook_delivery``.
"""

from __future__ import annotations

import hashlib
import io
import logging
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from contextvars import copy_context
from dataclasses import replace
from datetime import UTC, datetime

from . import __version__
from .artifacts import ArtifactFile, ArtifactKind, export_artifact, needs_page_images
from .canonical import CanonicalDocument
from .checkpoints import JobCheckpoints
from .dependency_watch import DependencyWatch
from .engine_port import EnginePort, EngineRequest, EngineResult, NormalizedPage
from .errors import (
    SERVICE_FAULTS,
    EngineUnavailableError,
    InputLimitError,
    ObjectNotFoundError,
    OcrdError,
    OfficeConverterUnavailableError,
    UnexpectedEngineError,
)
from .job_claims import (
    CLAIM_SECONDS,
    MAX_ATTEMPTS,
    MAX_ENGINE_LOSSES,
    Claim,
    ClaimLostError,
    JobClaims,
    delete_work,
)
from .job_queue import POP_WAIT_SECONDS, JobQueue, Stage
from .job_records import Artifact, FailedOutput, Failure, JobStatus, PageReport
from .limits import IngestLimits
from .office_ingest import OfficeConverter
from .page_bundle import PageBundle, packed, unpacked
from .pipeline import (
    IngestedDocument,
    RecognizedDocument,
    ingest_document,
    recognize_document,
)
from .result_reuse import pipeline_version
from .storage import (
    StorageBackend,
    page_bundle_key,
    parsed_document_key,
    source_key,
)
from .telemetry import metrics
from .telemetry.health import Dependency, Readiness, Report
from .telemetry.instrumented import (
    InstrumentedConverter,
    InstrumentedEngine,
    InstrumentedStorage,
    measured,
)
from .telemetry.logs import bound
from .telemetry.metrics import StageOutcome
from .telemetry.names import Attribute, Span
from .telemetry.tracing import (
    Attributes,
    continued,
    error_type,
    mark_current_failed,
    past_span,
    span,
)

_log = logging.getLogger(__name__)

CPU_STAGES = (Stage.EXPORT, Stage.INGEST)
"""What a CPU worker runs. Export comes first, so started jobs finish before new ones start."""
GPU_STAGES = (Stage.PARSE,)

RETRY_SECONDS = (30.0, 300.0)
"""How long to wait after the first and second unexpected error, so that jobs outlast a
short storage or database outage."""
_RENEW_SECONDS = CLAIM_SECONDS / 4
_RECOVER_SECONDS = 30.0
_OUTAGE_SECONDS = 5.0
"""How long to wait after an error outside of a stage."""
_POLL_SECONDS = 1.0
"""How often to look whether an outage is over that keeps the worker from running any stage."""
_NEEDED_BY = {Dependency.OFFICE_CONVERTER: Stage.INGEST, Dependency.ENGINE: Stage.PARSE}
"""The dependencies that only one stage has; every stage needs the others. A job that loses
one of these while it runs waits for it."""
_SPANS = {
    Stage.INGEST: Span.JOB_INGEST,
    Stage.PARSE: Span.JOB_PARSE,
    Stage.EXPORT: Span.JOB_EXPORT,
}

_INTERNAL_ERROR = Failure(
    "internal_error",
    "The service could not process this document because of an unexpected error."
    " Submit it again; if it keeps failing, contact the operator.",
)

_UNAVAILABLE: Mapping[Dependency, type[OcrdError]] = {
    Dependency.OFFICE_CONVERTER: OfficeConverterUnavailableError,
    Dependency.ENGINE: EngineUnavailableError,
}
"""What a job fails with that has waited too long for a dependency."""


class _StoppingError(Exception):
    """The worker was told to stop in the middle of a stage."""


class _DependencyLostError(Exception):
    """What the stage needs went down. Not an error of the document or of one page."""

    def __init__(self, dependency: Dependency, error: OcrdError) -> None:
        super().__init__(dependency.value)
        self.dependency = dependency
        self.error = error


class Worker:
    """Runs ``stages`` of queued jobs, one at a time.

    ``engine`` is required to run the parse stage. ``office_converter`` defaults to
    :meth:`OfficeConverter.from_env` when a Word document is ingested.

    While ``readiness`` says that a stage's dependencies are unavailable, its jobs stay in
    the queue: taking them would only fail one after the other. A job that is running when
    one of them goes down waits until it is back, but fails if it keeps losing the engine.
    Without ``readiness`` it fails at once.
    """

    def __init__(
        self,
        claims: JobClaims,
        storage: StorageBackend,
        queue: JobQueue,
        *,
        stages: Sequence[Stage],
        limits: IngestLimits,
        engine: EnginePort | None = None,
        office_converter: OfficeConverter | None = None,
        readiness: Readiness | None = None,
    ) -> None:
        if Stage.PARSE in stages and engine is None:
            raise ValueError("the parse stage needs an engine")
        self._claims = claims
        self._storage = InstrumentedStorage(storage)
        self._queue = queue
        self._stages = tuple(stages)
        self._limits = limits
        self._engine = None if engine is None else InstrumentedEngine(engine)
        self._pipeline_version = _pipeline_version(self._engine)
        self._office_converter = InstrumentedConverter(office_converter)
        self._dependencies = DependencyWatch(readiness)
        self._stopping = threading.Event()
        self._stored: list[Artifact] = []
        """The artifacts that the current stage may have stored."""
        self._lost: dict[str, list[Artifact]] = {}
        """The jobs whose claim this worker has lost, until it has cleaned up after itself, with the
        artifacts that it may have stored for them."""
        metrics.worker_started(stage.value for stage in self._stages)

    def run(self) -> None:
        """Process jobs until :meth:`stop`, waiting out database and queue outages.

        A stage that fails because of a storage outage is tried again later, but not forever.
        """
        with self._dependencies.running(self._follow_outages):
            self._run()

    def _run(self) -> None:
        recover_at = time.monotonic()
        while not self._stopping.is_set():
            try:
                stages = self._stages_to_run()
                if time.monotonic() >= recover_at and _can_recover(self._dependencies.latest()):
                    self._announce_pipeline(stages)
                    self._recover()
                    recover_at = time.monotonic() + _RECOVER_SECONDS
                if not stages:
                    self._stopping.wait(_POLL_SECONDS)
                    continue
                entry = self._queue.pop(stages, wait_seconds=POP_WAIT_SECONDS)
                if entry is not None:
                    self._process(*entry)
            except Exception:
                _log.exception("The worker could not continue; trying again")
                self._stopping.wait(_OUTAGE_SECONDS)

    def run_pending(self) -> None:
        """Process the jobs that are waiting now, then return: :meth:`run` for tests."""
        self._dependencies.distrust()
        stages = self._stages_to_run()
        if _can_recover(self._dependencies.latest()):
            self._announce_pipeline(stages)
            self._recover()
        while (
            not self._stopping.is_set()
            and (stages := self._stages_to_run())
            and (entry := self._queue.pop(stages)) is not None
        ):
            self._process(*entry)

    def stop(self) -> None:
        """Make :meth:`run` return after the current stage, or the current page when parsing.

        A stage left unfinished goes back to the queue.
        """
        self._stopping.set()

    def _announce_pipeline(self, stages: Sequence[Stage]) -> None:
        if Stage.PARSE in stages:
            self._claims.announce_pipeline(self._pipeline_version)

    def _stages_to_run(self) -> tuple[Stage, ...]:
        """The stages whose dependencies were available when they were last checked."""
        report = self._dependencies.latest()
        return tuple(stage for stage in self._stages if _can_run(stage, report))

    def _recover(self) -> None:
        """Take care of the jobs that no worker holds, also those of other workers' stages."""
        for job_id in list(self._lost):
            self._clean_up_lost(job_id)
        self._follow_outages(self._dependencies.latest())
        for claim in self._claims.claim_overdue():
            self._run_claim(claim)
        self._claims.recover()

    def _follow_outages(self, report: Report) -> None:
        """Tell the waiting jobs what this worker sees.

        A stage can take hours, and this may be the only worker that sees that the outage is
        over, or that it lasts. So :meth:`run` also does this from a background thread.
        """
        if not _can_recover(report):
            return
        # A worker for which the dependency has become optional runs the stage without it.
        self._claims.resume(report.available.keys() | report.optional.keys())
        self._claims.note_outage(report.unavailable)

    def _process(self, stage: Stage, job_id: str) -> None:
        """Run one attempt at a stage, if the job is still waiting for it, and measure it."""
        claim = self._claims.claim(job_id, stage)
        if claim is not None:
            self._run_claim(claim)

    def _run_claim(self, claim: Claim) -> None:
        job_id, stage = claim.job_id, claim.stage
        engine = self._engine.name if self._engine and stage is Stage.PARSE else None
        attributes: Attributes = {
            Attribute.JOB_ID: job_id,
            Attribute.STAGE: stage.value,
            Attribute.KEY_PREFIX: claim.key_prefix,
        }
        parent = continued(claim.traceparent)
        # Later ones waited on purpose, and an overdue one did not wait for a worker.
        if first := claim.attempt == 1 and claim.overdue is None:
            past_span(
                Span.JOB_QUEUE,
                attributes,
                parent=parent,
                start=claim.queued_at,
                end=claim.claimed_at,
            )
        started = time.perf_counter()
        with (
            metrics.stage_running(stage.value),
            bound(job_id=job_id, stage=stage.value, key_prefix=claim.key_prefix, engine=engine),
            span(_SPANS[stage], {**attributes, Attribute.ATTEMPT: claim.attempt}, parent=parent)
            as current,
        ):
            if first:
                waited = claim.claimed_at - claim.queued_at
                metrics.queue_wait(stage.value, waited.total_seconds())
            self._stored = []
            outcome = StageOutcome.RETRIED  # by another worker, if the outcome cannot be recorded
            try:
                outcome = self._run_stage(claim)
            except ClaimLostError:
                outcome = StageOutcome.LOST
                self._lost.setdefault(job_id, []).extend(self._stored)
                if self._clean_up_lost(job_id):
                    outcome = StageOutcome.CANCELLED
                    _log.info("Job %s was cancelled or deleted during %s", job_id, stage)
                else:
                    _log.warning("Lost the claim on job %s during %s", job_id, stage)
            finally:
                current.set_attribute(Attribute.OUTCOME, outcome.value)
                metrics.stage_attempt(stage.value, outcome, time.perf_counter() - started)

    def _clean_up_lost(self, job_id: str) -> bool:
        """Delete what this worker has stored for a job in :attr:`_lost`, if nobody needs it.

        True if the job was cancelled or deleted. If the database cannot tell, the job stays in
        :attr:`_lost`, and :meth:`_recover` asks again.
        """
        withdrawn = self._claims.is_withdrawn(job_id)
        if withdrawn:
            # Whoever ended the job deleted what was there; this worker may have added to it.
            unused = self._claims.unused_artifacts(self._lost[job_id])
            self._delete_work(job_id)
            self._delete([item.object_key for item in unused])
        elif self._claims.has_ended(job_id):
            # Either another worker has taken the job over, or this one has moved it on and the
            # database's answer was lost. Whoever ends the job deletes the work objects, except
            # those that came later.
            self._delete_work(job_id)
        del self._lost[job_id]
        return withdrawn

    def _run_stage(self, claim: Claim) -> StageOutcome:
        """Run the claimed stage and record how it went."""
        if claim.overdue is not None:
            return self._fail(claim, _client_failure(_UNAVAILABLE[claim.overdue]()))
        if claim.attempt > MAX_ATTEMPTS:
            _log.error("Job %s: workers keep dying during %s", claim.job_id, claim.stage)
            return self._give_up(claim)
        run = {Stage.INGEST: self._ingest, Stage.PARSE: self._parse, Stage.EXPORT: self._export}
        try:
            with self._renewing(claim):
                outcome = run[claim.stage](claim)
            if outcome is StageOutcome.COMPLETED:
                _log.info("Job %s left the %s stage", claim.job_id, claim.stage)
            return outcome
        except ClaimLostError:
            raise
        except _StoppingError:
            self._claims.hand_back(claim)
            return StageOutcome.HANDED_BACK
        except _DependencyLostError as lost:
            engine_lost = lost.dependency is Dependency.ENGINE
            if engine_lost and claim.engine_losses + 1 >= MAX_ENGINE_LOSSES:
                _log.error(
                    "Job %s fails: the engine has gone down %d times while reading its document",
                    claim.job_id,
                    claim.engine_losses + 1,
                )
                return self._fail(claim, self._failure(claim, lost.error))
            mark_current_failed(lost.error.code)
            _log.warning(
                "Job %s: the %s went down during %s; the job waits for it",
                claim.job_id,
                lost.dependency,
                claim.stage,
                exc_info=lost.error,
                extra={"error_code": lost.error.code},
            )
            self._claims.wait_for(claim, lost.dependency)
            return StageOutcome.WAITING
        except Exception as exc:
            # A missing object is the service's fault, and its message would reveal the key.
            if isinstance(exc, OcrdError) and not isinstance(exc, ObjectNotFoundError):
                return self._fail(claim, self._failure(claim, exc))
            mark_current_failed(error_type(exc))
            self._dependencies.distrust()
            _log.exception(
                "Job %s: unexpected error during %s (attempt %d of %d)",
                claim.job_id,
                claim.stage,
                claim.attempt,
                MAX_ATTEMPTS,
            )
            if claim.attempt == MAX_ATTEMPTS:
                return self._give_up(claim)
            self._claims.retry_later(claim, seconds=RETRY_SECONDS[claim.attempt - 1])
            return StageOutcome.RETRIED

    def _give_up(self, claim: Claim) -> StageOutcome:
        """Stop trying: fail the job or, during export, only the output that was next."""
        if claim.stage is not Stage.EXPORT:
            return self._fail(claim, _INTERNAL_ERROR)
        remaining = self._claims.pending_outputs(claim)
        if remaining:
            self._claims.record_failed_output(claim, FailedOutput(remaining[0], _INTERNAL_ERROR))
        if len(remaining) > 1:
            self._claims.continue_export(claim)
            return StageOutcome.RETRIED
        return self._finish_export(claim)

    @contextmanager
    def _renewing(self, claim: Claim) -> Iterator[None]:
        """Renew the claim from a background thread while the block runs."""
        done = threading.Event()

        def renew() -> None:
            while not done.wait(_RENEW_SECONDS):
                try:
                    self._claims.renew(claim)
                except ClaimLostError:
                    return  # the stage finds out when it next records something
                except Exception:
                    _log.warning("Could not renew the claim on job %s", claim.job_id, exc_info=True)

        thread = threading.Thread(
            target=copy_context().run, args=(renew,), name="renew-claim", daemon=True
        )
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join()

    def _ingest(self, claim: Claim) -> StageOutcome:
        with self._storage.get(source_key(claim.source.id)) as stream:
            data = stream.read()
        max_pages = min(claim.max_pages or self._limits.max_pages, self._limits.max_pages)
        try:
            ingested, page_images = ingest_document(
                data,
                name=claim.source.filename or "upload",
                office_converter=self._office_converter,
                limits=replace(self._limits, max_pages=max_pages),
            )
        except OfficeConverterUnavailableError as exc:
            # Never the document's fault, so the job waits even if the converter already works
            # again. A worker for which it is optional runs without it on purpose.
            report = self._dependencies.check()
            if Dependency.OFFICE_CONVERTER in {*report.available, *report.unavailable}:
                raise _DependencyLostError(Dependency.OFFICE_CONVERTER, exc) from exc
            raise
        except InputLimitError as exc:
            if exc.code != "too_many_pages" or max_pages == self._limits.max_pages:
                raise
            raise InputLimitError(
                exc.code,
                f"The document has more than {max_pages} pages, the limit of the API key that"
                " submitted it. Split it, or ask an admin to raise the key's pages_per_document"
                " limit, which can be at most the API's OCRD_MAX_PAGES.",
            ) from None
        with packed(ingested, page_images) as bundle:
            self._storage.put(page_bundle_key(claim.job_id, claim.attempt), bundle)
        self._claims.finish_ingest(
            claim, pages_total=len(ingested.pages), release=__version__
        )
        return StageOutcome.COMPLETED

    def _parse(self, claim: Claim) -> StageOutcome:
        assert self._engine is not None, "checked when the worker was created"
        # Try the document again before settling for the pages that work.
        last_attempt = claim.attempt == MAX_ATTEMPTS
        reader: EnginePort = self._engine
        if last_attempt:
            reader = _PageIsolatingEngine(reader)
        engine = _WatchedEngine(reader, lambda: self._dependencies.is_down(Dependency.ENGINE))

        def on_page(pages_done: int) -> None:
            self._claims.report_progress(claim, pages_done)
            if self._stopping.is_set():
                raise _StoppingError

        with self._page_bundle(claim) as bundle:
            ingested = bundle.ingested
            recognized = recognize_document(
                ingested,
                bundle.page_image,
                engine=engine,
                language_hints=claim.language_hints,
                on_page=on_page,
                checkpoints=self._checkpoints(claim),
            )
        document = recognized.document
        reports = self._page_reports(claim, recognized)
        if recognized.failure is not None:
            error = _client_failure(recognized.failure)  # already logged with its page
            outcome = self._fail(claim, error, warnings=document.warnings, page_reports=reports)
        else:
            content = io.BytesIO(document.model_dump_json().encode())
            self._storage.put(parsed_document_key(claim.job_id, claim.attempt), content)
            self._claims.finish_parse(
                claim,
                warnings=document.warnings,
                page_reports=reports,
                pipeline_version=self._pipeline_version if _is_ours(claim) else None,
            )
            outcome = StageOutcome.COMPLETED
        metrics.pages_processed(document, _page_outcomes(ingested, recognized))
        return outcome

    def _export(self, claim: Claim) -> StageOutcome:
        assert claim.document_attempt is not None, "set when the job was parsed"
        if not _is_ours(claim):
            self._claims.forbid_reuse(claim)
        key = parsed_document_key(claim.job_id, claim.document_attempt)
        with self._storage.get(key) as stream:
            document = CanonicalDocument.model_validate_json(stream.read())
        with_figures = ArtifactKind.FIGURES in claim.outputs
        page_images: list[NormalizedPage] = []
        for kind in claim.pending_outputs:
            # Loaded only now, because they can be too big for the worker's memory, and
            # `_give_up` blames the output that was next.
            if not page_images and needs_page_images(kind, with_figures=with_figures):
                with self._page_bundle(claim) as bundle:
                    page_images = bundle.page_images()
            try:
                with _measured_export(kind):
                    files = export_artifact(
                        kind, document, page_images, with_figures=with_figures, pdfa=claim.pdfa
                    )
            except OcrdError as exc:
                failed = FailedOutput(kind, self._failure(claim, exc))
                self._claims.record_failed_output(claim, failed)
            except Exception:
                # Exporters depend only on the document, so trying again would not help.
                _log.exception("Job %s: unexpected error exporting %s", claim.job_id, kind)
                self._claims.record_failed_output(claim, FailedOutput(kind, _INTERNAL_ERROR))
            else:
                self._store(claim, kind, files)
                self._claims.record_export(claim, kind)
        return self._finish_export(claim)

    def _checkpoints(self, claim: Claim) -> JobCheckpoints | None:
        """The job's checkpoints; None if nobody could tell whether they can be used again."""
        if self._pipeline_version is None:
            return None
        return JobCheckpoints(
            self._storage,
            claim.job_id,
            attempt=claim.attempt,
            pages_done=claim.pages_done,
            pipeline_version=self._pipeline_version,
        )

    def _page_bundle(self, claim: Claim) -> AbstractContextManager[PageBundle]:
        assert claim.pages_attempt is not None, "set when the job was ingested"
        return unpacked(self._storage.get(page_bundle_key(claim.job_id, claim.pages_attempt)))

    def _store(self, claim: Claim, kind: ArtifactKind, files: Sequence[ArtifactFile]) -> None:
        artifacts = [self._artifact(claim, file) for file in files]
        self._claims.record_artifacts(claim, kind, artifacts)
        for artifact, file in zip(artifacts, files, strict=True):
            self._stored.append(artifact)
            self._storage.put(artifact.object_key, io.BytesIO(file.content))

    def _artifact(self, claim: Claim, file: ArtifactFile) -> Artifact:
        # The ID follows from the job and file name, so a repeated export replaces the same
        # objects instead of leaving the first ones behind.
        name = f"{claim.job_id}/{file.kind}/{file.filename}"
        artifact_id = f"art_{hashlib.sha256(name.encode()).hexdigest()[:32]}"
        return Artifact(
            id=artifact_id,
            job_id=claim.job_id,
            object_id=artifact_id,
            kind=file.kind,
            filename=file.filename,
            content_type=file.content_type,
            size_bytes=len(file.content),
            sha256=hashlib.sha256(file.content).hexdigest(),
            created_at=datetime.now(UTC),
            expires_at=claim.expires_at,
        )

    def _finish_export(self, claim: Claim) -> StageOutcome:
        status = self._claims.finish_export(claim)
        self._delete_work(claim.job_id, ended=True)
        if status is not JobStatus.FAILED:
            return StageOutcome.COMPLETED
        mark_current_failed("no_output")
        _log.info("Job %s failed during %s: no output was produced", claim.job_id, claim.stage)
        return StageOutcome.FAILED

    def _fail(
        self,
        claim: Claim,
        error: Failure,
        *,
        warnings: Sequence[str] = (),
        page_reports: Sequence[PageReport] = (),
    ) -> StageOutcome:
        self._claims.fail(claim, error, warnings=warnings, page_reports=page_reports)
        mark_current_failed(error.code)
        metrics.limit_rejection(error.code)
        _log.info(
            "Job %s failed during %s: %s",
            claim.job_id,
            claim.stage,
            error.code,
            extra={"error_code": error.code},
        )
        self._delete_work(claim.job_id, ended=True)
        return StageOutcome.FAILED

    def _delete_work(self, job_id: str, *, ended: bool = False) -> None:
        """As :meth:`_delete`, for what the stages passed on and the checkpoints.

        ``ended`` says that this worker finished the job, so that nobody can add to them.
        """
        try:
            delete_work(self._storage, job_id)
            if ended:
                self._claims.forget_work(job_id)
        except Exception:
            _log.warning("Could not delete the work objects of job %s", job_id, exc_info=True)
            metrics.gc_failed(metrics.GcKind.FILE)

    def _delete(self, keys: Sequence[str]) -> None:
        """Delete objects that are no longer needed; a failure leaves them for garbage collection."""
        for key in keys:
            try:
                self._storage.delete(key)
            except Exception:
                _log.warning("Could not delete %s", key, exc_info=True)
                metrics.gc_failed(metrics.GcKind.FILE)

    def _failure(self, claim: Claim, exc: OcrdError) -> Failure:
        """What to tell the client about ``exc``, which is logged if it is for the operator."""
        if _service_fault_message(exc) is not None:
            self._dependencies.distrust()  # before taking another job that could fail the same way
            _log.error(
                "Job %s: %s during %s",
                claim.job_id,
                exc.code,
                claim.stage,
                exc_info=exc,  # the formatter leaves out messages that can quote the document
                extra={"error_code": exc.code},
            )
        return _client_failure(exc)

    def _page_reports(self, claim: Claim, recognized: RecognizedDocument) -> list[PageReport]:
        errors = {item.index: self._failure(claim, item.error) for item in recognized.page_errors}
        return [
            PageReport(page.index + 1, tuple(page.warnings), errors.get(page.index))
            for page in recognized.document.pages
            if page.warnings
        ]


class _WatchedEngine:
    """Tells an engine that went down, which ends the parse, from one that failed on a page."""

    def __init__(self, engine: EnginePort, is_down: Callable[[], bool]) -> None:
        self._engine = engine
        self._is_down = is_down

    def parse(self, request: EngineRequest) -> EngineResult:
        try:
            return self._engine.parse(request)
        except EngineUnavailableError as exc:
            if self._is_down():
                raise _DependencyLostError(Dependency.ENGINE, exc) from exc
            raise


class _PageIsolatingEngine:
    """Turns an engine's unexpected errors into expected ones, which cost only their page."""

    def __init__(self, engine: EnginePort) -> None:
        self._engine = engine

    def parse(self, request: EngineRequest) -> EngineResult:
        try:
            return self._engine.parse(request)
        except OcrdError:
            raise
        except Exception as exc:
            _log.exception("Unexpected error in the engine; giving up on the page")
            message = "The page could not be read because of an unexpected error."
            raise UnexpectedEngineError(message) from exc


def _service_fault_message(exc: OcrdError) -> str | None:
    """What clients get to read about an error that says nothing about the document."""
    return next((message for kind, message in SERVICE_FAULTS.items() if isinstance(exc, kind)), None)


def _client_failure(exc: OcrdError) -> Failure:
    message = _service_fault_message(exc)
    if message is None:
        return Failure(exc.code, str(exc))
    return Failure(exc.code, f"{message} Contact the operator if this keeps happening.")


def _pipeline_version(engine: InstrumentedEngine | None) -> str | None:
    """What this worker parses with.

    None if the engine does not say which version it is. Its results are then never reused.
    """
    if engine is None or engine.version is None:
        return None
    return pipeline_version(__version__, engine.name, engine.version)


def _is_ours(claim: Claim) -> bool:
    """Whether this release also ingested the document.

    The parse stage records a pipeline version only then. So if it is true of the export stage
    as well, one release made the whole result.
    """
    return claim.ingest_release == __version__


def _can_recover(report: Report) -> bool:
    """Whether what every stage needs is available, though perhaps not what one needs."""
    return report.unavailable <= _NEEDED_BY.keys()


def _can_run(stage: Stage, report: Report) -> bool:
    return all(_NEEDED_BY.get(name, stage) is not stage for name in report.unavailable)


def _page_outcomes(ingested: IngestedDocument, recognized: RecognizedDocument) -> list[str]:
    """How each page was read, as the metrics name it."""
    failed = {item.index for item in recognized.page_errors}
    return [
        "native"
        if page.native_blocks
        else "blank"
        if page.blank
        else "failed"
        if index in failed
        else "ocr"
        for index, page in enumerate(ingested.pages)
    ]


def _measured_export(kind: ArtifactKind) -> AbstractContextManager[None]:
    def record(outcome: str, seconds: float) -> None:
        metrics.output_exported(kind.value, outcome, seconds)

    return measured(Span.DOCUMENT_EXPORT, {Attribute.OUTPUT: kind.value}, record)
