"""Glyph order for one line of the searchable PDF's invisible text layer.

A PDF text layer stores glyphs, not logical text: extractors read a line's
glyphs in content order and apply their own bidi heuristic to recover logical
order. The searchable PDF therefore writes each line's glyphs in the order that
makes the reference extractor return the canonical (logical) text exactly.
Stored/canonical text is never reordered, reshaped or converted to
presentation forms; :func:`text_layer_order` output only goes into a PDF
content stream.

The reference extractor is PDFium (Chrome/Edge, pypdfium2, the Phase 0
harness), whose per-line rule (``CPDF_TextPage::CloseTempLine`` with
``CFX_BidiString(auto_order=true)``) is:

1. Split the line into maximal runs of one direction class: *right* (R, AL),
   *left* (L), *weak* (EN, AN, NSM, CS, ES, ET, BN) and *neutral* (the rest).
2. If there are more right runs than left runs, read the runs in reverse order
   and start in right-to-left context.
3. Emit right runs, and neutral runs met in right-to-left context, reversed with
   mirrored brackets (this sets right-to-left context); emit weak runs as they
   are; emit left runs, and neutral runs in left-to-right context, as they are
   (left runs set left-to-right context).

:func:`text_layer_order` is the exact inverse of that rule. For lines in a
single script direction it coincides with Unicode-bidi visual order, so other
extractors (e.g. pdf.js) recover those lines too; lines that mix Arabic and
Latin runs are only guaranteed for the reference extractor.

:func:`base_direction` is for HTML instead, whose renderer orders the glyphs itself.
"""

from __future__ import annotations

import unicodedata

_WEAK = frozenset({"EN", "AN", "NSM", "CS", "ES", "ET", "BN"})

_MIRROR_PAIRS = "()[]{}<>«»‹›⁅⁆⁽⁾₍₎≤≥≪≫⟨⟩⟦⟧⟪⟫〈〉《》「」『』【】〔〕〖〗〘〙〚〛"
_MIRROR = {
    **dict(zip(_MIRROR_PAIRS[::2], _MIRROR_PAIRS[1::2])),
    **dict(zip(_MIRROR_PAIRS[1::2], _MIRROR_PAIRS[::2])),
}


def _direction(char: str) -> str:
    kind = unicodedata.bidirectional(char)
    if kind == "L":
        return "left"
    if kind in ("R", "AL"):
        return "right"
    if kind in _WEAK:
        return "weak"
    return "neutral"


def _runs(text: str) -> list[tuple[str, str]]:
    """Maximal ``(direction, substring)`` runs of one direction class."""
    runs: list[tuple[str, str]] = []
    for char in text:
        direction = _direction(char)
        if runs and runs[-1][0] == direction:
            runs[-1] = (direction, runs[-1][1] + char)
        else:
            runs.append((direction, char))
    return runs


def _reversed_mirrored(run: str) -> str:
    return "".join(_MIRROR.get(char, char) for char in reversed(run))


def _right_to_left(runs: list[tuple[str, str]]) -> bool:
    return sum(d == "right" for d, _ in runs) > sum(d == "left" for d, _ in runs)


def base_direction(text: str) -> str | None:
    """The direction of ``text`` in HTML, ``rtl`` or ``ltr``: that of its first letter.

    None if it has no letters, so that numbers follow what surrounds them.
    """
    directions = {"right": "rtl", "left": "ltr"}
    return next((directions[kind] for kind in map(_direction, text) if kind in directions), None)


def is_right_to_left(text: str) -> bool:
    """Whether the reference extractor reads a line containing ``text`` right to left (rule 2).

    The rule counts runs, so it does not depend on the order of the parts of a
    line: a row of several text objects can be classified from their texts.
    """
    return _right_to_left(_runs(text))


def text_layer_order(text: str) -> str:
    """Return ``text``'s glyphs in the order the PDF text layer must show them."""
    runs = _runs(text)
    right_to_left = _right_to_left(runs)
    context = "right" if right_to_left else "left"
    placed: list[str] = []
    for direction, run in runs:
        if direction == "right" or (direction == "neutral" and context == "right"):
            context = "right"
            placed.append(_reversed_mirrored(run))
        else:
            if direction == "left":
                context = "left"
            placed.append(run)
    return "".join(reversed(placed) if right_to_left else placed)
