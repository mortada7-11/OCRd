"""Storage, the engine and Office conversion, wrapped so that each call is timed and traced.

The parsing library has no telemetry of its own, so that it needs none of these packages.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import IO, Any, BinaryIO, cast

from opentelemetry.util.types import AttributeValue

from ..engine_port import EnginePort, EngineRequest, EngineResult
from ..errors import ObjectNotFoundError, OcrdError
from ..office_ingest import OfficeConversion, OfficeConverter
from ..storage import PresignedRequest, StorageBackend, Swept
from . import metrics
from .names import Attribute, Span
from .tracing import Attributes, span

OK = "ok"
_UNEXPECTED = "internal_error"


@contextmanager
def measured(
    name: Span, attributes: Attributes, record: Callable[[str, float], None]
) -> Iterator[None]:
    """A span around the block; then ``record`` its outcome (or error code) and duration.

    An unexpected error is recorded as ``internal_error``; only the span has its class.
    """
    started = time.perf_counter()
    with span(name, attributes):
        outcome = OK
        try:
            yield
        except Exception as exc:
            outcome = exc.code if isinstance(exc, OcrdError) else _UNEXPECTED
            raise
        finally:
            record(outcome, time.perf_counter() - started)


class InstrumentedStorage:
    """A :class:`StorageBackend` that measures another one."""

    def __init__(self, storage: StorageBackend) -> None:
        self._storage = storage
        self.backend = storage.backend

    def put(self, key: str, content: IO[bytes]) -> None:
        with self._operation("put", Span.STORAGE_PUT):
            self._storage.put(key, content)

    def get(self, key: str) -> BinaryIO:
        with self._operation("get", Span.STORAGE_GET):
            return cast(BinaryIO, _MeasuredObject(self._storage.get(key), self.backend))

    def size(self, key: str) -> int:
        with self._operation("size", Span.STORAGE_SIZE):
            return self._storage.size(key)

    def exists(self, key: str) -> bool:
        with self._operation("exists", Span.STORAGE_EXISTS):
            return self._storage.exists(key)

    def delete(self, key: str) -> None:
        with self._operation("delete", Span.STORAGE_DELETE):
            self._storage.delete(key)

    def delete_all(self, prefix: str) -> None:
        with self._operation("delete", Span.STORAGE_DELETE):
            self._storage.delete_all(prefix)

    def sweep(self, prefix: str, stored_before: datetime) -> Swept:
        with self._operation("sweep", Span.STORAGE_SWEEP):
            return self._storage.sweep(prefix, stored_before)

    def check(self) -> None:
        self._storage.check()

    # Signing does not contact the storage, and nothing about a presigned request is recorded.

    def presign_put(self, key: str, *, size: int, sha256: str, seconds: int) -> PresignedRequest:
        return self._storage.presign_put(key, size=size, sha256=sha256, seconds=seconds)

    def presign_get(
        self, key: str, *, content_type: str, content_disposition: str, seconds: int
    ) -> PresignedRequest:
        return self._storage.presign_get(
            key,
            content_type=content_type,
            content_disposition=content_disposition,
            seconds=seconds,
        )

    @contextmanager
    def _operation(self, operation: str, name: Span) -> Iterator[None]:
        def record(outcome: str, seconds: float) -> None:
            failed = outcome not in (OK, ObjectNotFoundError.code)
            metrics.storage_operation(operation, self.backend, seconds, failed=failed)

        with measured(name, {Attribute.STORAGE_BACKEND: self.backend}, record):
            yield


class _MeasuredObject:
    """An open object. A get that fails while it is read is counted as failed, once."""

    def __init__(self, content: BinaryIO, backend: str) -> None:
        self._content = content
        self._backend = backend
        self._failed = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._content, name)

    def __enter__(self) -> _MeasuredObject:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._content.close()

    def read(self, size: int = -1) -> bytes:
        try:
            return self._content.read(size)
        except Exception:
            if not self._failed:
                self._failed = True
                metrics.storage_failed("get", self._backend)
            raise


class InstrumentedEngine:
    """An :class:`EnginePort` that measures another one. The pipeline asks for a page at a time."""

    def __init__(self, engine: EnginePort) -> None:
        self._engine = engine
        self.name: str = getattr(engine, "name", "other")
        self.version: str | None = getattr(engine, "version", None)

    def parse(self, request: EngineRequest) -> EngineResult:
        attributes: dict[Attribute, AttributeValue] = {Attribute.ENGINE: self.name}
        if request.pages:
            attributes[Attribute.PAGE] = request.pages[0].index + 1

        def record(outcome: str, seconds: float) -> None:
            metrics.page_read(self.name, outcome, seconds)

        with measured(Span.OCR_PAGE, attributes, record):
            return self._engine.parse(request)


class InstrumentedConverter:
    """An Office converter that measures another one, by default the one the settings describe."""

    def __init__(self, converter: OfficeConverter | None) -> None:
        self._converter = converter

    def convert(self, data: bytes, mime: str) -> OfficeConversion:
        with measured(Span.OFFICE_CONVERT, {Attribute.MIME: mime}, metrics.office_conversion):
            return (self._converter or OfficeConverter.from_env()).convert(data, mime)
