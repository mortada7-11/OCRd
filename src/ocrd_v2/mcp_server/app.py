"""The MCP server's application factory, its settings, and its health and metrics routes."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx2
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp

from ..api_connection import check_api_url
from ..errors import ConfigurationError
from ..limits import MIB
from ..telemetry import metrics
from ..telemetry.health import ALIVE, LIVENESS_PATH, METRICS_PATH, READINESS_PATH
from ..telemetry.request_telemetry import RequestTelemetry
from .access import RequireKey
from .api_client import ApiClient
from .request_bodies import LimitBodies
from .tools import create_server

_INTERNAL_ERROR = -32603
"""The JSON-RPC error code."""


@dataclass(frozen=True, slots=True)
class McpSettings:
    """MCP server configuration; :meth:`from_env` reads it from ``OCRD_MCP_*`` variables."""

    api_url: str
    """Where the MCP server reaches the HTTP API (``OCRD_MCP_API_URL``)."""
    max_inline_bytes: int = 10 * MIB
    """The largest file that a tool call can contain (``OCRD_MCP_MAX_INLINE_BYTES``)."""

    def __post_init__(self) -> None:
        check_api_url(self.api_url, "OCRD_MCP_API_URL")
        if self.max_inline_bytes < 1:
            raise ConfigurationError("OCRD_MCP_MAX_INLINE_BYTES must be at least 1.")

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> McpSettings:
        env = os.environ if environ is None else environ
        api_url = env.get("OCRD_MCP_API_URL", "").strip()
        raw = env.get("OCRD_MCP_MAX_INLINE_BYTES", "").strip()
        if not raw:
            return cls(api_url)
        try:
            return cls(api_url, max_inline_bytes=int(raw))
        except ValueError:
            raise ConfigurationError(
                f"OCRD_MCP_MAX_INLINE_BYTES must be a whole number, got {raw!r}"
            ) from None


def create_app(
    settings: McpSettings, *, transport: httpx2.AsyncBaseTransport | None = None
) -> Starlette:
    """The MCP server as a web application, with the MCP endpoint at ``/mcp``.

    ``transport`` replaces the network connection to the API.
    """
    api = ApiClient(settings.api_url, transport=transport)
    server = create_server(api, max_inline_bytes=settings.max_inline_bytes)

    @server.custom_route(LIVENESS_PATH, methods=["GET"])
    async def healthz(request: Request) -> Response:
        return JSONResponse(ALIVE)

    @server.custom_route(READINESS_PATH, methods=["GET"])
    async def readyz(request: Request) -> Response:
        reason = await api.readiness.unavailable_reason()
        if reason is None:
            return JSONResponse({"status": "ready"})
        return JSONResponse({"status": "unavailable", "reason": reason}, status_code=503)

    @server.custom_route(METRICS_PATH, methods=["GET"])
    async def scrape(request: Request) -> Response:
        return Response(metrics.exposition(), headers={"Content-Type": metrics.CONTENT_TYPE})

    # Base64 makes a file a third larger. The margin lets a tool explain a slight excess.
    max_bytes = settings.max_inline_bytes * 4 // 3 + MIB
    app = server.streamable_http_app(
        # Every request carries its own key, so there is nothing to remember between requests,
        # and any process can answer any of them.
        stateless_http=True,
        json_response=True,
        max_request_body_size=max_bytes,
        # Web pages are refused by their Origin. The Host needs no check: a page that rebinds
        # its name to this server still has no API key.
        transport_security=TransportSecuritySettings(validate_host=False),
    )
    app.add_middleware(
        LimitBodies, max_bytes=max_bytes, max_file_bytes=settings.max_inline_bytes
    )
    app.add_middleware(RequireKey)
    # The last one added is the first to see a request, so refused ones are counted too.
    app.add_middleware(RequestTelemetry, unexpected_error=_unexpected_error)
    serve_mcp = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        async with serve_mcp(app):
            yield
        await api.aclose()

    app.router.lifespan_context = lifespan
    return app


def _unexpected_error(request_id: str) -> ASGIApp:
    """The answer to a request that crashed, as JSON-RPC, which clients show to agents."""
    message = f"The MCP server failed. Its log has the details, under the request ID {request_id}."
    error = {"code": _INTERNAL_ERROR, "message": message}
    return JSONResponse({"jsonrpc": "2.0", "id": None, "error": error}, status_code=500)
