"""PDFium rasterization and native text extraction."""

from __future__ import annotations

import math
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass
from threading import Lock

import pypdfium2 as pdfium  # type: ignore[import-untyped]
import pypdfium2.raw as pdfium_c  # type: ignore[import-untyped]
from pydantic import ValidationError

from .canonical import Block, EngineMetadata
from .engine_port import NormalizedPage
from .errors import EncryptedInputError, InvalidInputError
from .ingest import normalize_raster
from .limits import Deadline, IngestLimits, check_page_count, check_page_pixels, resolve_limits

_RENDER_DPI = 150
_PDFIUM_LOCK = Lock()  # PDFium calls must not run concurrently, even on separate documents.
_MAX_IMAGE_COVERAGE = 0.25
"""Native text is used only when images cover less than this share of the page.

Above it the page is treated as a scan: its native text may be a small stamp or
footer over scanned content that only OCR can read.
"""
_UNUSABLE_CATEGORIES = frozenset({"Cc", "Co", "Cs", "Cn"})


@dataclass(frozen=True, slots=True)
class NormalizedPdf:
    pages: list[NormalizedPage]
    native_blocks: dict[int, list[Block]]
    """Blocks from usable native text, keyed by page index; those pages skip OCR."""


def _pdfium_metadata() -> EngineMetadata:
    return EngineMetadata(
        name="pdfium",
        model=f"pdfium-{pdfium.PDFIUM_INFO}",
        pipeline_version="pdfium-native-2",
        config={
            "pypdfium2": str(pdfium.PYPDFIUM_INFO),
            "render_dpi": _RENDER_DPI,
            "max_image_coverage": _MAX_IMAGE_COVERAGE,
        },
    )


def native_text_provenance(
    ocr_engine: EngineMetadata | None, page_indices: Iterable[int]
) -> EngineMetadata:
    """Engine metadata for a document whose ``page_indices`` came from native PDF text.

    With no OCR engine involved, PDFium is the document engine; otherwise the OCR
    engine stays primary and records PDFium and its pages under ``config.native_pdf``.
    """
    pdfium_metadata = _pdfium_metadata()
    if ocr_engine is None:
        return pdfium_metadata
    native = {**pdfium_metadata.model_dump(), "page_indices": list(page_indices)}
    return ocr_engine.model_copy(update={"config": {**ocr_engine.config, "native_pdf": native}})


def _line_ranges(text_page: pdfium.PdfTextPage) -> Iterator[tuple[int, int]]:
    """Yield PDFium's character ranges for each line (it separates lines with CR/LF)."""
    start = 0
    count = text_page.count_chars()
    for index in range(count):
        if pdfium_c.FPDFText_GetUnicode(text_page, index) in (10, 13):
            if start < index:
                yield start, index - start
            start = index + 1
    if start < count:
        yield start, count - start


def _range_box(
    text_page: pdfium.PdfTextPage,
    start: int,
    count: int,
    to_bitmap: Callable[[float, float], tuple[int, int]],
    size: tuple[int, int],
) -> list[float] | None:
    """Pixel box of a character range on the rendered page, or None if it is off the page."""
    rects = [text_page.get_rect(n) for n in range(text_page.count_rects(start, count))]
    if not rects:
        return None
    left, bottom, right, top = zip(*rects)
    x0, y0 = to_bitmap(min(left), min(bottom))
    x1, y1 = to_bitmap(max(right), max(top))
    width, height = size
    x0, x1 = max(0, min(x0, x1)), min(width, max(x0, x1))
    y0, y1 = max(0, min(y0, y1)), min(height, max(y0, y1))
    if x1 <= x0 or y1 <= y0:
        return None
    return [float(x0), float(y0), float(x1), float(y1)]


def _image_coverage(page: pdfium.PdfPage) -> float:
    """Share of the visible page covered by images (top-level, or inside a form XObject)."""
    left, bottom, right, top = page.get_bbox()
    page_area = (right - left) * (top - bottom)
    covered = 0.0
    for obj in page.get_objects(max_depth=1):
        is_image = obj.type == pdfium_c.FPDF_PAGEOBJ_IMAGE
        if obj.type == pdfium_c.FPDF_PAGEOBJ_FORM:
            # Nested bounds are in form space; use the form's page bounds instead.
            nested = page.get_objects(filter=(pdfium_c.FPDF_PAGEOBJ_IMAGE,), form=obj, level=1)
            is_image = next(nested, None) is not None
        if is_image:
            x0, y0, x1, y1 = obj.get_bounds()
            width = min(x1, right) - max(x0, left)
            height = min(y1, top) - max(y0, bottom)
            covered += max(width, 0.0) * max(height, 0.0)
    return min(covered / page_area, 1.0) if page_area > 0 else 0.0


