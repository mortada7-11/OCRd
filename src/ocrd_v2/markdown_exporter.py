"""Structured Markdown exporter.

Reads the canonical document only; the optional normalized page images are used
solely to crop figure assets by block ``bbox`` (no OCR or ingestion logic).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import quote

from .canonical import Block, CanonicalDocument, validate_canonical_document
from .engine_port import NormalizedPage
from .figures import FigureCrops
from .sanitize import escape_markdown_text, sanitize_latex, sanitize_markdown

PAGE_BREAK = '<div class="page-break"></div>'
"""Raw HTML page-break marker emitted between pages (styled by renderers)."""

FIGURE_ASSET_NAME = re.compile(r"^page-[0-9]{3,}-figure-[0-9]{2,}\.png$")
"""File names this exporter gives figure assets (``page-001-figure-01.png``)."""


@dataclass(frozen=True, slots=True)
class FigureAsset:
    """A figure image extracted alongside the Markdown and referenced by ``path``."""

    path: str
    content: bytes
    page_index: int
    block_id: str
    mime_type: str = "image/png"


@dataclass(frozen=True, slots=True)
class MarkdownExport:
    """Markdown text plus the figure assets it references by relative path."""

    markdown: str
    assets: tuple[FigureAsset, ...] = ()


# --- per-type block renderers -----------------------------------------------

_BULLET = re.compile(r"^[-*+•·▪◦‣]\s*")
_ORDERED = re.compile(r"^([0-9]{1,9}[.)])\s+")
_NATIVE_NUMBERED = re.compile(r"^[٠-٩۰-۹]{1,9}[.)]\s+")


def _stripped(value: str | None) -> str:
    """``value`` without surrounding whitespace ("" for None or blank)."""
    return value.strip() if value else ""


def _heading_from_text(text: str) -> str:
    return "## " + escape_markdown_text(" ".join(text.split()))


def _list_items_from_text(text: str) -> list[str]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    has_markers = any(
        _BULLET.match(line) or _ORDERED.match(line) or _NATIVE_NUMBERED.match(line)
        for line in lines
    )
    items: list[str] = []
    for line in lines:
        if ordered := _ORDERED.match(line):
            items.append(f"{ordered.group(1)} {escape_markdown_text(line[ordered.end():])}")
        elif bullet := _BULLET.match(line):
            items.append("- " + escape_markdown_text(line[bullet.end():]))
        elif _NATIVE_NUMBERED.match(line) or not (has_markers and items):
            # Arabic-Indic numbering is not a CommonMark list marker: keep it as text.
            items.append("- " + escape_markdown_text(line))
        else:
            items[-1] += " " + escape_markdown_text(line)  # wrapped continuation line
    return items


def _list_from_text(text: str) -> str:
    return "\n".join(_list_items_from_text(text))


def _table_from_text(text: str) -> str:
    rows = [line.split("\t") for line in text.splitlines() if line.strip()]
    width = max(len(row) for row in rows)

    def row_line(cells: list[str]) -> str:
        escaped = [escape_markdown_text(cell.strip()) for cell in cells]
        escaped += [""] * (width - len(escaped))
        return "| " + " | ".join(escaped) + " |"

    lines = [row_line(rows[0]), "| " + " | ".join(["---"] * width) + " |"]
    lines += [row_line(row) for row in rows[1:]]
    return "\n".join(lines)


def _display_math(latex: str) -> str:
    return f"$$\n{sanitize_latex(latex)}\n$$"


def _markdown_or(from_text: Callable[[str], str]) -> Callable[[Block], str]:
    """Prefer the engine's Markdown (sanitized), else structure the plain text."""

    def render(block: Block) -> str:
        if markdown := _stripped(block.markdown):
            return sanitize_markdown(markdown)
        text = block.text.strip()
        return from_text(text) if text else ""

    return render


def _render_table(block: Block) -> str:
    if not _stripped(block.markdown) and (table_html := _stripped(block.html)):
        return sanitize_markdown(table_html)
    return _markdown_or(_table_from_text)(block)


def _render_formula(block: Block) -> str:
    if latex := _stripped(block.latex):
        return _display_math(latex)
    return _markdown_or(_display_math)(block)


def _lines_from_text(text: str) -> str:
    """Escaped text whose lines are kept with Markdown hard breaks (two spaces)."""
    lines = [line for line in escape_markdown_text(text).split("\n") if line]
    return "  \n".join(lines)


_RENDER_PROSE = _markdown_or(escape_markdown_text)
# Message headers (FM/TO/OBJ/REF), signature footers and page numbers are
# line-structured: keep each line instead of reflowing them into a paragraph.
_RENDER_LINES = _markdown_or(_lines_from_text)

_BLOCK_RENDERERS: dict[str, Callable[[Block], str]] = {
    "heading": _markdown_or(_heading_from_text),
    "list": _markdown_or(_list_from_text),
    "table": _render_table,
    "formula": _render_formula,
    "header": _RENDER_LINES,
    "footer": _RENDER_LINES,
    "page_number": _RENDER_LINES,
}


def render_block_markdown(block: Block) -> str:
    """Render a canonical text block as sanitized Markdown."""
    return _BLOCK_RENDERERS.get(block.type, _RENDER_PROSE)(block)


# --- document ------------------------------------------------------------------


def canonical_to_markdown(
    document: CanonicalDocument | Mapping[str, Any],
    *,
    page_images: Sequence[NormalizedPage] | None = None,
    asset_dir: str = "figures",
) -> MarkdownExport:
    """Render structured Markdown from canonical blocks in logical reading order.

    Figure blocks are cropped by ``bbox`` from the matching normalized page
    image (scaled to the canonical page size) and returned as PNG assets under
    ``asset_dir``; without a usable page image a text placeholder is emitted.
    """
    validated = validate_canonical_document(document)
    figures = FigureCrops(page_images)
    asset_prefix = asset_dir.strip().strip("/\\") or "figures"
    sections: list[str] = []
    assets: list[FigureAsset] = []
    for page in validated.pages:
        parts = [f"<!-- page {page.index + 1} -->"]
        for block in page.blocks_in_reading_order():
            if block.type != "figure":
                rendered = render_block_markdown(block)
                if rendered:
                    parts.append(rendered)
                continue
            alt = escape_markdown_text(" ".join(block.text.split()))
            content = figures.crop(block, page)
            if content is None:
                parts.append(f"_[Figure: {alt}]_" if alt else "_[Figure]_")
                continue
            number = sum(1 for asset in assets if asset.page_index == page.index) + 1
            path = f"{asset_prefix}/page-{page.index + 1:03d}-figure-{number:02d}.png"
            assets.append(
                FigureAsset(path=path, content=content, page_index=page.index, block_id=block.id)
            )
            parts.append(f"![{alt or 'Figure'}]({quote(path)})")
        sections.append("\n\n".join(parts))
    return MarkdownExport(
        markdown=f"\n\n{PAGE_BREAK}\n\n".join(sections) + "\n",
        assets=tuple(assets),
    )
