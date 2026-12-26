"""An ingested document and its page images in one file, passed between job stages.

The file is an uncompressed ZIP (the images already are compressed), so a stage can
read one page image at a time.
"""

from __future__ import annotations

import shutil
import zipfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from tempfile import SpooledTemporaryFile
from typing import IO

from .engine_port import NormalizedPage
from .pipeline import IngestedDocument

_SPOOL_BYTES = 16 << 20
"""Bundle bytes held in memory before it spills to a temporary file."""
_DOCUMENT = "document.json"


@contextmanager
def packed(ingested: IngestedDocument, page_images: Iterable[NormalizedPage]) -> Iterator[IO[bytes]]:
    """The bundle as a file positioned at its start."""
    with SpooledTemporaryFile(max_size=_SPOOL_BYTES) as file:
        with zipfile.ZipFile(file, "w", zipfile.ZIP_STORED) as archive:
            archive.writestr(_DOCUMENT, ingested.model_dump_json())
            for page in page_images:
                archive.writestr(_png(page.index), page.image_bytes)
                if page.source_jpeg is not None:
                    archive.writestr(_jpeg(page.index), page.source_jpeg)
        file.seek(0)
        yield file


class PageBundle:
    """A bundle opened for reading."""

    def __init__(self, archive: zipfile.ZipFile) -> None:
        self._archive = archive
        self._names = frozenset(archive.namelist())
        self.ingested = IngestedDocument.model_validate_json(archive.read(_DOCUMENT))

    def page_image(self, index: int) -> NormalizedPage:
        page = self.ingested.pages[index]
        jpeg = _jpeg(index)
        return NormalizedPage(
            index=index,
            width=page.width,
            height=page.height,
            image_bytes=self._archive.read(_png(index)),
            source_jpeg=self._archive.read(jpeg) if jpeg in self._names else None,
        )

    def page_images(self) -> list[NormalizedPage]:
        """Every page image, in page order."""
        return [self.page_image(index) for index in range(len(self.ingested.pages))]


@contextmanager
def unpacked(content: IO[bytes]) -> Iterator[PageBundle]:
    """Open the bundle in ``content``, which is copied first, then closed."""
    with SpooledTemporaryFile(max_size=_SPOOL_BYTES) as file:
        with content:
            shutil.copyfileobj(content, file)
        with zipfile.ZipFile(file) as archive:
            yield PageBundle(archive)


def _png(index: int) -> str:
    return f"page-{index}.png"


def _jpeg(index: int) -> str:
    return f"page-{index}.jpg"
