"""Traces, measures and logs every tool call, without its arguments and its result."""

from __future__ import annotations

import logging
import time
from typing import Any

from mcp.server import MCPServer
from mcp.server._otel import OpenTelemetryMiddleware
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.types import CallToolResult, InputRequiredResult

from ..api_connection import ApiError
from ..telemetry import metrics
from ..telemetry.metrics import UNKNOWN_TOOL, ToolOutcome
from ..telemetry.names import Attribute, Span
from ..telemetry.tracing import mark_failed, set_attributes, span

_log = logging.getLogger(__name__)


class MeasuredServer(MCPServer):
    """An MCP server that records how each tool call ended."""

    def __init__(self, name: str, **options: Any) -> None:
        super().__init__(name, **options)
        self._offered: set[str] = set()
        # The SDK's own spans hold the messages of errors and whatever name a client gives a tool
        # (ADR 0004). Its class is private, so pyproject.toml allows only versions known to have
        # it. If it moves all the same, failing to start is better than a leak.
        self.middleware[:] = [
            item for item in self.middleware if not isinstance(item, OpenTelemetryMiddleware)
        ]

    def offer(self, tool: str) -> None:
        """Record calls of ``tool`` under its name. Those of any other are ``unknown``."""
        self._offered.add(tool)
        metrics.tool_offered(tool)

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context | None = None
    ) -> CallToolResult | InputRequiredResult:
        tool = name if name in self._offered else UNKNOWN_TOOL
        started = time.perf_counter()
        outcome, code = ToolOutcome.CANCELLED, None
        failure: Exception | None = None
        with span(Span.TOOL_CALL, {Attribute.TOOL: tool}) as current:
            try:
                result = await super().call_tool(name, arguments, context)
                outcome = ToolOutcome.OK
            except Exception as exc:
                failure = exc  # raised below, or the span would record its class, not the code
                outcome, code = _explain(exc)
                mark_failed(current, code)
            finally:
                _record(tool, outcome, code, time.perf_counter() - started)
        if failure is not None:
            raise failure
        return result


def _explain(exc: Exception) -> tuple[ToolOutcome, str]:
    """How a call ended that raised ``exc``, and the error code."""
    if not isinstance(exc, ToolError) or isinstance(exc, UnexpectedToolError):
        return ToolOutcome.INTERNAL_ERROR, ToolOutcome.INTERNAL_ERROR.value
    cause: BaseException | None = exc
    while cause is not None and not isinstance(cause, ApiError):
        cause = cause.__cause__
    if cause is None:
        return ToolOutcome.INVALID_ARGUMENTS, ToolOutcome.INVALID_ARGUMENTS.value
    return ToolOutcome.API_FAILED if cause.status >= 500 else ToolOutcome.REFUSED, cause.code


def _record(tool: str, outcome: ToolOutcome, code: str | None, seconds: float) -> None:
    set_attributes({Attribute.OUTCOME: outcome.value})
    metrics.tool_called(tool, outcome, seconds)
    fields = {"tool": tool, "outcome": outcome.value, "duration_ms": round(seconds * 1000, 1)}
    if code is not None:
        fields["error_code"] = code
    _log.info("Tool call of %s ended: %s", tool, outcome.value, extra=fields)
