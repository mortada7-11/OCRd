"""Render canonical structured content as a reflowed PDF with WeasyPrint."""

from __future__ import annotations

import re
from html import escape
from importlib.resources import files
from io import BytesIO
from typing import Any, Mapping, Sequence

from fontTools.ttLib import TTFont  # type: ignore[import-untyped]
from lxml import html as lxml_html  # type: ignore[import-untyped]
from markdown_it import MarkdownIt
from nh3 import Cleaner
from PIL import ImageFile
from pydyf import PDF, Stream  # type: ignore[import-untyped]

from .bidi import base_direction
from .canonical import Block, CanonicalDocument, validate_canonical_document
from .engine_port import NormalizedPage
from .errors import PdfRendererUnavailableError
from .figures import FigureCrops
from .markdown_exporter import render_block_markdown

_SPAN = re.compile(r"[1-9][0-9]{0,2}")
_LIST_START = re.compile(r"-?[0-9]{1,9}")


def _clean_attribute(_tag: str, name: str, value: str) -> str | None:
    if name in ("rowspan", "colspan", "span") and not _SPAN.fullmatch(value):
        return None
    if name == "start" and not _LIST_START.fullmatch(value):
        return None
    return value


_MARKDOWN = MarkdownIt("commonmark", {"html": True}).enable("table")
_CLEAN_HTML = Cleaner(
    tags={
        "p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li",
        "table", "thead", "tbody", "tfoot", "tr", "th", "td", "caption", "colgroup", "col",
        "br", "hr", "blockquote", "sup", "sub", "b", "strong", "i", "em", "u", "s",
        "code", "pre",
    },
    attributes={
        "ol": {"start"}, "th": {"rowspan", "colspan"}, "td": {"rowspan", "colspan"},
        "col": {"span"}, "colgroup": {"span"},
    },
    attribute_filter=_clean_attribute,
    allowed_classes={"div": {"page-break"}},
)
_DIRECTION_ELEMENTS = (
    "p", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "table",
    "th", "td", "caption", "blockquote", "pre",
)
_ASSET_URL_PREFIX = "ocrd-asset:/"

_FONTS = {
    "Amiri-Regular.ttf": ("Amiri", "normal"),
    "Amiri-Bold.ttf": ("Amiri", "bold"),
    "LiberationSerif-Regular.ttf": ("Liberation Serif", "normal"),
    "LiberationSerif-Bold.ttf": ("Liberation Serif", "bold"),
}
_FONT_CSS = "\n".join(
    f"@font-face {{ font-family: '{family}'; font-weight: {weight}; "
    f"src: url({_ASSET_URL_PREFIX}{name}); }}"
    for name, (family, weight) in _FONTS.items()
)
_LAYOUT_CSS = """
@page { size: A4; margin: 18mm; }
body { margin: 0; font: 12pt/1.5 "Liberation Serif", Amiri, serif; }
section { min-height: 1px; }
section + section, .page-break { break-before: page; }
[dir="rtl"] { direction: rtl; }
[dir="ltr"] { direction: ltr; }
h1, h2, h3, h4, h5, h6 { line-height: 1.2; break-after: avoid; overflow-wrap: anywhere; }
p, li, th, td, pre { overflow-wrap: anywhere; }
table { border-collapse: collapse; width: 100%; margin: 0.75em 0; }
th, td { border: 0.75pt solid #777; padding: 0.25em 0.5em; text-align: start; }
th { background: #f1f1f1; }
pre { white-space: pre-wrap; }
pre.formula { font: inherit; text-align: center; }
figure { margin: 0.75em 0; text-align: center; break-inside: avoid; }
figure img { max-width: 100%; max-height: 235mm; object-fit: contain; }
figcaption { overflow-wrap: break-word; }
"""


def _render_structured_block(block: Block) -> str:
    safe_html = ""
    if block.html and not (block.markdown or "").strip():
        safe_html = _CLEAN_HTML.clean(block.html).strip()
    if not safe_html:
        safe_html = _CLEAN_HTML.clean(_MARKDOWN.render(render_block_markdown(block))).strip()
    if not safe_html:
        return ""
    fragment = lxml_html.fragment_fromstring(safe_html, create_parent="div")
    # A Markdown block can contain multiple paragraphs, list items or table cells
    # with different base directions. Neutral content inherits the enclosing direction.
    for element in (fragment, *fragment.iterdescendants(*_DIRECTION_ELEMENTS)):
        if direction := base_direction(element.text_content()):
            element.set("dir", direction)
    rendered: str = lxml_html.tostring(fragment, encoding="unicode")
    return rendered


