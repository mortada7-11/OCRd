"""The web UI's job pages: upload, the job list, progress, previews, downloads and removal."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from typing import Any, BinaryIO

from markupsafe import Markup
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData, UploadFile
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response, StreamingResponse
from starlette.routing import Route

from ..api_connection import ApiError
from ..limits import MIB, format_bytes
from .api_client import ApiClient, api_of
from .forms import FormTooLargeError, read_form, text, texts
from .pages import UiError, render, render_problem
from .preview import MarkdownPreviews, NotRenderedError

_log = logging.getLogger(__name__)

OUTPUTS = ("txt", "markdown", "json", "pdf_searchable", "pdf_reflowed", "figures")
LANGUAGES = (("fra", "French"), ("ara", "Arabic"), ("eng", "English"))
PREVIEW_BYTES = 256 << 10
"""How much of an artifact a preview shows."""

_CHUNK_BYTES = 1 << 16


@dataclass(frozen=True, slots=True)
class _Submission:
    """What the upload form holds, apart from the file."""

    outputs: tuple[str, ...] = ("txt", "markdown", "pdf_searchable")
    language_hints: tuple[str, ...] = ()
    pdfa: bool = False
    source_id: str = ""
    """The document, if it was uploaded already but its job was refused."""
    filename: str = ""

    @classmethod
    def of(cls, form: FormData) -> _Submission:
        return cls(
            outputs=tuple(texts(form, "outputs")),
            language_hints=tuple(texts(form, "language_hints")),
            pdfa=bool(text(form, "pdfa")),
            source_id=text(form, "source_id"),
            filename=text(form, "filename"),
        )


async def _upload_page(request: Request) -> Response:
    return _upload_form(request, _Submission(), await _max_upload_bytes(api_of(request)))


async def _max_upload_bytes(api: ApiClient) -> int:
    limit: int = (await api.own_key())["limits"]["upload_bytes"]
    return limit


def _upload_form(
    request: Request,
    submission: _Submission,
    max_bytes: int,
    problem: ApiError | UiError | None = None,
) -> Response:
    return render_problem(
        request,
        "upload.html",
        problem,
        submission=submission,
        max_bytes=max_bytes,
        outputs=OUTPUTS,
        languages=LANGUAGES,
    )


async def _submit(request: Request) -> Response:
    """Upload the file through the API and submit a job for it."""
    api = api_of(request)
    max_bytes = await _max_upload_bytes(api)
    submission = _Submission()
    problem: ApiError | UiError
    try:
        # The API decides exactly; this only stops reading what is certainly too large.
        async with read_form(request, max_bytes=max_bytes + MIB) as form:
            submission = _Submission.of(form)
            if not submission.outputs:
                raise UiError(422, "Choose at least one output.")
            file = form.get("file")
            if isinstance(file, UploadFile) and file.filename:
                if submission.source_id:
                    await _try_to_delete(api, "sources", submission.source_id)
                submission = replace(submission, source_id="", filename=file.filename)
                submission = replace(submission, source_id=await _upload(api, file))
            elif not submission.source_id:
                raise UiError(422, "Choose a file.")
            job = await api.post(
                "jobs",
                json={
                    "source_id": submission.source_id,
                    "outputs": submission.outputs,
                    "language_hints": submission.language_hints,
                    "pdfa": submission.pdfa,
                },
            )
    except FormTooLargeError:
        problem = UiError(413, f"The file is larger than the {format_bytes(max_bytes)} limit.")
    except (ApiError, UiError) as exc:
        problem = exc
        if isinstance(exc, ApiError) and exc.code == "source_not_found":
            submission = replace(submission, source_id="", filename="")
    else:
        return RedirectResponse(f"/jobs/{job['id']}", status_code=303)
    return _upload_form(request, submission, max_bytes, problem)


async def _upload(api: ApiClient, file: UploadFile) -> str:
    """Send ``file`` through the API's upload flow and return its source ID.

    An upload that fails is deleted, so that it does not use up the storage quota of the key,
    which everyone who uses the web UI shares.
    """
    size = file.size or 0
    if not size:
        raise UiError(422, "The file is empty.")
    digest = await run_in_threadpool(_sha256, file.file)
    upload = await api.post(
        "uploads", json={"filename": file.filename, "size_bytes": size, "sha256": digest}
    )
    await file.seek(0)
    try:
        await api.put_file("uploads", upload["id"], "content", content=_chunks(file), size=size)
        source_id: str = (await api.post("uploads", upload["id"], "finalize"))["id"]
    except ApiError:
        await _discard_upload(api, upload["id"])
        raise
    return source_id


async def _discard_upload(api: ApiClient, upload_id: str) -> None:
    """Delete an upload, or the source that it became if only the answer to its finalize was lost."""
    if await _try_to_delete(api, "uploads", upload_id) != "upload_finalized":
        return
    try:
        source = await api.post("uploads", upload_id, "finalize")  # returns the same source again
    except ApiError as exc:
        _log.warning("Could not find the source of uploads/%s: %s", upload_id, exc.code)
    else:
        await _try_to_delete(api, "sources", source["id"])


async def _try_to_delete(api: ApiClient, *path: str) -> str | None:
    """Delete an upload or source that nobody needs. If that fails, it is left to expire.

    Returns the code of the error, if there was one.
    """
    try:
        await api.delete(*path)
    except ApiError as exc:
        _log.warning("Could not delete %s: %s", "/".join(path), exc.code)
        return exc.code
    return None


def _sha256(file: BinaryIO) -> str:
    file.seek(0)
    digest = hashlib.sha256()
    while chunk := file.read(1 << 20):
        digest.update(chunk)
    return digest.hexdigest()


async def _chunks(file: UploadFile) -> AsyncIterator[bytes]:
    while chunk := await file.read(_CHUNK_BYTES):
        yield chunk


async def _list_jobs(request: Request) -> Response:
    api = api_of(request)
    cursor = request.query_params.get("cursor")
    page = await api.get("jobs", params={"cursor": cursor} if cursor else None)
    keys = await api.keys()
    return render(
        request,
        "jobs.html",
        jobs=page["jobs"],
        next_cursor=page["next_cursor"],
        key_names={key["id"]: key["name"] for key in keys},
    )


async def _show_job(request: Request, problem: ApiError | None = None) -> Response:
    api, job_id = api_of(request), request.path_params["job_id"]
    job = await api.get("jobs", job_id)
    artifacts = await _artifacts(api, job_id) if job["finished_at"] else []
    return render_problem(request, "job.html", problem, job=job, artifacts=artifacts)


async def _job_page(request: Request) -> Response:
    return await _show_job(request)


async def _cancel(request: Request) -> Response:
    job_id = request.path_params["job_id"]
    try:
        await api_of(request).post("jobs", job_id, "cancel")
    except ApiError as exc:
        if exc.code != "job_finished":
            raise
        return await _show_job(request, exc)  # it finished meanwhile, so there may be results
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


async def _delete(request: Request) -> Response:
    await api_of(request).delete("jobs", request.path_params["job_id"])
    return RedirectResponse("/jobs", status_code=303)


async def _progress(request: Request) -> Response:
    """The part of the job page that ``static/app.js`` renews while the job runs."""
    job = await api_of(request).get("jobs", request.path_params["job_id"])
    return render(request, "progress.html", job=job)


async def _artifacts(api: ApiClient, job_id: str) -> list[dict[str, Any]]:
    artifacts: list[dict[str, Any]] = (await api.get("jobs", job_id, "artifacts"))["artifacts"]
    return artifacts


async def _download(request: Request) -> Response:
    job_id, artifact_id = request.path_params["job_id"], request.path_params["artifact_id"]
    answer = await api_of(request).open("jobs", job_id, "artifacts", artifact_id, "content")

    async def content() -> AsyncIterator[bytes]:
        try:
            async for chunk in answer.aiter_raw():
                yield chunk
        finally:
            await answer.aclose()

    headers = {
        name: answer.headers[name]
        for name in ("Content-Type", "Content-Length")
        if name in answer.headers
    }
    headers["Content-Disposition"] = answer.headers.get("Content-Disposition", "attachment")
    return StreamingResponse(content(), headers=headers)


async def _preview(request: Request) -> Response:
    api = api_of(request)
    job_id, artifact_id = request.path_params["job_id"], request.path_params["artifact_id"]
    artifacts = await _artifacts(api, job_id)
    artifact = next((item for item in artifacts if item["id"] == artifact_id), None)
    if artifact is None or artifact["kind"] not in ("txt", "markdown"):
        raise UiError(404, "This job has no such file to preview.")
    content, truncated = await _beginning(api, job_id, artifact_id)
    markdown: Markup | None = None
    as_text_because = ""
    if artifact["kind"] == "markdown":
        figures = {
            f"figures/{item['filename']}": f"/jobs/{job_id}/artifacts/{item['id']}/content"
            for item in artifacts
            if item["kind"] == "figures"
        }
        previews: MarkdownPreviews = request.app.state.previews
        try:
            markdown = await previews.render(content, figures)
        except NotRenderedError as exc:
            as_text_because = str(exc)
    return render(
        request,
        "preview.html",
        job_id=job_id,
        artifact=artifact,
        content=content,
        markdown=markdown,
        as_text_because=as_text_because,
        truncated=truncated,
    )


async def _beginning(api: ApiClient, job_id: str, artifact_id: str) -> tuple[str, bool]:
    """The first ``PREVIEW_BYTES`` of a text artifact, to the end of a line, and whether there
    is more."""
    content, truncated = await api.beginning(
        "jobs", job_id, "artifacts", artifact_id, "content", max_bytes=PREVIEW_BYTES
    )
    if truncated:
        content = content[: content.rfind(b"\n") + 1] or content
    return content.decode("utf-8", "ignore"), truncated


routes = [
    Route("/upload", _upload_page),
    Route("/upload", _submit, methods=["POST"]),
    Route("/jobs", _list_jobs),
    Route("/jobs/{job_id}", _job_page),
    Route("/jobs/{job_id}/progress", _progress),
    Route("/jobs/{job_id}/cancel", _cancel, methods=["POST"]),
    Route("/jobs/{job_id}/delete", _delete, methods=["POST"]),
    Route("/jobs/{job_id}/artifacts/{artifact_id}/content", _download),
    Route("/jobs/{job_id}/artifacts/{artifact_id}/preview", _preview),
]
