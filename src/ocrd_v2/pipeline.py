"""The document parsing pipeline: ingestion, then recognition.

:func:`parse_bytes_with_pages` runs both steps in one process, for the library and the
CLI. The job service runs :func:`ingest_document` in a CPU worker and
:func:`recognize_document` in a GPU worker.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, BinaryIO, Mapping, Protocol, Sequence

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .canonical import (
    SCHEMA_VERSION,
    Block,
    CanonicalDocument,
    EngineMetadata,
    Page,
    SourceMetadata,
)
from .engine_port import (
    EnginePort,
    EngineRequest,
    EngineResult,
    FixtureEngine,
    NormalizedPage,
)
from .errors import EngineContractError, InvalidInputError, OcrdError
from .ingest import (
    BLANK_PAGE_WARNING,
    blank_document_metadata,
    is_blank_page,
    normalize_image,
    sniff_document_mime,
)
from .limits import IngestLimits, check_file_size, resolve_limits
from .office_containers import OFFICE_FORMATS
from .office_ingest import ConvertsOffice, OfficeConverter
from .pdf_ingest import native_text_provenance, normalize_pdf

OCR_FAILED_WARNING = "OCR parse failed"
"""Page-level warning prefix for a page the engine failed on; the error type follows."""

_EXTENSION_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".pdf": "application/pdf",
    **{fmt.extension: fmt.mime for fmt in OFFICE_FORMATS.values()},
}


def _extension_warning(name: str, mime: str) -> list[str]:
    suffix = Path(name).suffix.lower()
    declared = _EXTENSION_MIME.get(suffix)
    if declared is not None and declared != mime:
        return [
            f"filename extension {suffix} suggests {declared} but content is {mime}"
        ]
    return []


_READ_CHUNK = 1 << 20


def _read_at_most(handle: BinaryIO, expected: int, cap: int) -> bytes:
    """Read up to ``cap`` bytes, allocating for the ``expected`` size, not the cap.

    A file that grew after it was measured is read on in chunks, so the size check
    after reading still sees it.
    """
    data = handle.read(min(expected + 1, cap))
    if len(data) <= expected:
        return data
    chunks = [data]
    total = len(data)
    while total < cap and (chunk := handle.read(min(_READ_CHUNK, cap - total))):
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def _coerce_result(result: EngineResult | Mapping[str, Any]) -> EngineResult:
    if isinstance(result, EngineResult):
        return result
    try:
        return EngineResult.model_validate(result)
    except (ValidationError, TypeError) as exc:
        raise EngineContractError(f"engine returned an invalid result: {exc}") from exc


def _checked_page(result: EngineResult, index: int, source_page: IngestedPage) -> Page:
    """The one page in ``result``, validated against the port contract."""
    actual_indices = [page.index for page in result.pages]
    if actual_indices != [index]:
        raise EngineContractError(
            f"engine returned page indices {actual_indices}; expected {[index]}"
        )
    (engine_page,) = result.pages
    try:
        page = Page(
            index=index,
            width=source_page.width,
            height=source_page.height,
            blocks=sorted(engine_page.blocks, key=lambda block: block.reading_order),
            text_lines=engine_page.text_lines,
            languages=engine_page.languages,
            warnings=engine_page.warnings,
        )
    except ValidationError as exc:
        raise EngineContractError(
            f"engine returned invalid blocks or text lines for page {index}: {exc}"
        ) from exc
    if page.text_lines and result.overlay_engine is None:
        raise EngineContractError("engine returned text_lines without overlay_engine metadata")
    if not page.blocks and not page.text_lines and BLANK_PAGE_WARNING not in page.warnings:
        page.warnings.append(BLANK_PAGE_WARNING)
    return page


def _normalize_language_input(language_hints: Sequence[str] | str | None) -> tuple[str, ...]:
    if language_hints is None:
        return ()
    if isinstance(language_hints, str):
        values = [language_hints]
    else:
        values = list(language_hints)
    return tuple(str(value).strip() for value in values if str(value).strip())


@dataclass(frozen=True, slots=True)
class ParsedDocument:
    """A canonical document plus the normalized page images it was parsed from.

    Exporters that need pixels (figure crops) take ``page_images`` alongside
    the canonical document; everything else reads only ``document``.
    """

    document: CanonicalDocument
    page_images: tuple[NormalizedPage, ...]


def parse_bytes(
    data: bytes,
    *,
    name: str = "upload",
    engine: EnginePort | None = None,
    language_hints: Sequence[str] | str | None = None,
    options: Mapping[str, Any] | None = None,
    office_converter: OfficeConverter | None = None,
    limits: IngestLimits | None = None,
) -> CanonicalDocument:
    """Parse document bytes into a validated canonical document."""
    return parse_bytes_with_pages(
        data,
        name=name,
        engine=engine,
        language_hints=language_hints,
        options=options,
        office_converter=office_converter,
        limits=limits,
    ).document


def parse_bytes_with_pages(
    data: bytes,
    *,
    name: str = "upload",
    engine: EnginePort | None = None,
    language_hints: Sequence[str] | str | None = None,
    options: Mapping[str, Any] | None = None,
    office_converter: OfficeConverter | None = None,
    limits: IngestLimits | None = None,
) -> ParsedDocument:
    """Parse document bytes into a canonical document plus its normalized page images.

    DOC and DOCX are converted to PDF by ``office_converter`` (default:
    :meth:`OfficeConverter.from_env`) and then parsed like any other PDF.
    ``limits`` (default: :meth:`IngestLimits.from_env`) are enforced before the work
    each one guards; exceeding one raises :class:`InputLimitError`.
    """
    ingested, page_images = ingest_document(
        data, name=name, office_converter=office_converter, limits=limits
    )
    recognized = recognize_document(
        ingested,
        page_images.__getitem__,
        engine=engine if engine is not None else FixtureEngine(),
        language_hints=language_hints,
        options=options,
    )
    if recognized.failure is not None:
        raise recognized.failure
    return ParsedDocument(document=recognized.document, page_images=tuple(page_images))


class IngestedPage(BaseModel):
    """What ingestion found on one page, without its page image."""

    model_config = ConfigDict(extra="forbid")

    width: int
    height: int
    native_blocks: list[Block] = Field(default_factory=list)
    """Blocks from usable native text; a page that has them skips OCR."""
    blank: bool = False
    """Plain paper, which also skips OCR."""


class IngestedDocument(BaseModel):
    """An ingested document, ready for recognition. Its page images travel separately."""

    model_config = ConfigDict(extra="forbid")

    source: SourceMetadata
    pages: list[IngestedPage]
    """In source order: a page's position is its index."""
    warnings: list[str] = Field(default_factory=list)
    office_conversion: dict[str, Any] | None = None
    """How a Word document was converted to PDF."""


