"""Engine port contract and deterministic fixture adapter.

An engine adapter accepts normalized pages plus language hints/options and
returns canonical blocks plus engine metadata. The default CI path uses
FixtureEngine; the production GPU adapter plugs into the same port.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol

from pydantic import BaseModel, ConfigDict, Field

from .canonical import Block, EngineMetadata, TextLine, approximate_text_lines


@dataclass(frozen=True, slots=True)
class NormalizedPage:
    """A normalized page image passed to an engine adapter.

    ``source_jpeg``, when present, is the same raster in JPEG form, with ancillary
    metadata removed, for embedding in PDFs without re-encoding.
    """

    index: int
    width: int
    height: int
    image_bytes: bytes
    mime_type: str = "image/png"
    source_jpeg: bytes | None = None


@dataclass(frozen=True, slots=True)
class EngineRequest:
    """Input to the engine port: normalized pages plus options/language hints."""

    pages: tuple[NormalizedPage, ...]
    options: Mapping[str, Any] = field(default_factory=dict)
    language_hints: tuple[str, ...] = ()


class EnginePageResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int = Field(ge=0)
    blocks: list[Block] = Field(default_factory=list)
    text_lines: list[TextLine] = Field(default_factory=list)
    """Overlay-engine line boxes for the searchable PDF text layer (may be empty)."""
    languages: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class EngineResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    engine: EngineMetadata
    overlay_engine: EngineMetadata | None = None
    """Engine that produced the pages' ``text_lines`` (required when any page has them,
    even if it is the primary engine; dropped from the document when none do)."""
    pages: list[EnginePageResult]
    languages: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class EnginePort(Protocol):
    """Contract implemented by deterministic and production engine adapters."""

    def parse(self, request: EngineRequest) -> EngineResult: ...


class ServiceEngine(EnginePort, Protocol):
    """An engine that a worker can run: it also has a name and can say whether it is usable."""

    @property
    def name(self) -> str: ...

    @property
    def version(self) -> str:
        """Changes whenever the engine may read the same page differently.

        It is the engine's part of the pipeline version: results are reused only while it stays
        the same. Known without loading anything.
        """
        ...

    def check(self) -> Mapping[str, object]:
        """What the engine runs, such as its model and versions.

        Raises :class:`EngineUnavailableError` if it cannot read pages now. Does not wait for
        pages that are being read.
        """
        ...


class FixtureEngine:
    """Deterministic adapter for default CI tests (no GPU or OCR dependency)."""

    name = "fixture"
    model = "deterministic-fixture-v1"
    version = "fixture-1"

    def check(self) -> Mapping[str, object]:
        return {"name": self.name, "model": self.model, "version": self.version}

    def parse(self, request: EngineRequest) -> EngineResult:
        pages = []
        for page in request.pages:
            blocks = self._blocks_for_page(page)
            pages.append(
                EnginePageResult(
                    index=page.index,
                    blocks=blocks,
                    text_lines=approximate_text_lines(blocks),
                    languages=["fra", "ara"],
                )
            )
        return EngineResult(
            engine=EngineMetadata(
                name=self.name,
                model=self.model,
                pipeline_version=self.version,
                config={
                    "deterministic": True,
                    "language_hints": list(request.language_hints),
                    "options": dict(request.options),
                },
            ),
            overlay_engine=EngineMetadata(
                name="fixture-overlay",
                model="deterministic-fixture-lines-v1",
                pipeline_version=self.version,
                config={"deterministic": True, "granularity": "line"},
            ),
            pages=pages,
            languages=["fra", "ara"],
        )

    @staticmethod
    def _bbox(page: NormalizedPage, fx0: float, fy0: float, fx1: float, fy1: float) -> list[float]:
        return [
            round(page.width * fx0, 2),
            round(page.height * fy0, 2),
            round(page.width * fx1, 2),
            round(page.height * fy1, 2),
        ]

    def _blocks_for_page(self, page: NormalizedPage) -> list[Block]:
        prefix = f"p{page.index}-b"
        return [
            Block(
                id=f"{prefix}0",
                type="heading",
                bbox=self._bbox(page, 0.05, 0.04, 0.90, 0.10),
                reading_order=0,
                text="Rapport de démonstration",
                markdown="## Rapport de démonstration",
                language="fra",
            ),
            Block(
                id=f"{prefix}1",
                type="paragraph",
                bbox=self._bbox(page, 0.05, 0.14, 0.92, 0.24),
                reading_order=1,
                text="Ceci est un document de test déterministe.",
                markdown="Ceci est un document de test déterministe.",
                language="fra",
            ),
            Block(
                id=f"{prefix}2",
                type="paragraph",
                bbox=self._bbox(page, 0.05, 0.28, 0.92, 0.34),
                reading_order=2,
                text="اللغة العربية جميلة",
                markdown="اللغة العربية جميلة",
                language="ara",
            ),
            Block(
                id=f"{prefix}3",
                type="table",
                bbox=self._bbox(page, 0.05, 0.42, 0.92, 0.62),
                reading_order=3,
                text="Région\tPages\nNord\t1250\nSud\t1420",
                markdown="| Région | Pages |\n| --- | --- |\n| Nord | 1250 |\n| Sud | 1420 |",
                html=(
                    "<table><tr><th>Région</th><th>Pages</th></tr>"
                    "<tr><td>Nord</td><td>1250</td></tr>"
                    "<tr><td>Sud</td><td>1420</td></tr></table>"
                ),
                language="fra",
            ),
            Block(
                id=f"{prefix}4",
                type="formula",
                bbox=self._bbox(page, 0.05, 0.70, 0.60, 0.78),
                reading_order=4,
                text="E = mc^2",
                latex="E = mc^2",
                markdown="$$E = mc^2$$",
            ),
            Block(
                id=f"{prefix}5",
                type="figure",
                bbox=self._bbox(page, 0.62, 0.68, 0.92, 0.90),
                reading_order=5,
                text="Schéma de démonstration",
                language="fra",
            ),
        ]
