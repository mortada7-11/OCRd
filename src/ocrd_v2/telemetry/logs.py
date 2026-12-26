"""Structured logs: one JSON object per line, with the identifiers of the work at hand.

Logs never hold document content, personal data or secrets. Four rules keep them out, besides
care at each call:

- Only the fields in ``names.LogField`` are written.
- An exception's message is written only if its class is known not to quote documents.
- Messages of other libraries are withheld, except for those that never see a document.
- Whatever looks like a secret is removed from the text that is left.
"""

from __future__ import annotations

import json
import logging
import re
import traceback
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime

from opentelemetry import trace
from opentelemetry.logs import Logger, LogRecord, SeverityNumber
from pydantic import ValidationError

from .. import __version__
from ..errors import (
    ConfigurationError,
    EngineUnavailableError,
    OfficeConverterUnavailableError,
    PdfRendererUnavailableError,
    QueueUnavailableError,
)
from .names import CONTEXT_FIELDS, LogField

type Fields = Mapping[str, object]

_context: ContextVar[Fields] = ContextVar("ocrd_log_fields", default={})

_TRUSTED_LOGGERS = frozenset({"ocrd_v2", "uvicorn", "opentelemetry", "alembic"})
"""Whose messages are written. Others can quote what they were working on."""
_QUOTES_HEADERS = "opentelemetry.util.re"
"""The exception: it quotes headers for the collector that it cannot read, with their secrets."""
_SAFE_ERRORS = (
    OSError,
    ConfigurationError,
    EngineUnavailableError,
    OfficeConverterUnavailableError,
    PdfRendererUnavailableError,
    QueueUnavailableError,
)
_SAFE_ERROR_NAMES = frozenset({"sqlalchemy.exc.OperationalError"})
"""Classes by name, because the web UI does without their packages."""
_SAFE_ERROR_PACKAGES = frozenset({"redis", "botocore", "boto3", "s3transfer"})
"""Errors about reaching a server or about settings, whose messages an operator needs."""

_SECRETS = (
    (re.compile(r"(ocrd_[0-9a-f]{12}_)[A-Za-z0-9_-]+"), r"\1[removed]"),
    (re.compile(r"(whsec_)[A-Za-z0-9+/=_-]+"), r"\1[removed]"),
    (re.compile(r"(?i)\b(bearer|basic)\s+[^\s\"',;]+"), r"\1 [removed]"),
    (re.compile(r"(://)[^/\s@]*@"), r"\1[removed]@"),
    (re.compile(r"(://[^\s?#\"'<>]*)[?#][^\s\"'<>]*"), r"\1?[removed]"),
)
"""API key tokens, webhook secrets, credentials in headers and URLs, and the queries of URLs,
which hold the signature of a presigned one."""


@contextmanager
def bound(**fields: object) -> Iterator[None]:
    """Add ``fields`` to every line that is logged during the block."""
    token = _context.set({**_context.get(), **fields})
    try:
        yield
    finally:
        _context.reset(token)


def bind_only(**fields: object) -> None:
    """Like :func:`bind`, but forget the fields of whatever this task or thread did before.

    A server can start the work on a request in the context of an earlier one.
    """
    _context.set(fields)


def bind(**fields: object) -> None:
    """Add ``fields`` to every line that is logged from now on in this task or thread."""
    _context.set({**_context.get(), **fields})


class JsonFormatter(logging.Formatter):
    """Writes a record as one line of JSON."""

    def __init__(self, service: str, environment: str) -> None:
        super().__init__()
        self._constant: dict[str, object] = {
            LogField.SERVICE: service,
            LogField.VERSION: __version__,
            LogField.ENV: environment,
        }

    def format(self, record: logging.LogRecord) -> str:
        at = datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds")
        entry: dict[str, object] = {
            LogField.TIMESTAMP: at.replace("+00:00", "Z"),
            LogField.LEVEL: record.levelname,
            **self._constant,
            **_trace_ids(),
            LogField.LOGGER: record.name,
            LogField.MESSAGE: _message(record),
            **_fields(record),
        }
        return json.dumps(entry, default=str)


