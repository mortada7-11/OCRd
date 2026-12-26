"""Ingest limits: file size, pages, pixels, decoding time and DOCX expansion."""

from __future__ import annotations

import math
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields
from typing import Any, cast

from .errors import ConfigurationError, InputLimitCode, InputLimitError

MIB = 1 << 20
GIB = 1 << 30
ENV_PREFIX = "OCRD_"
_BOOLEANS = {"true": True, "1": True, "false": False, "0": False}


@dataclass(frozen=True, slots=True)
class IngestLimits:
    """Limits enforced on every upload before the expensive work each one guards.

    Each field can be set from the environment variable ``OCRD_`` plus the field
    name in upper case (see :meth:`from_env`), for example ``OCRD_MAX_PAGES``.
    """

    max_file_bytes: int = 256 * MIB
    """Size of the uploaded file, checked before it is read or sniffed."""
    max_pages: int = 1000
    """PDF pages (including PDFs converted from DOC/DOCX) and TIFF frames, counted before any is rendered."""
    max_page_pixels: int = 89_478_485
    """Pixels per page image (width x height), checked from headers before decoding.
    The default is Pillow's decompression-bomb threshold."""
    max_ingest_seconds: float = 600.0
    """Time to decode or render a document's pages, checked before each page."""
    max_zip_entries: int = 10_000
    """Entries in a DOCX package."""
    max_zip_uncompressed_bytes: int = 1 * GIB
    """Total uncompressed size a DOCX package declares."""
    max_zip_ratio: float = 100.0
    """Compression ratio of any DOCX entry declaring more than 1 MiB uncompressed."""
    max_xml_part_bytes: int = 256 * MIB
    """Uncompressed size of any XML part (``.xml``, ``.rels``) in a DOCX package."""

    def __post_init__(self) -> None:
        check_numbers(self)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> IngestLimits:
        """Defaults overridden by ``OCRD_MAX_FILE_BYTES``, ``OCRD_MAX_PAGES`` and the other ``OCRD_MAX_*`` variables."""
        return cls(**numbers_from_env(cls, env_name, os.environ if environ is None else environ))


def check_numbers(settings: Any, name_of: Callable[[str], str] = str) -> None:
    """Raise :class:`ConfigurationError` unless every field of a settings dataclass is a positive number.

    A field may also be None if its type says so. ``name_of`` turns a field name into the
    name to report.
    """
    for item in fields(settings):
        value = getattr(settings, item.name)
        if value is None and item.type == "int | None":
            continue
        allowed: tuple[type, ...] = (int,) if _is_whole(item.type) else (int, float)
        if isinstance(value, bool) or not isinstance(value, allowed):
            kind = "a whole number" if allowed == (int,) else "a number"
            raise ConfigurationError(f"{name_of(item.name)} must be {kind}, got {value!r}")
        number = cast(float, value)  # int or float, checked above
        if not (math.isfinite(number) and number > 0):
            raise ConfigurationError(f"{name_of(item.name)} must be positive, got {value!r}")


def numbers_from_env(
    settings: Any, env_name_of: Callable[[str], str], environ: Mapping[str, str]
) -> dict[str, Any]:
    """The fields of the settings dataclass that ``environ`` sets, as numbers."""
    values: dict[str, Any] = {}
    for item in fields(settings):
        name = env_name_of(item.name)
        raw = environ.get(name, "").strip()
        if not raw:
            continue
        number = int if _is_whole(item.type) else float
        try:
            values[item.name] = number(raw)
        except ValueError:
            kind = "a whole number" if number is int else "a number"
            raise ConfigurationError(f"{name} must be {kind}, got {raw!r}") from None
    return values


def boolean_from_env(name: str, environ: Mapping[str, str], *, default: bool) -> bool:
    """The setting ``name``, or ``default`` if it is not set or empty."""
    raw = environ.get(name, "").strip()
    if not raw:
        return default
    value = _BOOLEANS.get(raw.lower())
    if value is None:
        raise ConfigurationError(f"{name} must be true or false, got {raw!r}")
    return value


def _is_whole(annotation: object) -> bool:
    return annotation in ("int", int, "int | None")


def resolve_limits(limits: IngestLimits | None) -> IngestLimits:
    """``limits``, or :meth:`IngestLimits.from_env` when None."""
    return limits if limits is not None else IngestLimits.from_env()


def env_name(field_name: str) -> str:
    """The environment variable that sets ``IngestLimits.<field_name>``."""
    return ENV_PREFIX + field_name.upper()


def format_bytes(size: int) -> str:
    """``size`` in binary units, for messages."""
    for unit, scale in (("GiB", GIB), ("MiB", MIB), ("KiB", 1 << 10)):
        if size >= scale:
            return f"{size / scale:.1f} {unit}"
    return f"{size} bytes"


def limit_error(code: InputLimitCode, message: str, setting: str) -> InputLimitError:
    """An :class:`InputLimitError` whose message ends with how to get past the limit."""
    return InputLimitError(
        code, f"{message} If the document is legitimate, split it or raise {setting}."
    )


def check_file_size(size: int, limits: IngestLimits) -> None:
    """Raise ``file_too_large`` if ``size`` bytes exceeds the file size limit."""
    if size > limits.max_file_bytes:
        raise limit_error(
            "file_too_large",
            f"The file is {format_bytes(size)}, more than the {format_bytes(limits.max_file_bytes)} limit.",
            env_name("max_file_bytes"),
        )


def check_page_count(count: int, limits: IngestLimits, unit: str = "pages") -> None:
    """Raise ``too_many_pages`` if ``count`` exceeds the page limit."""
    if count > limits.max_pages:
        raise limit_error(
            "too_many_pages",
            f"The document has more than {limits.max_pages} {unit}.",
            env_name("max_pages"),
        )


def check_page_pixels(width: int, height: int, page: int, limits: IngestLimits) -> None:
    """Raise ``page_too_large`` if 1-based ``page`` has more pixels than the limit."""
    if width * height > limits.max_page_pixels:
        raise limit_error(
            "page_too_large",
            f"Page {page} is {width}x{height} pixels, more than the {limits.max_page_pixels:,}"
            " pixel limit; it may be a decompression bomb.",
            env_name("max_page_pixels"),
        )


class Deadline:
    """The ``max_ingest_seconds`` limit on decoding one document's pages."""

    def __init__(self, limits: IngestLimits) -> None:
        self._seconds = limits.max_ingest_seconds
        self._end = time.perf_counter() + self._seconds

    def check(self, page: int) -> None:
        """Raise ``ingest_timeout`` if the time is spent before decoding 1-based ``page``."""
        if time.perf_counter() > self._end:
            raise limit_error(
                "ingest_timeout",
                f"Decoding the document's pages took more than {self._seconds:g} s and was"
                f" stopped before page {page}. The document may be very large, malformed, or hostile.",
                env_name("max_ingest_seconds"),
            )