def _is_usable(texts: list[str]) -> bool:
    joined = "".join(texts)
    return any(char.isalnum() for char in joined) and not any(
        char == "\ufffd" or (not char.isspace() and unicodedata.category(char) in _UNUSABLE_CATEGORIES)
        for char in joined
    )


def _native_blocks(page: pdfium.PdfPage, bitmap: pdfium.PdfBitmap, index: int) -> list[Block]:
    """Blocks for one page from native text, or [] when the page needs OCR."""
    try:
        if _image_coverage(page) >= _MAX_IMAGE_COVERAGE:
            return []
        to_bitmap = bitmap.get_posconv(page).to_bitmap
        size = (bitmap.width, bitmap.height)
        lines: list[tuple[str, list[float]]] = []
        with closing(page.get_textpage()) as text_page:
            for start, count in _line_ranges(text_page):
                # Text and box come from the same characters, so they always pair up.
                text = text_page.get_text_range(start, count, errors="replace").strip()
                box = _range_box(text_page, start, count, to_bitmap, size)
                if text and box is not None:
                    lines.append((text, box))
        if not _is_usable([text for text, _ in lines]):
            return []
        return [
            Block(id=f"p{index}-b{order}", type="text", bbox=box, reading_order=order, text=text)
            for order, (text, box) in enumerate(lines)
        ]
    except (pdfium.PdfiumError, ValidationError):
        # Unusable text or geometry can still be recovered by OCR from the raster.
        return []


def _open_pdf(data: bytes) -> pdfium.PdfDocument:
    try:
        return pdfium.PdfDocument(data)
    except pdfium.PdfiumError as exc:
        reason = getattr(exc, "err_code", None)
        if reason == pdfium_c.FPDF_ERR_PASSWORD:
            raise EncryptedInputError(
                "This PDF is password-protected; remove the password and upload it again."
            ) from exc
        if reason == pdfium_c.FPDF_ERR_SECURITY:
            raise EncryptedInputError(
                "This PDF is encrypted with an unsupported security handler; remove the"
                " encryption and upload it again."
            ) from exc
        raise InvalidInputError(f"The PDF is corrupt or truncated and cannot be opened: {exc}") from exc


def normalize_pdf(data: bytes, *, limits: IngestLimits | None = None) -> NormalizedPdf:
    """Render every PDF page to a normalized raster and extract usable native text.

    The page count, each page's rendered size and the decoding time are checked
    against ``limits`` (default :meth:`IngestLimits.from_env`) before each render.
    """
    limits = resolve_limits(limits)
    pages: list[NormalizedPage] = []
    native_blocks: dict[int, list[Block]] = {}
    scale = _RENDER_DPI / 72
    try:
        with _PDFIUM_LOCK, _open_pdf(data) as document:
            deadline = Deadline(limits)  # time spent waiting for the lock does not count
            check_page_count(len(document), limits)
            for index in range(len(document)):
                deadline.check(index + 1)
                with closing(document[index]) as page:
                    width, height = page.get_size()
                    check_page_pixels(
                        math.ceil(width * scale), math.ceil(height * scale), index + 1, limits
                    )
                    with closing(page.render(scale=scale, draw_annots=True)) as bitmap:
                        if blocks := _native_blocks(page, bitmap, index):
                            native_blocks[index] = blocks
                        with bitmap.to_pil() as image:
                            # Account for the rounding in the rendered raster size.
                            image.info["dpi"] = (72 * image.width / width, 72 * image.height / height)
                            pages.append(normalize_raster(image, index))
    except (pdfium.PdfiumError, ValueError) as exc:
        raise InvalidInputError(f"The PDF is corrupt and its pages cannot be rendered: {exc}") from exc
    if not pages:
        raise InvalidInputError("PDF contains no pages")
    return NormalizedPdf(pages=pages, native_blocks=native_blocks)
