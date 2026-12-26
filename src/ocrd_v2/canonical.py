"""Canonical document schema and validation.

The canonical document is the validated JSON representation shared by the
local CLI/library and every exporter. Stored text is logical Unicode; Arabic
presentation forms are rejected rather than normalized or reshaped.
"""

from __future__ import annotations

import math
import re
from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

SCHEMA_VERSION = "1.1.0"
"""Schema version written by this library (1.1.0 added overlay ``text_lines``)."""

SUPPORTED_SCHEMA_VERSIONS = ("1.0.0", SCHEMA_VERSION)
"""Versions accepted on input; 1.0.0 documents are valid 1.1.0 documents without overlay data."""

BlockType = Literal[
    "heading",
    "paragraph",
    "list",
    "table",
    "formula",
    "figure",
    "caption",
    "footnote",
    "header",
    "footer",
    "page_number",
    "text",
    "other",
]

_PRESENTATION_FORMS = re.compile(r"[\uFB50-\uFDFF\uFE70-\uFEFF]")


class CanonicalDocumentError(ValueError):
    """Raised when a canonical document does not satisfy the schema."""


class SourceMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    mime: str = Field(min_length=1)
    name: str = Field(min_length=1)
    size_bytes: int = Field(ge=1)


class EngineMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    model: str = Field(min_length=1)
    pipeline_version: str = Field(min_length=1)
    config: dict[str, Any] = Field(default_factory=dict)


def _check_bbox(value: list[float]) -> list[float]:
    if not all(math.isfinite(v) for v in value):
        raise ValueError("bbox coordinates must be finite numbers")
    x0, y0, x1, y1 = value
    if x0 > x1 or y0 > y1:
        raise ValueError("bbox must satisfy x0 <= x1 and y0 <= y1")
    return value


def _check_logical_text(value: str | None) -> str | None:
    if value and _PRESENTATION_FORMS.search(value):
        raise ValueError("logical Unicode text must not contain Arabic presentation forms")
    return value


