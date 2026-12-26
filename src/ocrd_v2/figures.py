"""Figure crops shared by structured exporters."""

from __future__ import annotations

import io
from collections.abc import Sequence

from PIL import Image

from .canonical import Block, Page
from .engine_port import NormalizedPage


class FigureCrops:
    """Crop figures from normalized page images, decoding only pages with figures."""

    def __init__(self, page_images: Sequence[NormalizedPage] | None) -> None:
        self._encoded = {page.index: page for page in page_images or ()}
        self._index: int | None = None
        self._image: Image.Image | None = None

    def crop(self, block: Block, page: Page) -> bytes | None:
        if page.index != self._index:
            encoded = self._encoded.get(page.index)
            self._image = None
            if encoded is not None:
                with Image.open(io.BytesIO(encoded.image_bytes)) as image:
                    self._image = image.convert("RGB")
            self._index = page.index
        image = self._image
        if image is None:
            return None

        scale_x = image.width / page.width
        scale_y = image.height / page.height
        x0, y0, x1, y1 = block.bbox
        left = min(max(round(x0 * scale_x), 0), image.width)
        top = min(max(round(y0 * scale_y), 0), image.height)
        right = min(max(round(x1 * scale_x), 0), image.width)
        bottom = min(max(round(y1 * scale_y), 0), image.height)
        if right <= left or bottom <= top:
            return None
        buffer = io.BytesIO()
        image.crop((left, top, right, bottom)).save(buffer, format="PNG")
        return buffer.getvalue()
