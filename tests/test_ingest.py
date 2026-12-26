import io

import pytest
from PIL import Image

from ocrd_v2 import (
    InvalidInputError,
    NormalizedPage,
    UnsupportedInputError,
    normalize_image,
    sniff_image_mime,
)


def image_bytes(fmt: str, size: tuple[int, int] = (40, 30)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, (240, 235, 220)).save(buffer, format=fmt)
    return buffer.getvalue()


def test_sniff_image_mime_detects_png_and_jpeg_magic_bytes():
    assert sniff_image_mime(image_bytes("PNG")) == "image/png"
    assert sniff_image_mime(image_bytes("JPEG")) == "image/jpeg"


def test_sniff_image_mime_rejects_unsupported_content_with_actionable_error():
    with pytest.raises(UnsupportedInputError, match="JPEG, PNG"):
        sniff_image_mime(b"%PDF-1.7\nnot an image")
    with pytest.raises(UnsupportedInputError, match="JPEG, PNG"):
        sniff_image_mime(b"plain text document")
    with pytest.raises(UnsupportedInputError, match="JPEG, PNG"):
        sniff_image_mime(b"")


def test_normalize_image_returns_png_normalized_page_with_dimensions():
    pages = normalize_image(image_bytes("JPEG", (64, 48)))
    assert len(pages) == 1
    page = pages[0]
    assert isinstance(page, NormalizedPage)
    assert (page.index, page.width, page.height) == (0, 64, 48)
    assert page.mime_type == "image/png"
    with Image.open(io.BytesIO(page.image_bytes)) as image:
        assert image.format == "PNG"
        assert image.size == (64, 48)


def test_normalize_image_scales_16_bit_grayscale_to_8_bit_instead_of_clipping():
    buffer = io.BytesIO()
    image = Image.new("I;16", (4, 2), 0)
    for x, value in enumerate((0, 30000, 65535, 128 * 257)):
        image.putpixel((x, 0), value)
    image.save(buffer, format="PNG")

    (page,) = normalize_image(buffer.getvalue(), mime="image/png")

    with Image.open(io.BytesIO(page.image_bytes)) as normalized:
        assert [normalized.getpixel((x, 0)) for x in range(4)] == [
            (0, 0, 0),
            (117, 117, 117),
            (255, 255, 255),
            (128, 128, 128),
        ]


def jpeg_bytes(mode: str = "RGB", orientation: int | None = None, **save) -> bytes:
    image = Image.new(mode, (64, 48), "white" if mode != "CMYK" else (0, 0, 0, 0))
    for x in range(0, 64, 4):
        image.paste("black" if mode != "CMYK" else (0, 0, 0, 255), (x, 0, x + 2, 48))
    exif = Image.Exif()
    exif[0x8827] = 400  # ISO speed: stands in for any camera metadata
    if orientation is not None:
        exif[0x0112] = orientation
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", exif=exif, comment=b"scanner serial 12345", **save)
    return buffer.getvalue()


@pytest.mark.parametrize("save", [{}, {"progressive": True}], ids=["baseline", "progressive"])
def test_normalize_image_keeps_the_original_jpeg_without_metadata_for_lossless_embedding(save):
    data = jpeg_bytes(**save) + b"scanner trailer"

    (page,) = normalize_image(data, mime="image/jpeg")

    assert page.source_jpeg is not None
    assert b"Exif" not in page.source_jpeg
    assert b"scanner serial" not in page.source_jpeg
    assert page.source_jpeg.endswith(b"\xff\xd9")
    with (
        Image.open(io.BytesIO(page.source_jpeg)) as kept,
        Image.open(io.BytesIO(page.image_bytes)) as png,
    ):
        assert kept.convert("RGB").tobytes() == png.tobytes()  # same pixels the engine saw


@pytest.mark.parametrize(
    "data",
    [jpeg_bytes(orientation=6), jpeg_bytes(mode="CMYK"), image_bytes("PNG")],
    ids=["exif-rotated", "cmyk", "png"],
)
def test_normalize_image_keeps_no_source_jpeg_when_pixels_differ_from_it(data):
    (page,) = normalize_image(data)

    assert page.source_jpeg is None


def test_normalize_image_rejects_corrupt_or_declared_format_mismatch():
    with pytest.raises(InvalidInputError, match="decode"):
        normalize_image(b"\x89PNG\r\n\x1a\nnot really a png")
    with pytest.raises(InvalidInputError, match="magic bytes"):
        normalize_image(image_bytes("JPEG"), mime="image/png")
