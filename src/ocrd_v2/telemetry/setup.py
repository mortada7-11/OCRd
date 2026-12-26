"""Turns telemetry on for a process of the service: structured logs, and export over OTLP.

Spans are always made, so that logs and exemplars have trace IDs. They, and the logs, are sent
to a collector if the standard ``OTEL_EXPORTER_OTLP_*`` variables name one.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager

from opentelemetry import trace
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor, LogRecordExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter

from .. import __version__
from ..errors import ConfigurationError, OcrdError, ServiceFailedError
from .logs import JsonFormatter, OtlpHandler

_log = logging.getLogger(__name__)

DEFAULT_ENVIRONMENT = "development"
_HTTP, _GRPC = "http/protobuf", "grpc"
_FLUSH_SECONDS = 5.0
"""How long stopping waits for a collector to take what is left."""


@contextmanager
def telemetry(service: str, environ: Mapping[str, str] | None = None) -> Iterator[None]:
    """Log as JSON to stderr and export spans and logs while the block runs.

    An error that ends the block is logged too, and so are ``OTEL_*`` settings that are not
    usable. Both then raise :class:`ServiceFailedError`.
    """
    env = os.environ if environ is None else environ
    environment = env.get("OCRD_ENVIRONMENT", "").strip() or DEFAULT_ENVIRONMENT
    resource = Resource.create(
        {
            "service.name": service,
            "service.version": __version__,
            "deployment.environment.name": environment,
        }
    )
    console = logging.StreamHandler(sys.stderr)
    console.setFormatter(JsonFormatter(service, environment))
    with _logging_to(console), _logging_failure(), _exporting(resource, env), _logging_failure():
        yield


@contextmanager
def _logging_failure() -> Iterator[None]:
    try:
        yield
    except (ServiceFailedError, ModuleNotFoundError):  # the CLI says which extra to install
        raise
    except OcrdError as exc:
        _log.error("The service cannot run: %s", exc, extra={"error_code": exc.code})
        raise ServiceFailedError from exc
    except Exception as exc:
        _log.error("The service ended because of an unexpected error", exc_info=exc)
        raise ServiceFailedError from exc


@contextmanager
def _exporting(resource: Resource, env: Mapping[str, str]) -> Iterator[None]:
    """Send spans and logs to the collector that ``env`` names, if any, while the block runs."""
    stop: list[Callable[[], None]] = []
    handlers: list[logging.Handler] = []
    provider = trace.get_tracer_provider()
    if not isinstance(provider, TracerProvider):  # a process has only one
        provider = TracerProvider(resource=resource)
        trace.set_tracer_provider(provider)
    if (protocol := _export_protocol(env, "TRACES")) is not None:
        spans = BatchSpanProcessor(_span_exporter(protocol))
        provider.add_span_processor(spans)
        stop.append(spans.shutdown)
    if (protocol := _export_protocol(env, "LOGS")) is not None:
        logs = LoggerProvider(resource=resource, shutdown_on_exit=False)
        logs.add_log_record_processor(BatchLogRecordProcessor(_log_exporter(protocol)))
        handlers.append(OtlpHandler(logs.get_logger("ocrd_v2", __version__)))
        stop.append(logs.shutdown)

    with _logging_to(*handlers):
        try:
            yield
        finally:
            _finish(stop)


@contextmanager
def _logging_to(*handlers: logging.Handler) -> Iterator[None]:
    root = logging.getLogger()
    # Libraries log every page at INFO.
    chatty = {logging.getLogger(name): logging.INFO for name in ("ocrd_v2", "uvicorn")}
    levels = {logger: logger.level for logger in chatty}
    for handler in handlers:
        root.addHandler(handler)
    for logger, level in chatty.items():
        logger.setLevel(level)
    logging.captureWarnings(True)
    try:
        yield
    finally:
        logging.captureWarnings(False)
        for logger, level in levels.items():
            logger.setLevel(level)
        for handler in handlers:
            root.removeHandler(handler)


def _finish(stop: list[Callable[[], None]]) -> None:
    """Send what is left, but do not let a collector that is down hold up the process."""
    threads = [threading.Thread(target=function, daemon=True) for function in stop]
    for thread in threads:
        thread.start()
    until = time.monotonic() + _FLUSH_SECONDS
    for thread in threads:
        thread.join(max(0.0, until - time.monotonic()))


def _export_protocol(env: Mapping[str, str], signal: str) -> str | None:
    """How to export ``signal``, or None if no collector is configured for it."""

    def setting(name: str) -> str:
        return env.get(name, "").strip()

    endpoint = setting(f"OTEL_EXPORTER_OTLP_{signal}_ENDPOINT") or setting(
        "OTEL_EXPORTER_OTLP_ENDPOINT"
    )
    if not endpoint or setting(f"OTEL_{signal}_EXPORTER").lower() == "none":
        return None
    for name in (f"OTEL_EXPORTER_OTLP_{signal}_PROTOCOL", "OTEL_EXPORTER_OTLP_PROTOCOL"):
        if protocol := setting(name):
            if protocol not in (_HTTP, _GRPC):
                raise ConfigurationError(f"{name} must be {_HTTP} or {_GRPC}, got {protocol!r}")
            return protocol
    return _HTTP


def _span_exporter(protocol: str) -> SpanExporter:
    if protocol == _GRPC:
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
            OTLPSpanExporter as GrpcSpanExporter,
        )

        return GrpcSpanExporter()
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    return OTLPSpanExporter()


def _log_exporter(protocol: str) -> LogRecordExporter:
    if protocol == _GRPC:
        from opentelemetry.exporter.otlp.proto.grpc.log_exporter import (
            OTLPLogExporter as GrpcLogExporter,
        )

        return GrpcLogExporter()
    from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter

    return OTLPLogExporter()