def _formula(block: Block) -> str:
    # WeasyPrint does not typeset LaTeX. Preserve the notation as selectable text.
    notation = (block.latex or "").strip()
    if not notation:
        notation = (block.markdown or "").strip() or block.text.strip()
        for opening, closing in (("$$", "$$"), (r"\[", r"\]"), (r"\(", r"\)"), ("$", "$")):
            if notation.startswith(opening) and notation.endswith(closing):
                notation = notation[len(opening):-len(closing)].strip()
                break
    return f'<pre class="formula" dir="ltr">{escape(notation)}</pre>' if notation else ""


def _normalize_font_timestamps(_document: object, pdf: PDF) -> None:
    # WeasyPrint's FontTools fallback writes the export time into embedded SFNT
    # subsets. Keep the font creation time as the modification time for repeatable output.
    for stream in pdf.objects:
        if not isinstance(stream, Stream):
            continue
        if "Length1" not in stream.extra and stream.extra.get("Subtype") != "/OpenType":
            continue
        output = BytesIO()
        with TTFont(BytesIO(stream.stream[0]), recalcTimestamp=False) as font:
            font["head"].modified = font["head"].created
            font.save(output, reorderTables=False)
        data = output.getvalue()
        stream.stream[0] = data
        if "Length1" in stream.extra:
            stream.extra["Length1"] = len(data)


def check_pdf_renderer() -> None:
    """Raise :class:`PdfRendererUnavailableError` if reflowed PDFs cannot be made here."""
    _weasyprint()


def _weasyprint() -> tuple[Any, Any]:
    """WeasyPrint's ``HTML`` and ``URLFetcherResponse``, imported only when they are needed."""
    # Importing WeasyPrint sets Pillow's process-wide LOAD_TRUNCATED_IMAGES, which would
    # make ingestion accept truncated uploads. It only fetches our own fonts and crops.
    load_truncated = ImageFile.LOAD_TRUNCATED_IMAGES
    try:
        from weasyprint import HTML  # type: ignore[import-untyped]
        from weasyprint.urls import URLFetcherResponse  # type: ignore[import-untyped]
    except (ImportError, OSError) as exc:
        raise PdfRendererUnavailableError(
            f"Reflowed PDFs need WeasyPrint and its native Pango libraries: {exc}"
        ) from exc
    finally:
        ImageFile.LOAD_TRUNCATED_IMAGES = load_truncated
    return HTML, URLFetcherResponse


def canonical_to_reflowed_pdf(
    document: CanonicalDocument | Mapping[str, Any],
    *,
    page_images: Sequence[NormalizedPage] | None = None,
) -> bytes:
    """Render a canonical document as a new, reflowed PDF.

    Optional normalized page images supply pixels for canonical figure boxes.
    Without them, figure blocks are represented by text placeholders.
    """
    validated = validate_canonical_document(document)
    html_document, asset_response = _weasyprint()
    fonts = files("ocrd_v2").joinpath("assets")
    images: dict[str, bytes] = {}

    def fetch_asset(url: str) -> Any:
        if url.startswith(_ASSET_URL_PREFIX):
            name = url.removeprefix(_ASSET_URL_PREFIX)
            if name in _FONTS:
                return asset_response(
                    url, fonts.joinpath(name).read_bytes(), {"Content-Type": "font/ttf"},
                )
            if name in images:
                return asset_response(url, images[name], {"Content-Type": "image/png"})
        raise ValueError("Only packaged fonts and generated figure crops may be fetched")

    crops = FigureCrops(page_images)
    sections: list[str] = []
    for page in validated.pages:
        parts: list[str] = []
        for block in page.blocks_in_reading_order():
            if block.type == "figure":
                caption = escape(" ".join(block.text.split()))
                direction = base_direction(block.text) or "ltr"
                crop = crops.crop(block, page)
                if crop is None:
                    label = f"[Figure: {caption}]" if caption else "[Figure]"
                    parts.append(f'<p dir="{direction}">{label}</p>')
                else:
                    name = f"figure-{len(images) + 1}.png"
                    images[name] = crop
                    caption_html = f"<figcaption>{caption}</figcaption>" if caption else ""
                    parts.append(
                        f'<figure dir="{direction}">'
                        f'<img src="{_ASSET_URL_PREFIX}{name}" alt="{caption or "Figure"}">'
                        f"{caption_html}</figure>"
                    )
            elif block.type == "formula":
                parts.append(_formula(block))
            else:
                parts.append(_render_structured_block(block))
        sections.append("<section>" + "".join(parts) + "</section>")
    html = (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        f"<style>{_FONT_CSS}{_LAYOUT_CSS}</style></head><body>{''.join(sections)}</body></html>"
    )
    pdf: bytes = html_document(string=html, url_fetcher=fetch_asset).write_pdf(
        finisher=_normalize_font_timestamps,
    )
    return pdf