@dataclass(frozen=True, slots=True)
class PageError:
    """An expected error that kept OCR from reading the page at ``index``."""

    index: int
    error: OcrdError


@dataclass(frozen=True, slots=True)
class RecognizedDocument:
    """A canonical document, and the errors behind its ``OCR parse failed`` page warnings."""

    document: CanonicalDocument
    page_errors: tuple[PageError, ...]
    failure: OcrdError | None
    """The first page error if no page produced any content, which makes the parse a failure."""


class PageCheckpoints(Protocol):
    """Keeps the engine's result for each page, for a parse that goes on after an interruption."""

    def load(self, index: int) -> Iterable[EngineResult]:
        """The results kept for the page at ``index``, in the order of preference."""
        ...

    def save(self, index: int, result: EngineResult) -> None:
        """Keep a result that meets the engine port contract."""
        ...


@dataclass(frozen=True, slots=True)
class _Engines:
    """What read the pages so far. A document never mixes engines or their configurations."""

    primary: EngineMetadata | None = None
    overlay: EngineMetadata | None = None
    """None also while no page has text lines."""

    def difference(self, page: Page, result: EngineResult) -> str | None:
        """What keeps ``result`` out of the same document, if anything does."""
        if self.primary not in (None, result.engine):
            return "engine metadata changed between pages"
        if page.text_lines and self.overlay not in (None, result.overlay_engine):
            return "overlay engine metadata changed between pages"
        return None

    def including(self, page: Page, result: EngineResult) -> _Engines:
        overlay = result.overlay_engine if page.text_lines else self.overlay
        return _Engines(result.engine, overlay)


