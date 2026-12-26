"""Job routes: submit (``parse`` scope), follow, list and download (``read`` scope), and
cancel and delete (``delete`` scope)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from typing import Annotated, BinaryIO

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import (
    AnyHttpUrl,
    BaseModel,
    Field,
    SecretStr,
    ValidationInfo,
    field_validator,
)
from pydantic_core import PydanticCustomError

from ..api_keys import ApiKey, Scope
from ..artifacts import ArtifactKind
from ..job_queue import Stage
from ..job_records import (
    Artifact,
    FailedOutput,
    Failure,
    Job,
    JobStatus,
    PageReport,
    Webhook,
    check_webhook_url,
    signing_key,
)
from ..jobs import (
    CURSOR_PATTERN,
    IDEMPOTENCY_KEY_PATTERN,
    MAX_PRESIGNED_DOWNLOAD_SECONDS,
    MIN_PRESIGNED_DOWNLOAD_SECONDS,
    JobService,
    check_pdfa,
)
from ..retention import Retention
from ..telemetry.health import Dependency
from .auth import require_scope
from .errors import (
    ARTIFACT_NOT_FOUND,
    ARTIFACT_PRESIGN_RESPONSES,
    AUTH_RESPONSES,
    JOB_CANCEL_RESPONSES,
    JOB_NOT_FOUND,
    JOB_SUBMIT_RESPONSES,
    Responses,
)
from .presigned import PresignedRequestOut, uncached

router = APIRouter(prefix="/v1/jobs", tags=["jobs"], responses=AUTH_RESPONSES)

_CHUNK_BYTES = 1 << 16
_FILE_RESPONSE: Responses = {
    200: {
        "description": "The file, as an attachment with the artifact's content type.",
        "content": {
            "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
        },
    }
}


def job_service(request: Request) -> JobService:
    service: JobService = request.app.state.jobs
    return service


def retention_service(request: Request) -> Retention:
    service: Retention = request.app.state.retention
    return service


Jobs = Annotated[JobService, Depends(job_service)]
JobRetention = Annotated[Retention, Depends(retention_service)]
ParseKey = Annotated[ApiKey, require_scope(Scope.PARSE)]
ReadKey = Annotated[ApiKey, require_scope(Scope.READ)]
DeleteKey = Annotated[ApiKey, require_scope(Scope.DELETE)]

LanguageHint = Annotated[str, Field(pattern=r"^[A-Za-z]{2,3}$")]


def _invalid(reason: str) -> PydanticCustomError:
    """A validation error with this message. Pydantic puts "Value error, " before a ValueError's."""
    return PydanticCustomError("invalid_value", "{reason}", {"reason": reason})


class WebhookIn(BaseModel):
    """Where to announce that the job has finished."""

    url: AnyHttpUrl = Field(
        description=(
            "An `http` or `https` URL without a user name or password. It receives a signed POST"
            " request when the job finishes. Internal addresses work only if the operator allows them."
        ),
    )
    secret: SecretStr = Field(
        description=(
            "The key that signs the requests: `whsec_` and the base64 of 24 to 64 random bytes."
            " It is never returned, and forgotten once the webhook is delivered or given up."
        ),
    )

    @field_validator("url")
    @classmethod
    def _check_url(cls, url: AnyHttpUrl) -> AnyHttpUrl:
        try:
            check_webhook_url(str(url))
        except ValueError as exc:
            raise _invalid(str(exc)) from None
        return url

    @field_validator("secret")
    @classmethod
    def _check_secret(cls, secret: SecretStr) -> SecretStr:
        try:
            signing_key(secret.get_secret_value())
        except ValueError as exc:
            raise _invalid(str(exc)) from None
        return secret

    def to_webhook(self) -> Webhook:
        return Webhook(str(self.url), self.secret.get_secret_value())