class Block(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    type: BlockType
    bbox: list[float] = Field(min_length=4, max_length=4)
    reading_order: int = Field(ge=0)
    text: str
    markdown: str | None = None
    html: str | None = None
    latex: str | None = None
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    language: str | None = None
    warnings: list[str] = Field(default_factory=list)

    _validate_bbox = field_validator("bbox")(_check_bbox)
    _reject_presentation_forms = field_validator("text", "markdown", "html", "latex")(
        _check_logical_text
    )


class TextLine(BaseModel):
    """One overlay-engine text line: the source of the searchable PDF's invisible text layer.

    ``bbox`` is in page pixels like block boxes; ``text`` is a single line of
    logical Unicode; ``block_id`` optionally names the canonical block the line
    belongs to.
    """

    model_config = ConfigDict(extra="forbid")

    bbox: list[float] = Field(min_length=4, max_length=4)
    reading_order: int = Field(ge=0)
    text: str
    language: str | None = None
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    block_id: str | None = None

    _validate_bbox = field_validator("bbox")(_check_bbox)

    @field_validator("text")
    @classmethod
    def _validate_text(cls, value: str) -> str:
        if "\n" in value or "\r" in value:
            raise ValueError("text line text must be a single line (no line breaks)")
        _check_logical_text(value)
        return value


def approximate_text_lines(blocks: list[Block]) -> list[TextLine]:
    """Approximate overlay lines from block boxes: one line per text line of each block.

    Each non-figure block's text lines (tabs and runs of whitespace collapsed to
    single spaces) are stacked in equal-height slices of the block ``bbox``, in
    block reading order. Used when no overlay engine supplied ``text_lines``.
    """
    lines: list[TextLine] = []
    for block in sorted(blocks, key=lambda item: item.reading_order):
        if block.type == "figure":
            continue
        texts = [" ".join(row.split()) for row in block.text.splitlines() if row.strip()]
        x0, y0, x1, y1 = block.bbox
        step = (y1 - y0) / max(len(texts), 1)
        for number, text in enumerate(texts):
            top = round(y0 + number * step, 2)
            bottom = y1 if number == len(texts) - 1 else round(y0 + (number + 1) * step, 2)
            lines.append(
                TextLine(
                    bbox=[x0, top, x1, bottom],
                    reading_order=len(lines),
                    text=text,
                    language=block.language,
                    block_id=block.id,
                )
            )
    return lines


class Page(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int = Field(ge=0)
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    blocks: list[Block] = Field(default_factory=list)
    text_lines: list[TextLine] = Field(default_factory=list)
    languages: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

    def blocks_in_reading_order(self) -> list[Block]:
        """Blocks sorted by ``reading_order`` (logical reading order)."""
        return sorted(self.blocks, key=lambda block: block.reading_order)

    def text_lines_in_reading_order(self) -> list[TextLine]:
        """Overlay text lines sorted by ``reading_order`` (logical reading order)."""
        return sorted(self.text_lines, key=lambda line: line.reading_order)

    @model_validator(mode="after")
    def _validate_unique_block_ids_and_orders(self) -> "Page":
        block_ids = [block.id for block in self.blocks]
        if len(block_ids) != len(set(block_ids)):
            raise ValueError(f"page {self.index} has duplicate block id")
        orders = [block.reading_order for block in self.blocks]
        if len(orders) != len(set(orders)):
            raise ValueError(f"page {self.index} has duplicate block reading_order")
        line_orders = [line.reading_order for line in self.text_lines]
        if len(line_orders) != len(set(line_orders)):
            raise ValueError(f"page {self.index} has duplicate text_line reading_order")
        known = set(block_ids)
        for line in self.text_lines:
            if line.block_id is not None and line.block_id not in known:
                raise ValueError(
                    f"page {self.index} text_line block_id {line.block_id!r} matches no block"
                )
        return self


class CanonicalDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str
    document_id: str = Field(min_length=1)
    source: SourceMetadata
    page_count: int = Field(ge=1)
    languages: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    engine: EngineMetadata
    overlay_engine: EngineMetadata | None = None
    """Engine that produced the pages' ``text_lines``: set exactly when some page has them."""
    pages: list[Page] = Field(min_length=1)

    @field_validator("schema_version")
    @classmethod
    def _validate_schema_version(cls, value: str) -> str:
        if value not in SUPPORTED_SCHEMA_VERSIONS:
            raise ValueError(
                f"schema_version must be one of {SUPPORTED_SCHEMA_VERSIONS!r}, got {value!r}"
            )
        return value

    @model_validator(mode="after")
    def _validate_page_count_and_indices(self) -> "CanonicalDocument":
        if self.page_count != len(self.pages):
            raise ValueError(
                f"page_count {self.page_count} does not match {len(self.pages)} pages"
            )
        indices = [page.index for page in self.pages]
        if indices != list(range(len(self.pages))):
            raise ValueError(
                f"page indices must be sequential from 0; got {indices}"
            )
        return self

    @model_validator(mode="after")
    def _validate_overlay_engine_provenance(self) -> "CanonicalDocument":
        has_text_lines = any(page.text_lines for page in self.pages)
        if self.schema_version == "1.0.0" and (has_text_lines or self.overlay_engine is not None):
            raise ValueError("text_lines and overlay_engine need schema_version 1.1.0")
        if has_text_lines and self.overlay_engine is None:
            raise ValueError("pages have text_lines but overlay_engine metadata is missing")
        if not has_text_lines and self.overlay_engine is not None:
            raise ValueError("overlay_engine is set but no page has text_lines")
        return self


def validate_canonical_document(
    data: CanonicalDocument | Mapping[str, Any],
) -> CanonicalDocument:
    """Validate parsed JSON (or a model) and return a CanonicalDocument."""
    if isinstance(data, CanonicalDocument):
        return data
    try:
        return CanonicalDocument.model_validate(data)
    except (ValidationError, TypeError) as exc:
        raise CanonicalDocumentError(f"Invalid canonical document: {exc}") from exc


def canonical_document_json_schema() -> dict[str, Any]:
    """Return the JSON Schema for the canonical document."""
    return CanonicalDocument.model_json_schema()