class _CheckpointsOutdatedError(Exception):
    """The pages kept from before were read with another configuration than the engine has now."""

    def __init__(self, engines: _Engines) -> None:
        super().__init__()
        self.engines = engines
        """What the engine reads pages with now."""


def ingest_document(
    data: bytes,
    *,
    name: str = "upload",
    office_converter: ConvertsOffice | None = None,
    limits: IngestLimits | None = None,
) -> tuple[IngestedDocument, list[NormalizedPage]]:
    """Identify document bytes, render their page images and extract native text.

    Takes the same ``office_converter`` and ``limits`` as :func:`parse_bytes_with_pages`.
    """
    active_limits = resolve_limits(limits)
    check_file_size(len(data), active_limits)
    source_name = name or "upload"
    mime = sniff_document_mime(data, limits=active_limits)
    native_blocks: dict[int, list[Block]] = {}
    office_conversion: dict[str, Any] | None = None
    pdf_data = data
    if mime in OFFICE_FORMATS:
        converter = office_converter if office_converter is not None else OfficeConverter.from_env()
        conversion = converter.convert(data, mime)
        pdf_data, office_conversion = conversion.pdf, conversion.provenance
    if office_conversion is not None or mime == "application/pdf":
        pdf = normalize_pdf(pdf_data, limits=active_limits)
        page_images, native_blocks = pdf.pages, pdf.native_blocks
    else:
        page_images = normalize_image(data, mime=mime, limits=active_limits)
    pages = [
        IngestedPage(
            width=image.width,
            height=image.height,
            native_blocks=(blocks := native_blocks.get(image.index, [])),
            blank=not blocks and is_blank_page(image),
        )
        for image in page_images
    ]
    ingested = IngestedDocument(
        source=SourceMetadata(
            sha256=hashlib.sha256(data).hexdigest(),
            mime=mime,
            name=source_name,
            size_bytes=len(data),
        ),
        pages=pages,
        warnings=_extension_warning(source_name, mime),
        office_conversion=office_conversion,
    )
    return ingested, page_images


def recognize_document(
    ingested: IngestedDocument,
    page_image: Callable[[int], NormalizedPage],
    *,
    engine: EnginePort,
    language_hints: Sequence[str] | str | None = None,
    options: Mapping[str, Any] | None = None,
    on_page: Callable[[int], None] | None = None,
    checkpoints: PageCheckpoints | None = None,
) -> RecognizedDocument:
    """Read every page, with ``engine`` where OCR is needed, into a canonical document.

    ``page_image`` returns the page image at an index; it is called only for pages that
    the engine reads. ``on_page`` is called with the number of pages done after each one.

    ``checkpoints`` keeps the engine's results, each before its ``on_page`` call. Pages that
    it already has are not read again, unless the engine turns out to be configured otherwise
    now: then the document starts again, and ``on_page`` counts from 1 again.
    """
    recognize = partial(
        _recognize,
        ingested,
        page_image,
        engine=engine,
        hints=_normalize_language_input(language_hints),
        options=options or {},
        on_page=on_page,
        checkpoints=checkpoints,
    )
    try:
        return recognize(expected=None)
    except _CheckpointsOutdatedError as outdated:
        return recognize(expected=outdated.engines)