class SubmitJob(BaseModel):
    source_id: str = Field(description="The source document, from finalizing an upload.")
    outputs: list[ArtifactKind] = Field(
        min_length=1,
        description=(
            "The outputs to produce; nothing else is stored. `figures` stores each figure as a"
            " PNG, so it can have no files, and makes `markdown` link to them as"
            " `figures/<filename>`."
        ),
    )
    language_hints: list[LanguageHint] = Field(
        default=[],
        max_length=10,
        description="Languages to expect, as ISO 639 codes such as `fra`, `ara` or `eng`.",
    )
    pdfa: bool = Field(
        default=False,
        description=(
            "Make the `pdf_searchable` output a PDF/A-2b file, for archiving. Needs that output in"
            " `outputs`. If the file cannot conform, the output fails with `export_failed`."
        ),
    )
    webhook: WebhookIn | None = Field(
        default=None,
        description=(
            "Announce the end of the job to this URL, whether it completed, failed or was"
            " cancelled."
        ),
    )

    @field_validator("pdfa")
    @classmethod
    def _needs_the_searchable_pdf(cls, pdfa: bool, info: ValidationInfo) -> bool:
        if "outputs" in info.data:  # missing if it is itself invalid
            try:
                check_pdfa(pdfa, info.data["outputs"])
            except ValueError as exc:
                raise _invalid(str(exc)) from None
        return pdfa


class FailureOut(BaseModel):
    code: str = Field(description="Stable machine-readable error code.")
    message: str

    @classmethod
    def of(cls, failure: Failure) -> FailureOut:
        return cls(code=failure.code, message=failure.message)


class ProgressOut(BaseModel):
    pages_total: int | None = Field(description="Null until the document has been ingested.")
    pages_done: int = Field(description="Pages read so far.")


class PageReportOut(BaseModel):
    """A page with warnings."""

    page: int = Field(description="Page number, starting at 1.")
    warnings: list[str]
    error: FailureOut | None = Field(
        description="Why the page could not be read, or null if it could."
    )

    @classmethod
    def of(cls, report: PageReport) -> PageReportOut:
        return cls(
            page=report.page,
            warnings=list(report.warnings),
            error=None if report.error is None else FailureOut.of(report.error),
        )


class FailedOutputOut(BaseModel):
    """A requested output that could not be produced."""

    output: ArtifactKind
    error: FailureOut

    @classmethod
    def of(cls, failed: FailedOutput) -> FailedOutputOut:
        return cls(output=failed.output, error=FailureOut.of(failed.error))


class JobOut(BaseModel):
    """A parsing job."""

    id: str
    key_id: str = Field(description="The API key that owns the job.")
    source_id: str
    filename: str | None = Field(description="The source's file name, if it was declared.")
    outputs: list[ArtifactKind]
    language_hints: list[str]
    pdfa: bool = Field(description="Whether `pdf_searchable` was requested as PDF/A-2b.")
    webhook_url: str | None = Field(
        description="Where the end of the job is announced; see `/v1/webhook-deliveries`."
    )
    status: JobStatus = Field(
        description=(
            "`queued` and `running` jobs are unfinished. `completed`: every page and output"
            " succeeded. `partially_completed`: some pages (`page_reports`) or outputs"
            " (`failed_outputs`) failed, and the artifacts hold the rest. `failed`: nothing"
            " was produced; see `error`. `cancelled`: stopped on request, without results."
        )
    )
    stage: Stage = Field(
        description="The stage running or waiting to run, or the last one of a finished job."
    )
    waiting_for: Dependency | None = Field(
        description=(
            "`engine` or `office_converter` if that went down while the stage ran. The job is"
            " still `running`, and the stage starts again once it is available. The job fails after"
            " an hour of waiting, or when the engine goes down for the third time. Otherwise null."
        )
    )
    progress: ProgressOut
    error: FailureOut | None = Field(description="Why the job failed, if it did.")
    warnings: list[str] = Field(description="Warnings about the whole document.")
    page_reports: list[PageReportOut] = Field(description="The pages with warnings, in order.")
    failed_outputs: list[FailedOutputOut]
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    expires_at: datetime = Field(
        description=(
            "When the job and its artifacts are deleted. Fixed when the job is submitted, and"
            " never later than its source's. Sooner if it reuses an earlier result, which is not"
            " kept for longer because of that."
        )
    )

    @classmethod
    def of(cls, job: Job) -> JobOut:
        return cls(
            id=job.id,
            key_id=job.key_id,
            source_id=job.source_id,
            filename=job.filename,
            outputs=list(job.outputs),
            language_hints=list(job.language_hints),
            pdfa=job.pdfa,
            webhook_url=job.webhook_url,
            status=job.status,
            stage=job.stage,
            waiting_for=job.waiting_for,
            progress=ProgressOut(pages_total=job.pages_total, pages_done=job.pages_done),
            error=None if job.error is None else FailureOut.of(job.error),
            warnings=list(job.warnings),
            page_reports=[PageReportOut.of(report) for report in job.page_reports],
            failed_outputs=[FailedOutputOut.of(failed) for failed in job.failed_outputs],
            created_at=job.created_at,
            started_at=job.started_at,
            finished_at=job.finished_at,
            expires_at=job.expires_at,
        )


