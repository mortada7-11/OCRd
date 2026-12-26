"""Searchable-PDF construction and text-layer analysis.

Uses pypdfium2 (PDFium, permissive) for text extraction and char boxes,
pypdf (BSD) for content-stream inspection, and reportlab (BSD) to add an
invisible logical-Unicode text layer to original page content.
"""

from __future__ import annotations

import io
import os
import statistics
import unicodedata
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ContentStream
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

_OVERLAY_FONT_NAME = "OcrdOverlay"
_FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "C:/Windows/Fonts/arial.ttf",
]


def _find_font(font_path: str | None = None) -> str:
    env_font = os.environ.get("OCRD_OVERLAY_FONT")
    candidates = [font_path, env_font, *_FONT_CANDIDATES]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return str(candidate)
    raise FileNotFoundError(
        "No Unicode TTF font found for the invisible text layer. Set OCRD_OVERLAY_FONT."
    )


def _register_overlay_font(font_path: str | None = None) -> str:
    if _OVERLAY_FONT_NAME not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont(_OVERLAY_FONT_NAME, _find_font(font_path)))
    return _OVERLAY_FONT_NAME


def _rtl_visual_order(text: str) -> str:
    """Reverse RTL runs for PDF glyph placement so extractors return logical Unicode.

    PDFium and pypdf apply the Unicode bidi algorithm to extracted runs, so an
    Arabic run stored in logical order extracts reversed.  Like Tesseract's PDF
    renderer, we place glyphs in visual order; extracted text is logical order
    and never carries presentation forms.  Latin text is left untouched.
    """

    def is_rtl(ch: str) -> bool:
        return unicodedata.bidirectional(ch) in ("R", "AL", "AN")

    chars = list(text)
    out: list[str] = []
    i = 0
    while i < len(chars):
        if not is_rtl(chars[i]):
            out.append(chars[i])
            i += 1
            continue
        j = i
        last_rtl = i
        while j < len(chars):
            ch = chars[j]
            if is_rtl(ch):
                last_rtl = j
                j += 1
            elif unicodedata.bidirectional(ch) in ("WS", "ON", "CS", "ET", "ES", "BN"):
                j += 1
            else:
                break
        out.append(text[i : last_rtl + 1][::-1])
        out.append(text[last_rtl + 1 : j])
        i = j
    return "".join(out)


def build_searchable_pdf(
    source_pdf: Path | str,
    output_pdf: Path | str,
    pages_lines: list[list[dict[str, Any]]],
    *,
    dpi: float = 150.0,
    font_path: str | None = None,
) -> None:
    """Merge an invisible text layer onto the original pages.

    ``pages_lines[page_index]`` is a list of ``{"text": str, "bbox": [x0,y0,x1,y1]}``
    with bbox in page-image pixels (top-left origin) at ``dpi``.  Text is written
    as logical Unicode exactly as supplied (never reshaped or BiDi-reordered).
    """
    font_name = _register_overlay_font(font_path)
    reader = PdfReader(str(source_pdf))
    overlay_buffer = io.BytesIO()
    c = canvas.Canvas(overlay_buffer)
    scale = 72.0 / dpi
    for index, page in enumerate(reader.pages):
        width = float(page.mediabox.width)
        height = float(page.mediabox.height)
        c.setPageSize((width, height))
        lines = pages_lines[index] if index < len(pages_lines) else []
        for line in lines:
            text = str(line.get("text") or "")
            if not text.strip():
                continue
            bbox = line.get("bbox")
            if not bbox or len(bbox) != 4:
                continue
            x0, y0, x1, y1 = (float(v) for v in bbox)
            x0_pt = max(0.0, x0 * scale)
            x1_pt = min(width, x1 * scale)
            y_bottom_pt = height - y1 * scale
            y_top_pt = height - y0 * scale
            box_w = max(1.0, x1_pt - x0_pt)
            box_h = max(1.0, y_top_pt - y_bottom_pt)
            font_size = max(1.0, box_h * 0.82)
            try:
                natural = pdfmetrics.stringWidth(text, font_name, font_size)
            except Exception:
                natural = 0.0
            horiz_scale = 100.0 if natural <= 0 else 100.0 * box_w / natural
            horiz_scale = max(8.0, min(1200.0, horiz_scale))
            text_obj = c.beginText()
            text_obj.setTextRenderMode(3)
            text_obj.setFont(font_name, font_size)
            text_obj.setHorizScale(horiz_scale)
            text_obj.setTextOrigin(x0_pt, y_bottom_pt + box_h * 0.12)
            text_obj.textOut(_rtl_visual_order(text))
            c.drawText(text_obj)
        c.showPage()
    c.save()

    overlay_reader = PdfReader(io.BytesIO(overlay_buffer.getvalue()))
    if len(overlay_reader.pages) != len(reader.pages):
        raise ValueError("overlay page count differs from source PDF")
    writer = PdfWriter(clone_from=str(source_pdf))
    for index in range(len(writer.pages)):
        writer.pages[index].merge_page(overlay_reader.pages[index])
    output_path = Path(output_pdf)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("wb") as handle:
        writer.write(handle)