def _recognize(
    ingested: IngestedDocument,
    page_image: Callable[[int], NormalizedPage],
    *,
    engine: EnginePort,
    hints: tuple[str, ...],
    options: Mapping[str, Any],
    on_page: Callable[[int], None] | None,
    checkpoints: PageCheckpoints | None,
    expected: _Engines | None,
) -> RecognizedDocument:
    """:func:`recognize_document`, using only checkpoints of the ``expected`` engines.

    If those are not known yet, it raises :class:`_CheckpointsOutdatedError` once they are, and
    the checkpoints that it has used are not theirs.
    """
    engines = expected or _Engines()

    def kept_result(index: int) -> tuple[Page, EngineResult] | None:
        for result in checkpoints.load(index) if checkpoints is not None else ():
            page = _checked_page(result, index, ingested.pages[index])
            if engines.difference(page, result) is None:
                return page, result
        return None

    def new_result(index: int) -> tuple[Page, EngineResult]:
        request = EngineRequest(
            pages=(page_image(index),), options=dict(options), language_hints=hints
        )
        result = _coerce_result(engine.parse(request))
        page = _checked_page(result, index, ingested.pages[index])
        if checkpoints is not None:
            checkpoints.save(index, result)
        return page, result

    warnings = list(ingested.warnings)
    native_pages = [index for index, page in enumerate(ingested.pages) if page.native_blocks]
    pages: list[Page] = []
    detected_languages: list[str] = []
    used = _Engines()
    any_kept = False
    page_errors: list[PageError] = []

    # Isolate engine calls by source page so a failure cannot lose a batch's other pages.
    for index, source_page in enumerate(ingested.pages):
        page = Page(index=index, width=source_page.width, height=source_page.height)
        if source_page.native_blocks:
            page.blocks = source_page.native_blocks
        elif source_page.blank:
            page.warnings.append(BLANK_PAGE_WARNING)
        else:
            try:
                kept = kept_result(index)
                parsed_page, result = kept or new_result(index)
            except OcrdError as exc:
                # Inference failures and invalid page results; other exceptions are bugs.
                page_errors.append(PageError(index, exc))
                page.warnings.append(f"{OCR_FAILED_WARNING} ({type(exc).__name__})")
            else:
                if difference := engines.difference(parsed_page, result):
                    if any_kept and expected is None:
                        now = _Engines(result.engine, result.overlay_engine)
                        raise _CheckpointsOutdatedError(now)
                    raise EngineContractError(difference)
                engines = engines.including(parsed_page, result)
                used = used.including(parsed_page, result)
                any_kept = any_kept or kept is not None
                page = parsed_page
                warnings.extend(result.warnings)
                detected_languages.extend(result.languages or page.languages)
        pages.append(page)
        if on_page is not None:
            on_page(len(pages))

    engine_metadata = used.primary
    no_content = engine_metadata is None and page_errors and not native_pages
    failure = page_errors[0].error if no_content else None
    if native_pages:
        engine_metadata = native_text_provenance(engine_metadata, native_pages)
    elif engine_metadata is None:
        engine_metadata = blank_document_metadata()
    if ingested.office_conversion is not None:
        config = {**engine_metadata.config, "office_conversion": ingested.office_conversion}
        engine_metadata = engine_metadata.model_copy(update={"config": config})
    document = CanonicalDocument(
        schema_version=SCHEMA_VERSION,
        document_id=f"doc_{ingested.source.sha256[:16]}",
        source=ingested.source,
        page_count=len(pages),
        languages=list(dict.fromkeys(detected_languages or hints)),
        warnings=list(dict.fromkeys(warnings)),
        engine=engine_metadata,
        overlay_engine=used.overlay,
        pages=pages,
    )
    return RecognizedDocument(
        document=document, page_errors=tuple(page_errors), failure=failure
    )


def parse_image(
    path: Path | str,
    *,
    engine: EnginePort | None = None,
    language_hints: Sequence[str] | str | None = None,
    options: Mapping[str, Any] | None = None,
    office_converter: OfficeConverter | None = None,
    limits: IngestLimits | None = None,
) -> CanonicalDocument:
    """Parse a local JPEG, PNG, TIFF, PDF, DOC, or DOCX into a validated canonical document."""
    return parse_image_with_pages(
        path,
        engine=engine,
        language_hints=language_hints,
        options=options,
        office_converter=office_converter,
        limits=limits,
    ).document


def parse_image_with_pages(
    path: Path | str,
    *,
    engine: EnginePort | None = None,
    language_hints: Sequence[str] | str | None = None,
    options: Mapping[str, Any] | None = None,
    office_converter: OfficeConverter | None = None,
    limits: IngestLimits | None = None,
) -> ParsedDocument:
    """Parse a local JPEG, PNG, TIFF, PDF, DOC, or DOCX into a canonical document plus page images."""
    input_path = Path(path)
    active_limits = resolve_limits(limits)
    try:
        with input_path.open("rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            check_file_size(size, active_limits)
            data = _read_at_most(handle, size, active_limits.max_file_bytes + 1)
    except OSError as exc:
        raise InvalidInputError(f"cannot read input file {input_path}: {exc}") from exc
    return parse_bytes_with_pages(
        data,
        name=input_path.name,
        engine=engine,
        language_hints=language_hints,
        options=options,
        office_converter=office_converter,
        limits=active_limits,
    )
