"""The web UI's application factory, its settings, and its health and metrics routes."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx2
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from ..api_connection import check_api_url
from ..api_tokens import is_token
from ..errors import ConfigurationError
from ..limits import boolean_from_env
from ..secret_settings import secret_from_env
from ..telemetry import metrics
from ..telemetry.health import ALIVE, LIVENESS_PATH, METRICS_PATH, READINESS_PATH
from ..telemetry.request_telemetry import RequestTelemetry
from . import access, jobs, keys
from .api_client import ApiClient, api_of
from .pages import EXCEPTION_HANDLERS, unexpected_error_page
from .preview import MarkdownPreviews

MIN_PASSWORD_LENGTH = 12


@dataclass(frozen=True, slots=True)
class WebSettings:
    """Web UI configuration; :meth:`from_env` reads it from ``OCRD_WEB_*`` variables."""

    api_url: str
    """Where the web UI reaches the HTTP API (``OCRD_WEB_API_URL``)."""
    api_key: str = field(repr=False)
    """Token of the admin API key the UI works with (``OCRD_WEB_API_KEY`` or
    ``OCRD_WEB_API_KEY_FILE``). It owns the UI's jobs."""
    admin_password: str = field(repr=False)
    """Password of the only login (``OCRD_WEB_ADMIN_PASSWORD`` or
    ``OCRD_WEB_ADMIN_PASSWORD_FILE``)."""
    admin_username: str = "admin"
    """User name of the only login (``OCRD_WEB_ADMIN_USERNAME``)."""
    cookie_secure: bool = True
    """Whether browsers send the session cookie only over HTTPS and to localhost
    (``OCRD_WEB_COOKIE_SECURE``)."""

    def __post_init__(self) -> None:
        check_api_url(self.api_url, "OCRD_WEB_API_URL")
        if not is_token(self.api_key):
            raise ConfigurationError(
                "OCRD_WEB_API_KEY must be the token of an admin API key; create one with"
                " `ocrd-v2 keys create-admin --name web-ui`."
            )
        if len(self.admin_password) < MIN_PASSWORD_LENGTH:
            raise ConfigurationError(
                f"OCRD_WEB_ADMIN_PASSWORD must have at least {MIN_PASSWORD_LENGTH} characters."
            )

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> WebSettings:
        env = os.environ if environ is None else environ
        return cls(
            api_url=env.get("OCRD_WEB_API_URL", "").strip(),
            api_key=secret_from_env(env, "OCRD_WEB_API_KEY").strip(),
            admin_password=secret_from_env(env, "OCRD_WEB_ADMIN_PASSWORD"),
            admin_username=env.get("OCRD_WEB_ADMIN_USERNAME", "").strip() or "admin",
            cookie_secure=boolean_from_env("OCRD_WEB_COOKIE_SECURE", env, default=True),
        )


def create_app(
    settings: WebSettings,
    *,
    transport: httpx2.AsyncBaseTransport | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Starlette:
    """The web UI application.

    ``transport`` replaces the network connection to the API, and ``clock`` the time that
    sessions and failed logins are measured with.
    """
    api = ApiClient(settings.api_url, settings.api_key, transport=transport)

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        yield
        await api.aclose()

    app = Starlette(
        routes=[
            Route("/", _home),
            Route(LIVENESS_PATH, _healthz),
            Route(READINESS_PATH, _readyz),
            Route(METRICS_PATH, _scrape),
            Mount("/static", StaticFiles(directory=Path(__file__).parent / "static")),
            *access.routes,
            *jobs.routes,
            *keys.routes,
        ],
        middleware=[
            Middleware(access.SecurityHeaders),
            Middleware(RequestTelemetry, unexpected_error=unexpected_error_page),
            Middleware(access.AccessControl),
        ],
        exception_handlers=EXCEPTION_HANDLERS,
        lifespan=lifespan,
    )
    app.state.api = api
    app.state.previews = MarkdownPreviews()
    app.state.login = access.AdminLogin(
        settings.admin_username,
        settings.admin_password,
        cookie_secure=settings.cookie_secure,
        clock=clock,
    )
    return app


async def _home(request: Request) -> Response:
    return RedirectResponse("/jobs", status_code=303)


async def _healthz(request: Request) -> Response:
    return JSONResponse(ALIVE)


async def _readyz(request: Request) -> Response:
    reason = await api_of(request).readiness.unavailable_reason()
    if reason is None:
        return JSONResponse({"status": "ready"})
    return JSONResponse({"status": "unavailable", "reason": reason}, status_code=503)


def _scrape(request: Request) -> Response:
    return Response(metrics.exposition(), headers={"Content-Type": metrics.CONTENT_TYPE})