class JobList(BaseModel):
    jobs: list[JobOut]
    next_cursor: str | None = Field(
        description="Pass as `cursor` to get the next jobs; null when there are no more."
    )


class ArtifactOut(BaseModel):
    """A file a job produced."""

    id: str
    kind: ArtifactKind
    filename: str
    content_type: str
    size_bytes: int
    sha256: str
    created_at: datetime
    expires_at: datetime = Field(description="When the file is deleted; download it before then.")

    @classmethod
    def of(cls, artifact: Artifact) -> ArtifactOut:
        return cls(
            id=artifact.id,
            kind=artifact.kind,
            filename=artifact.filename,
            content_type=artifact.content_type,
            size_bytes=artifact.size_bytes,
            sha256=artifact.sha256,
            created_at=artifact.created_at,
            expires_at=artifact.expires_at,
        )


class ArtifactList(BaseModel):
    artifacts: list[ArtifactOut]


@router.post(
    "",
    status_code=202,
    responses=JOB_SUBMIT_RESPONSES,
    summary="Submit a document for parsing",
    description=(
        "Queues a job and returns it at once. Poll the URL in the `Location` header, which"
        " requires `read`, until `finished_at` is set. If the service still has the result of an"
        " identical job, the new one is `completed` at once and expires with that result."
        " Requires `parse`."
    ),
)
def submit_job(
    body: SubmitJob,
    response: Response,
    jobs: Jobs,
    key: ParseKey,
    idempotency_key: Annotated[
        str | None,
        Header(
            alias="Idempotency-Key",
            pattern=IDEMPOTENCY_KEY_PATTERN,
            description=(
                "A value of your choice, such as a UUID, that makes it safe to retry: the same"
                " API key gets the original job again, as it is now, until that job is deleted"
                " or expires. A cancelled job is not started again. A retry can name a new upload"
                " of the same file, and its webhook secret is ignored. Up to 255 visible ASCII"
                " characters."
            ),
        ),
    ] = None,
) -> JobOut:
    job = jobs.submit(
        key,
        source_id=body.source_id,
        outputs=body.outputs,
        language_hints=body.language_hints,
        pdfa=body.pdfa,
        webhook=None if body.webhook is None else body.webhook.to_webhook(),
        idempotency_key=idempotency_key,
    )
    response.headers["Location"] = f"{router.prefix}/{job.id}"
    return JobOut.of(job)


@router.get(
    "",
    summary="List jobs",
    description="The key's own jobs, or every job for an admin key, newest first. Requires `read`.",
)
def list_jobs(
    jobs: Jobs,
    key: ReadKey,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[
        str | None, Query(pattern=CURSOR_PATTERN, description="`next_cursor` of the previous page.")
    ] = None,
) -> JobList:
    page = jobs.list(key, limit=limit, cursor=cursor)
    return JobList(jobs=[JobOut.of(job) for job in page.jobs], next_cursor=page.next_cursor)