class OtlpHandler(logging.Handler):
    """Sends records to an OpenTelemetry logger, with what :class:`JsonFormatter` would write."""

    def __init__(self, logger: Logger) -> None:
        super().__init__()
        self._logger = logger
        # A failed export is logged; exporting that too would never end.
        self.addFilter(lambda record: not record.name.startswith("opentelemetry"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            attributes = {LogField.LOGGER: record.name, **_fields(record)}
            self._logger.emit(
                LogRecord(
                    timestamp=int(record.created * 1_000_000) * 1000,
                    severity_text=record.levelname,
                    severity_number=_severity(record.levelno),
                    body=_message(record),
                    attributes={
                        str(name): value if isinstance(value, int | float) else _text(value)
                        for name, value in attributes.items()
                    },
                )
            )
        except Exception:
            self.handleError(record)


def _message(record: logging.LogRecord) -> str:
    if not _is_trusted(record):
        return (
            "A library logged a message, which is withheld because it can quote a document or a"
            " secret."
        )
    return _without_secrets(record.getMessage())


def _fields(record: logging.LogRecord) -> dict[str, object]:
    """The fields that the code set, and the exception."""
    known = {name: getattr(record, name, _context.get().get(name)) for name in CONTEXT_FIELDS}
    fields: dict[str, object] = {
        name: known[name] for name in LogField if known.get(name) is not None
    }
    if not _is_trusted(record):
        fields[LogField.SOURCE] = f"{record.filename}:{record.lineno}"
    if record.exc_info and record.exc_info[1] is not None:
        fields[LogField.EXCEPTION] = _describe(record.exc_info[1])
    return fields


def _is_trusted(record: logging.LogRecord) -> bool:
    return record.name.split(".")[0] in _TRUSTED_LOGGERS and record.name != _QUOTES_HEADERS


def _describe(exc: BaseException) -> str:
    """The traceback, as Python prints it, but only with messages that are safe to show."""
    parts: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        frames = "".join(traceback.format_tb(current.__traceback__))
        parts.append(f"{frames}{type(current).__name__}{_safe_message(current)}")
        hidden = None if current.__suppress_context__ else current.__context__
        current = current.__cause__ or hidden
    return _without_secrets("\n\nCaused by:\n".join(parts))


def _safe_message(exc: BaseException) -> str:
    if isinstance(exc, ValidationError):  # where the problem is, without the value that has it
        problems = exc.errors(include_url=False, include_context=False, include_input=False)
        found = [f"{'.'.join(map(str, item['loc']))}: {item['type']}" for item in problems]
        return ": " + "; ".join(found)
    names = {f"{kind.__module__}.{kind.__qualname__}" for kind in type(exc).__mro__}
    package = type(exc).__module__.split(".")[0]
    if (
        isinstance(exc, _SAFE_ERRORS)
        or names & _SAFE_ERROR_NAMES
        or package in _SAFE_ERROR_PACKAGES
    ):
        return f": {exc}"
    return " (its message is withheld because it can quote a document)"


def _without_secrets(text: str) -> str:
    for pattern, replacement in _SECRETS:
        text = pattern.sub(replacement, text)
    return text


def _text(value: object) -> str:
    return ",".join(map(str, value)) if isinstance(value, list | tuple) else str(value)


def _trace_ids() -> dict[str, str]:
    context = trace.get_current_span().get_span_context()
    if not context.is_valid:
        return {}
    return {
        LogField.TRACE_ID: f"{context.trace_id:032x}",
        LogField.SPAN_ID: f"{context.span_id:016x}",
    }


def _severity(level: int) -> SeverityNumber:
    if level >= logging.CRITICAL:
        return SeverityNumber.FATAL
    if level >= logging.ERROR:
        return SeverityNumber.ERROR
    if level >= logging.WARNING:
        return SeverityNumber.WARN
    return SeverityNumber.INFO if level >= logging.INFO else SeverityNumber.DEBUG
