"""Rendering the web UI's pages: the templates, how they show values, and the error pages."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from jinja2 import Environment, PackageLoader, StrictUndefined
from markupsafe import Markup
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response
from starlette.templating import Jinja2Templates
from starlette.types import ASGIApp, Receive, Scope, Send

from ..api_connection import ApiError, MalformedIdError
from ..limits import format_bytes
from .forms import FormTooLargeError

LABELS: Mapping[str, str] = {
    "txt": "Text",
    "markdown": "Markdown",
    "json": "JSON",
    "pdf_searchable": "Searchable PDF",
    "pdf_reflowed": "Reflowed PDF",
    "figures": "Figures",
    "queued": "Queued",
    "running": "Running",
    "completed": "Completed",
    "partially_completed": "Partially completed",
    "failed": "Failed",
    "cancelled": "Cancelled",
    "ingest": "preparing pages",
    "parse": "reading pages",
    "export": "writing outputs",
    "engine": "waiting until the OCR engine is available again",
    "office_converter": "waiting until Word documents can be converted again",
}
"""How pages name the API's artifact kinds, job statuses, job stages and what a job waits for."""


_NO_SUCH_PAGE = "There is no such page."


def _when(value: str) -> Markup:
    """An API timestamp, to the second and in UTC."""
    at = datetime.fromisoformat(value).astimezone(UTC)
    return Markup('<time datetime="{}">{}</time>').format(value, f"{at:%Y-%m-%d %H:%M:%S} UTC")


_environment = Environment(
    loader=PackageLoader("ocrd_v2.web"),
    autoescape=True,
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)
_environment.filters["when"] = _when
_environment.filters["size"] = format_bytes
_environment.filters["label"] = lambda name: LABELS.get(name, name)
_templates = Jinja2Templates(env=_environment)


class UiError(Exception):
    """A problem that the web UI itself reports. Those that the API reports are ``ApiError``s."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def render(request: Request, template: str, status: int = 200, **context: Any) -> Response:
    return _templates.TemplateResponse(request, template, context, status_code=status)


def render_problem(
    request: Request, template: str, problem: ApiError | UiError | None, **context: Any
) -> Response:
    """A page that also shows ``problem``, if there is one, and is answered with its status."""
    status = 200 if problem is None else problem.status
    response = render(request, template, status, problem=problem, **context)
    if isinstance(problem, ApiError) and problem.retry_after is not None:
        response.headers["Retry-After"] = problem.retry_after
    return response


def error_page(
    request: Request, problem: ApiError | UiError, *, request_id: str | None = None
) -> Response:
    """A page with nothing but ``problem``. It names the request, unless the API named its own."""
    # Health probes and scrapes have no ID.
    request_id = request_id or getattr(request.state, "request_id", None)
    return render_problem(request, "error.html", problem, request_id=request_id)


def unexpected_error_page(request_id: str) -> ASGIApp:
    """The answer to a request that failed with an error no handler knows."""

    async def answer(scope: Scope, receive: Receive, send: Send) -> None:
        problem = UiError(500, "The web UI could not answer because of an unexpected error.")
        response = error_page(Request(scope), problem, request_id=request_id)
        await response(scope, receive, send)

    return answer


async def _known_error(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, ApiError | UiError)
    return error_page(request, exc)


async def _malformed_id(request: Request, exc: Exception) -> Response:
    # It comes from the address of the page, and whoever followed a broken link typed no ID.
    return error_page(request, UiError(404, _NO_SUCH_PAGE))


async def _http_error(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, HTTPException)
    message = _NO_SUCH_PAGE if exc.status_code == 404 else f"{exc.detail}."
    response = error_page(request, UiError(exc.status_code, message))
    response.headers.update(exc.headers or {})
    return response


async def _form_too_large(request: Request, exc: Exception) -> Response:
    return error_page(request, UiError(413, "The form is too large."))


async def _client_disconnected(request: Request, exc: Exception) -> Response:
    # Nobody receives this; it keeps a form that broke off from counting as an error of the UI.
    problem = UiError(400, "The connection closed before the form had arrived.")
    return error_page(request, problem)


EXCEPTION_HANDLERS: Mapping[Any, Any] = {
    ApiError: _known_error,
    MalformedIdError: _malformed_id,
    UiError: _known_error,
    HTTPException: _http_error,
    FormTooLargeError: _form_too_large,
    ClientDisconnect: _client_disconnected,
}