def _walk_ops(obj: Any, resources: Any, reader: PdfReader, counts: dict[bytes, int], seen: set[int]) -> None:
    try:
        stream = ContentStream(obj, reader)
    except Exception:
        return
    for operands, op in stream.operations:
        counts[op] = counts.get(op, 0) + 1
        if op == b"Do" and operands:
            try:
                name = operands[0]
                xobjects = resources.get("/XObject", {}) if resources else {}
                xobject = xobjects.get(name)
                if xobject is None:
                    continue
                xobject = xobject.get_object()
                if xobject.get("/Subtype") != "/Form":
                    continue
                obj_id = id(xobject)
                if obj_id in seen:
                    continue
                seen.add(obj_id)
                child_resources = xobject.get("/Resources") or resources
                _walk_ops(xobject, child_resources, reader, counts, seen)
            except Exception:
                continue


def count_pdf_text_show_ops(pdf_path: Path | str) -> list[dict[str, int]]:
    """Count text-showing operators per page, recursing into Form XObjects."""
    reader = PdfReader(str(pdf_path))
    results: list[dict[str, int]] = []
    for page in reader.pages:
        counts: dict[bytes, int] = {}
        main_op = page.get("/Contents")
        if isinstance(main_op, list):
            for part in main_op:
                _walk_ops(part, page.get("/Resources"), reader, counts, set())
        else:
            _walk_ops(page.get_contents(), page.get("/Resources"), reader, counts, set())
        show = sum(counts.get(op, 0) for op in (b"Tj", b"TJ", b"'", b'"'))
        results.append(
            {
                "show_ops": show,
                "tj": counts.get(b"Tj", 0),
                "tj_array": counts.get(b"TJ", 0),
                "bt": counts.get(b"BT", 0),
                "text_render_modes": counts.get(b"Tr", 0),
                "total_ops": sum(counts.values()),
            }
        )
    return results


def _median_char_metrics(pdf: pdfium.PdfDocument, index: int) -> dict[str, Any]:
    page = pdf[index]
    textpage = page.get_textpage()
    try:
        char_count = textpage.count_chars()
        text = textpage.get_text_range()
        widths: list[float] = []
        heights: list[float] = []
        nonspace = 0
        covered = 0
        for i in range(char_count):
            ch = textpage.get_text_range(i, 1)
            box = textpage.get_charbox(i)
            if ch.isspace():
                continue
            nonspace += 1
            left, bottom, right, top = box
            w = abs(right - left)
            h = abs(top - bottom)
            if w > 0.01 and h > 0.01:
                covered += 1
                widths.append(w)
                heights.append(h)
        return {
            "text": text,
            "chars": char_count,
            "nonspace_chars": nonspace,
            "char_box_coverage": (covered / nonspace) if nonspace else 0.0,
            "median_char_width_pt": statistics.median(widths) if widths else 0.0,
            "median_char_height_pt": statistics.median(heights) if heights else 0.0,
        }
    finally:
        textpage.close()
        page.close()


def classify_pdf_granularity(show_ops: int, words_gt: int) -> str:
    if words_gt <= 0:
        return "none" if show_ops == 0 else "unknown"
    if show_ops == 0:
        return "none"
    ratio = show_ops / words_gt
    if ratio > 1.6:
        return "char"
    if ratio >= 0.55:
        return "word"
    if ratio >= 0.08:
        return "line"
    return "block"


def extract_overlay_pdf(
    pdf_path: Path | str,
    ground_truth: dict[str, Any],
) -> dict[str, Any]:
    """Extract text and text-layer granularity metrics from a searchable PDF."""
    show_ops_per_page = count_pdf_text_show_ops(pdf_path)
    pdf = pdfium.PdfDocument(str(pdf_path))
    pages: list[dict[str, Any]] = []
    try:
        gt_pages = ground_truth.get("pages", [])
        if len(pdf) != len(gt_pages):
            raise ValueError(f"PDF has {len(pdf)} pages; corpus expects {len(gt_pages)}")
        for index, gt_page in enumerate(gt_pages):
            metrics = _median_char_metrics(pdf, index)
            text = metrics.pop("text")
            ops = show_ops_per_page[index] if index < len(show_ops_per_page) else {}
            show_ops = int(ops.get("show_ops", 0))
            words_gt = len(str(gt_page.get("overlay_text") or "").split())
            granularity = classify_pdf_granularity(show_ops, words_gt)
            pages.append(
                {
                    "page_id": gt_page["page_id"],
                    "markdown": text,
                    "bbox_granularity": granularity,
                    "bbox_count": show_ops,
                    "overlay": {
                        "show_ops": show_ops,
                        "show_ops_detail": ops,
                        "gt_words": words_gt,
                        "show_ops_per_word": (show_ops / words_gt) if words_gt else None,
                        **metrics,
                    },
                }
            )
    finally:
        pdf.close()
    return {"pages": pages}
