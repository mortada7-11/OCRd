"""How much memory requests to the MCP server can take, whoever sends them.

A body is held as a whole before the API sees the key of its request, so clients without a
valid key can make the server hold it too.
"""

from __future__ import annotations

import anyio
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..limits import format_bytes
from ..telemetry.health import PROBE_PATHS

MAX_REQUESTS = 256
"""How many requests are answered at once."""
SMALL_BYTES = 64 << 10
"""How much of each body is always taken: enough for any call that contains no file."""
LARGE_BODIES = 4
"""How many bodies of the largest size are held at once, or more smaller ones."""
MAX_SECONDS = 60.0
"""How long a client may take to send a body."""
_RETRY_SECONDS = 5
_INVALID_REQUEST = -32600
"""The JSON-RPC error code. Clients show agents the message of a JSON-RPC error, but not that
of any other answer."""


class _RefusedError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class LimitBodies:
    """Middleware that limits the size of a body, the time it takes, and what all of them hold.

    A request counts until it is answered, because its body is still in memory until then. What
    is counted has arrived: a client gains nothing from declaring a body that it does not send.
    Probes and scrapes have no body and are always answered, so that a busy server is not taken
    for a broken one.
    """

    def __init__(self, app: ASGIApp, *, max_bytes: int, max_file_bytes: int) -> None:
        self._app = app
        self._max_bytes = max_bytes
        self._too_large = (
            "The request is too large. A file in a call can have at most"
            f" {format_bytes(max_file_bytes)}: send this one with `create_upload` instead."
        )
        self._requests = 0
        self._room = LARGE_BODIES * max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in PROBE_PATHS:
            await self._app(scope, receive, send)
            return
        deadline = anyio.current_time() + MAX_SECONDS
        size = taken = 0
        complete = False

        async def limited() -> Message:
            nonlocal size, taken, complete
            if complete:
                return await receive()
            try:
                with anyio.fail_after(deadline - anyio.current_time()):
                    message = await receive()
            except TimeoutError:
                raise _RefusedError(408, "The request took too long to arrive.") from None
            size += len(message.get("body", b""))
            if size > self._max_bytes:
                raise _RefusedError(413, self._too_large)
            more = max(0, size - SMALL_BYTES) - taken
            if more > self._room:
                raise _busy()
            self._room -= more
            taken += more
            complete = not message.get("more_body", False)
            return message

        self._requests += 1
        try:
            if self._requests > MAX_REQUESTS:
                raise _busy()
            if _declared_size(scope) > self._max_bytes:
                raise _RefusedError(413, self._too_large)
            await self._app(scope, limited, send)
        except _RefusedError as exc:
            await _answer(exc)(scope, receive, send)
        finally:
            self._requests -= 1
            self._room += taken


def _declared_size(scope: Scope) -> int:
    declared = Headers(scope=scope).get("content-length", "")
    return int(declared) if declared.isascii() and declared.isdecimal() else 0


def _busy() -> _RefusedError:
    return _RefusedError(
        503, f"The server is busy with other requests. Try again in {_RETRY_SECONDS} seconds."
    )


def _answer(refused: _RefusedError) -> JSONResponse:
    error = {"code": _INVALID_REQUEST, "message": str(refused)}
    return JSONResponse(
        {"jsonrpc": "2.0", "id": None, "error": error},
        status_code=refused.status,
        headers={"Retry-After": str(_RETRY_SECONDS)} if refused.status == 503 else None,
    )
