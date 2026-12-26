"""Artifact kinds and the files each one produces from a canonical document."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import assert_never

from .canonical import CanonicalDocument
from .engine_port import NormalizedPage
from .exporters import canonical_to_json, canonical_to_txt
from .markdown_exporter import MarkdownExport, canonical_to_markdown
from .reflowed_pdf import canonical_to_reflowed_pdf
from .searchable_pdf import canonical_to_searchable_pdf


class ArtifactKind(StrEnum):
    """An output a job can be asked for."""

    TXT = "txt"
    MARKDOWN = "markdown"
    JSON = "json"
    PDF_SEARCHABLE = "pdf_searchable"
    PDF_REFLOWED = "pdf_reflowed"
    FIGURES = "figures"


_FIGURES_DIR = "figures"
_WITH_PIXELS = {ArtifactKind.PDF_SEARCHABLE, ArtifactKind.PDF_REFLOWED, ArtifactKind.FIGURES}

SHOW_FILENAME = frozenset({ArtifactKind.JSON, ArtifactKind.PDF_SEARCHABLE})
"""The kinds whose files hold the source's file name: the JSON, and the PDF as its title."""


@dataclass(frozen=True, slots=True)
class ArtifactFile:
    """One exported file."""

    kind: ArtifactKind
    filename: str
    content_type: str
    content: bytes


def needs_page_images(kind: ArtifactKind, *, with_figures: bool) -> bool:
    """Whether :func:`export_artifact` uses the page images; if not, they can be left out."""
    return kind in _WITH_PIXELS or (kind is ArtifactKind.MARKDOWN and with_figures)


def export_artifact(
    kind: ArtifactKind,
    document: CanonicalDocument,
    page_images: Sequence[NormalizedPage],
    *,
    with_figures: bool,
    pdfa: bool,
) -> list[ArtifactFile]:
    """The files of one artifact kind: one each, except ``figures``, which has one per figure.

    ``with_figures`` says whether the figures are exported too. Markdown then links to
    them as ``figures/<filename>``; otherwise it has a placeholder for each figure.
    ``pdfa`` makes the searchable PDF a PDF/A-2b file; the other kinds ignore it.
    """
    if kind is ArtifactKind.FIGURES:
        return [
            ArtifactFile(kind, asset.path.rpartition("/")[2], asset.mime_type, asset.content)
            for asset in _markdown(document, page_images).assets
        ]
    if kind is ArtifactKind.TXT:
        name, content_type = "document.txt", "text/plain; charset=utf-8"
        content = canonical_to_txt(document).encode()
    elif kind is ArtifactKind.MARKDOWN:
        name, content_type = "document.md", "text/markdown; charset=utf-8"
        content = _markdown(document, page_images if with_figures else ()).markdown.encode()
    elif kind is ArtifactKind.JSON:
        name, content_type = "document.json", "application/json"
        content = canonical_to_json(document).encode()
    elif kind is ArtifactKind.PDF_SEARCHABLE:
        name, content_type = "document.searchable.pdf", "application/pdf"
        content = canonical_to_searchable_pdf(document, page_images=page_images, pdfa=pdfa)
    elif kind is ArtifactKind.PDF_REFLOWED:
        name, content_type = "document.reflowed.pdf", "application/pdf"
        content = canonical_to_reflowed_pdf(document, page_images=page_images)
    else:
        assert_never(kind)
    return [ArtifactFile(kind, name, content_type, content)]


def _markdown(
    document: CanonicalDocument, page_images: Sequence[NormalizedPage]
) -> MarkdownExport:
    return canonical_to_markdown(document, page_images=page_images, asset_dir=_FIGURES_DIR)
