"""TXT and canonical JSON exporters (single source of truth: canonical model)."""

from __future__ import annotations

import json
from typing import Any, Mapping

from .canonical import (
    Block,
    CanonicalDocument,
    validate_canonical_document,
)


def canonical_to_json(document: CanonicalDocument | Mapping[str, Any]) -> str:
    """Serialize a validated canonical document as UTF-8 JSON text."""
    validated = validate_canonical_document(document)
    return (
        json.dumps(validated.model_dump(mode="json"), ensure_ascii=False, indent=2)
        + "\n"
    )


def _block_text(block: Block) -> str:
    for candidate in (block.text, block.latex, block.markdown, block.html):
        if candidate and candidate.strip():
            return candidate.strip()
    return ""


def canonical_to_txt(document: CanonicalDocument | Mapping[str, Any]) -> str:
    """Render UTF-8 plain text in logical reading order with explicit page markers."""
    validated = validate_canonical_document(document)
    sections: list[str] = []
    for page in validated.pages:
        marker = f"===== Page {page.index + 1} ====="
        block_texts = [
            text
            for block in page.blocks_in_reading_order()
            if (text := _block_text(block))
        ]
        section = marker
        if block_texts:
            section += "\n\n" + "\n\n".join(block_texts)
        sections.append(section)
    return "\n\n".join(sections) + "\n"
