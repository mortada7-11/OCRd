"""Traces, measures and logs every request to the API, the web UI and the MCP server."""

from __future__ import annotations

import logging
import secrets
import time
from collections.abc import Callable

from opentelemetry import context, trace
from opentelemetry.trace import SpanKind
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import metrics
from .health import PROBE_PATHS
from .logs import bind_only
from .names import REQUEST_ID_HEADER, Attribute
from .tracing import error_type, incoming, mark_failed, tracer

_log = logging.getLogger(__name__)

_UNMATCHED = "unmatched"
"""The route of requests that no route serves: their paths are the client's choice."""


class RequestTelemetry:
    """Middleware that gives every request an ID and a span, and records how it was answered.

    The span continues the client's trace if the request has a ``traceparent`` header. Neither
    the client's address nor the path and query are recorded, only the route.

    The rest of the application finds the ID in ``request.state.request_id``. If it fails before
    it answers, ``unexpected_error`` makes the answer, from the ID.
    """

    def __init__(self, app: ASGIApp, *, unexpected_error: Callable[[str], ASGIApp]) -> None:
        self._app = app
        self._unexpected_error = unexpected_error

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in PROBE_PATHS:
            await self._app(scope, receive, send)
            return
        request_id = f"req_{secrets.token_hex(16)}"
        scope.setdefault("state", {})["request_id"] = request_id
        method = metrics.http_method(scope["method"])
        current = tracer.start_span(
            method,
            context=incoming(Headers(scope=scope)),
            kind=SpanKind.SERVER,
            attributes={Attribute.HTTP_METHOD: method, Attribute.REQUEST_ID: request_id},
        )
        # Neither is undone: the server logs an exception after this has returned, and a
        # request's task ends with it.
        context.attach(trace.set_span_in_context(current))
        bind_only(request_id=request_id)
        started = time.perf_counter()
        status: int | None = None
        aborted = False

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self._app(scope, receive, send_with_id)
        except Exception as exc:
            mark_failed(current, error_type(exc))
            if status is None:
                await self._unexpected_error(request_id)(scope, receive, send_with_id)
            else:
                aborted = True
            raise
        else:
            if status is None or status >= 500:
                mark_failed(current, str(status))
        finally:
            seconds = time.perf_counter() - started
            route = getattr(scope.get("route"), "path", None)
            answer = 500 if status is None else status
            _record(current, method, route, answer, seconds, aborted=aborted)


def _record(
    current: trace.Span,
    method: str,
    route: str | None,
    status: int,
    seconds: float,
    *,
    aborted: bool,
) -> None:
    """``aborted``: an error cut the answer off after its ``status`` had been sent."""
    label = route or _UNMATCHED
    current.update_name(f"{method} {route}" if route else method)
    current.set_attribute(Attribute.HTTP_STATUS, status)
    if route:
        current.set_attribute(Attribute.HTTP_ROUTE, route)
    metrics.http_request(method, label, metrics.ABORTED if aborted else str(status), seconds)
    answered = {"method": method, "route": label, "status": status}
    _log.info(
        "%s %s answered with %d, but cut off by an error" if aborted else "%s %s answered with %d",
        method,
        label,
        status,
        extra={**answered, "duration_ms": round(seconds * 1000, 1)},
    )
    current.end()
