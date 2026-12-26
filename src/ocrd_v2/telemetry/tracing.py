"""Spans, and carrying a trace from the web UI and the MCP server to the API and the workers.

Error messages can quote a document, so spans record only an error's code or class.
"""

from __future__ import annotations

import secrets
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.trace import (
    NonRecordingSpan,
    SpanContext,
    SpanKind,
    Status,
    StatusCode,
    TraceFlags,
)
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from opentelemetry.util.types import AttributeValue

from .. import __version__
from ..errors import OcrdError
from .names import Attribute, Span

tracer = trace.get_tracer("ocrd_v2", __version__)
_propagator = TraceContextTextMapPropagator()
_TRACEPARENT = "traceparent"

type Attributes = Mapping[Attribute, AttributeValue]


@contextmanager
def span(
    name: Span,
    attributes: Attributes | None = None,
    *,
    parent: Context | None = None,
    kind: SpanKind = SpanKind.INTERNAL,
) -> Iterator[trace.Span]:
    """A span around the block, or around each call of the function it decorates.

    ``parent`` replaces the current span as its parent.
    """
    with tracer.start_as_current_span(
        name,
        context=parent,
        kind=kind,
        attributes=_plain(attributes or {}),
        record_exception=False,  # it would record the message
        set_status_on_exception=False,
    ) as current:
        try:
            yield current
        except BaseException as exc:
            mark_failed(current, error_type(exc))
            raise


@contextmanager
def untraced() -> Iterator[None]:
    """Record no spans in the block, nor in the services that it sends requests to.

    It has a trace that is not sampled, which the default sampler of every service respects.
    """
    unsampled = SpanContext(
        trace_id=secrets.randbits(128) or 1,
        span_id=secrets.randbits(64) or 1,
        is_remote=False,
        trace_flags=TraceFlags(TraceFlags.DEFAULT),
    )
    with trace.use_span(NonRecordingSpan(unsampled)):
        yield


def past_span(
    name: Span,
    attributes: Attributes,
    *,
    parent: Context,
    start: datetime,
    end: datetime,
) -> None:
    """Record a span for something that is already over."""
    recorded = tracer.start_span(
        name, context=parent, attributes=_plain(attributes), start_time=_nanoseconds(start)
    )
    recorded.end(end_time=_nanoseconds(end))


def set_attributes(attributes: Attributes) -> None:
    """Set attributes of the current span that were not known when it started."""
    trace.get_current_span().set_attributes(_plain(attributes))


def mark_failed(current: trace.Span, reason: str) -> None:
    current.set_attribute(Attribute.ERROR_TYPE, reason)
    current.set_status(Status(StatusCode.ERROR))


def mark_current_failed(reason: str) -> None:
    mark_failed(trace.get_current_span(), reason)


def error_type(exc: BaseException) -> str:
    """The code of an expected error, or the class name of any other."""
    return exc.code if isinstance(exc, OcrdError) else type(exc).__name__


def current_traceparent() -> str | None:
    """The current span as a W3C ``traceparent``, to store with work that continues elsewhere."""
    carrier: dict[str, str] = {}
    _propagator.inject(carrier)
    return carrier.get(_TRACEPARENT)


def incoming(headers: Mapping[str, str]) -> Context:
    """The parent for the span of a request with these headers, which may continue a trace."""
    return _propagator.extract(headers, context=Context())


def continued(traceparent: str | None) -> Context:
    """The parent for a span that continues ``traceparent``, or starts a trace without one."""
    carrier = {} if traceparent is None else {_TRACEPARENT: traceparent}
    return _propagator.extract(carrier, context=Context())


def _plain(attributes: Attributes) -> dict[str, AttributeValue]:
    return {name.value: value for name, value in attributes.items()}


def _nanoseconds(at: datetime) -> int:
    return int(at.timestamp() * 1_000_000) * 1000
