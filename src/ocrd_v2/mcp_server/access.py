"""The API key of whoever calls the MCP server. The HTTP API checks it on every request."""

from __future__ import annotations

import re
from collections.abc import Mapping

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from ..api_tokens import TOKEN_PATTERN
from ..telemetry.health import PROBE_PATHS

_BEARER = re.compile(rf"(?i:bearer) +(?P<token>{TOKEN_PATTERN})")


def token_of(headers: Mapping[str, str]) -> str:
    """The API key token in ``headers``. :class:`RequireKey` lets no request without one through."""
    found = _BEARER.fullmatch(headers.get("authorization", "").strip())
    if found is None:
        raise ValueError("the request has no API key token")
    return found["token"]


class RequireKey:
    """Middleware that refuses requests without the token of an OCRd API key.

    It only looks at the form of the token, so that clients learn at once that they need one, and
    so that credentials meant for another service are never sent to the API. Whether the key
    exists, and what it may do, is for the API to say.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] not in PROBE_PATHS:
            try:
                token_of(Headers(scope=scope))
            except ValueError:
                message = "Send an OCRd API key token as `Authorization: Bearer <token>`."
                refused = JSONResponse(
                    {"error": {"code": "invalid_api_key", "message": message}},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await refused(scope, receive, send)
                return
        await self._app(scope, receive, send)