@router.get(
    "/{job_id}",
    responses=JOB_NOT_FOUND,
    summary="Get a job's status and progress",
    description="The job, with its page-level progress, warnings and errors. Requires `read`.",
)
def get_job(job_id: str, jobs: Jobs, key: ReadKey) -> JobOut:
    return JobOut.of(jobs.get(key, job_id))


@router.post(
    "/{job_id}/cancel",
    responses=JOB_CANCEL_RESPONSES,
    summary="Cancel a job",
    description=(
        "Stops a queued or running job; one that is being read stops after the current page. It"
        " has no artifacts, but its source can be submitted again. Cancelling a cancelled job"
        " changes nothing. Requires `delete`."
    ),
)
def cancel_job(job_id: str, retention: JobRetention, key: DeleteKey) -> JobOut:
    return JobOut.of(retention.cancel(key, job_id))


@router.delete(
    "/{job_id}",
    status_code=204,
    responses=JOB_NOT_FOUND,
    summary="Delete a job",
    description=(
        "Deletes the job, its artifacts and its webhook deliveries at once, whether it has"
        " finished or not. Its source is deleted too, unless another job uses it."
        " Requires `delete`."
    ),
)
def delete_job(job_id: str, retention: JobRetention, key: DeleteKey) -> None:
    retention.delete(key, job_id)


@router.get(
    "/{job_id}/artifacts",
    responses=JOB_NOT_FOUND,
    summary="List a job's artifacts",
    description="The files the job produced; none until it has finished. Requires `read`.",
)
def list_artifacts(job_id: str, jobs: Jobs, key: ReadKey) -> ArtifactList:
    return ArtifactList(artifacts=[ArtifactOut.of(item) for item in jobs.artifacts(key, job_id)])


@router.get(
    "/{job_id}/artifacts/{artifact_id}/content",
    response_class=StreamingResponse,
    responses=ARTIFACT_NOT_FOUND | _FILE_RESPONSE,
    summary="Download an artifact",
    description="The file's content, as an attachment. Requires `read`.",
)
def download_artifact(
    job_id: str, artifact_id: str, jobs: Jobs, key: ReadKey
) -> StreamingResponse:
    artifact, content = jobs.open_artifact(key, job_id, artifact_id)
    return StreamingResponse(
        _chunks(content),
        media_type=artifact.content_type,
        headers={
            "Content-Length": str(artifact.size_bytes),
            "Content-Disposition": artifact.content_disposition,
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post(
    "/{job_id}/artifacts/{artifact_id}/presigned-url",
    responses=ARTIFACT_PRESIGN_RESPONSES,
    summary="Get a URL for downloading an artifact straight from storage",
    description=(
        "Returns a request that downloads the file, as an attachment, without passing it through"
        " the API. Only available when the service uses S3-compatible storage. Requires `read`."
    ),
)
def presign_artifact(
    job_id: str,
    artifact_id: str,
    response: Response,
    jobs: Jobs,
    key: ReadKey,
    expires_in: Annotated[
        int,
        Query(
            ge=MIN_PRESIGNED_DOWNLOAD_SECONDS,
            le=MAX_PRESIGNED_DOWNLOAD_SECONDS,
            description=(
                "How many seconds the URL works for. It stops sooner if the artifact expires."
            ),
        ),
    ] = MIN_PRESIGNED_DOWNLOAD_SECONDS,
) -> PresignedRequestOut:
    presigned = jobs.presign_artifact(key, job_id, artifact_id, seconds=expires_in)
    return uncached(response, PresignedRequestOut.of(presigned))


def _chunks(content: BinaryIO) -> Iterator[bytes]:
    with content:
        while chunk := content.read(_CHUNK_BYTES):
            yield chunk
