"""Hostile-input and resource-limit rejections at the public parse seam.

Every rejection must happen before the expensive step it guards: no engine call,
no LibreOffice run, no page render beyond the limit.
"""

import io
import tracemalloc
import zlib
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pikepdf
import pypdfium2 as pdfium
import pytest
from engine_spies import RecordingEngine
from PIL import Image, ImageFile

from ocrd_v2 import (
    ConfigurationError,
    EncryptedInputError,
    ExportError,
    IngestLimits,
    InputLimitError,
    InvalidInputError,
    canonical_to_reflowed_pdf,
    parse_bytes_with_pages,
    parse_image_with_pages,
)
from ocrd_v2 import limits as limits_module
from ocrd_v2.cli import main

TESTS = Path(__file__).resolve().parent
FIXTURES = TESTS / "fixtures" / "ingestion"  # rebuilt by tools/build_ingestion_fixtures.py


def test_file_over_the_size_limit_is_rejected_before_it_is_read_or_sniffed(tmp_path):
    path = tmp_path / "big.pdf"
    path.write_bytes((FIXTURES / "born-digital-fr-ar.pdf").read_bytes())
    size = path.stat().st_size
    engine = RecordingEngine()

    with pytest.raises(InputLimitError) as caught:
        parse_image_with_pages(path, engine=engine, limits=IngestLimits(max_file_bytes=size - 1))

    assert caught.value.code == "file_too_large"
    assert "OCRD_MAX_FILE_BYTES" in str(caught.value)
    assert engine.seen_pages == []


def test_reading_a_small_file_does_not_reserve_memory_for_the_size_limit(tmp_path):
    path = tmp_path / "small.pdf"
    path.write_bytes(blank_pdf(1))
    tracemalloc.start()
    try:
        parse_image_with_pages(path, limits=IngestLimits(max_file_bytes=512 << 20))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 64 << 20


def test_bytes_over_the_size_limit_are_rejected_even_when_they_are_not_a_document():
    with pytest.raises(InputLimitError) as caught:
        parse_bytes_with_pages(b"x" * 11, limits=IngestLimits(max_file_bytes=10))

    assert caught.value.code == "file_too_large"


def test_limits_default_to_the_environment(monkeypatch):
    monkeypatch.setenv("OCRD_MAX_PAGES", "1")

    with pytest.raises(InputLimitError) as caught:
        parse_bytes_with_pages(blank_pdf(2))

    assert caught.value.code == "too_many_pages"


def test_every_limit_can_be_set_from_the_environment():
    limits = IngestLimits.from_env(
        {
            "OCRD_MAX_FILE_BYTES": "1000",
            "OCRD_MAX_PAGES": "7",
            "OCRD_MAX_PAGE_PIXELS": "40_000_000",
            "OCRD_MAX_INGEST_SECONDS": "30.5",
            "OCRD_MAX_ZIP_ENTRIES": "50",
            "OCRD_MAX_ZIP_UNCOMPRESSED_BYTES": "2000",
            "OCRD_MAX_ZIP_RATIO": "20",
            "OCRD_MAX_XML_PART_BYTES": "300",
        }
    )

    assert limits == IngestLimits(
        max_file_bytes=1000,
        max_pages=7,
        max_page_pixels=40_000_000,
        max_ingest_seconds=30.5,
        max_zip_entries=50,
        max_zip_uncompressed_bytes=2000,
        max_zip_ratio=20.0,
        max_xml_part_bytes=300,
    )
    assert IngestLimits.from_env({}) == IngestLimits()


@pytest.mark.parametrize(
    ("environ", "message"),
    [
        ({"OCRD_MAX_PAGES": "many"}, "OCRD_MAX_PAGES must be a whole number, got 'many'"),
        ({"OCRD_MAX_PAGES": "2.5"}, "OCRD_MAX_PAGES must be a whole number"),
        ({"OCRD_MAX_FILE_BYTES": "0"}, "max_file_bytes must be positive"),
        ({"OCRD_MAX_INGEST_SECONDS": "nan"}, "max_ingest_seconds must be positive"),
    ],
)
def test_invalid_limit_settings_are_configuration_errors(environ, message):
    with pytest.raises(ConfigurationError, match=message) as caught:
        IngestLimits.from_env(environ)

    assert caught.value.code == "configuration_error"


def test_whole_number_limits_reject_fractions():
    with pytest.raises(ConfigurationError, match="max_pages must be a whole number, got 0.5"):
        IngestLimits(max_pages=0.5)  # type: ignore[arg-type]

    assert IngestLimits(max_zip_ratio=50).max_zip_ratio == 50  # float limits accept integers


def test_cli_reports_a_limit_error_and_writes_nothing(tmp_path, monkeypatch, capsys):
    path = tmp_path / "three.pdf"
    path.write_bytes(blank_pdf(3))
    monkeypatch.setenv("OCRD_MAX_PAGES", "2")

    code = main(["parse", str(path), "--out-dir", str(tmp_path / "out")])

    assert code == 1
    assert "more than 2 pages" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def blank_pdf(pages: int, size: tuple[float, float] = (200, 200), **save) -> bytes:
    buffer = io.BytesIO()
    with pikepdf.Pdf.new() as pdf:
        for _ in range(pages):
            pdf.add_blank_page(page_size=size)
        pdf.save(buffer, **save)
    return buffer.getvalue()


class CountingRenders:
    """Counts PDFium page renders, so tests can show a limit stopped work before it started."""

    def __init__(self, monkeypatch, on_render: Callable[[], None] = lambda: None):
        self.count = 0
        original = pdfium.PdfPage.render

        def render(page, *args, **kwargs):
            self.count += 1
            on_render()
            return original(page, *args, **kwargs)

        monkeypatch.setattr(pdfium.PdfPage, "render", render)


def test_pdf_with_too_many_pages_is_rejected_before_any_page_is_rendered(monkeypatch):
    renders = CountingRenders(monkeypatch)

    with pytest.raises(InputLimitError) as caught:
        parse_bytes_with_pages(blank_pdf(3), limits=IngestLimits(max_pages=2))

    assert caught.value.code == "too_many_pages"
    assert "more than 2 pages" in str(caught.value)
    assert renders.count == 0


def test_pdf_page_that_would_render_over_the_pixel_limit_is_rejected_before_rendering(monkeypatch):
    renders = CountingRenders(monkeypatch)
    # 144 x 144 pt renders to 300 x 300 pixels at 150 dpi.
    data = blank_pdf(1, size=(144, 144))

    with pytest.raises(InputLimitError) as caught:
        parse_bytes_with_pages(data, limits=IngestLimits(max_page_pixels=300 * 300 - 1))

    assert caught.value.code == "page_too_large"
    assert "300x300" in str(caught.value)
    assert renders.count == 0
    assert parse_bytes_with_pages(data, limits=IngestLimits(max_page_pixels=300 * 300)).page_images


def test_password_protected_pdf_is_rejected_as_encrypted():
    data = blank_pdf(1, encryption=pikepdf.Encryption(user="secret", owner="owner"))

    with pytest.raises(EncryptedInputError, match="password-protected.*remove the password and upload it again") as caught:
        parse_bytes_with_pages(data)

    assert caught.value.code == "encrypted_input"


def test_pdf_with_only_an_owner_password_opens_normally():
    data = blank_pdf(1, encryption=pikepdf.Encryption(user="", owner="owner"))

    assert parse_bytes_with_pages(data).document.page_count == 1


@pytest.mark.parametrize(
    "data",
    [b"%PDF-1.7\n" + b"\x00garbage" * 50, blank_pdf(2)[:200]],
    ids=["garbage", "truncated"],
)
def test_corrupt_pdf_is_rejected_as_invalid_input(data):
    with pytest.raises(InvalidInputError, match="PDF is corrupt or truncated") as caught:
        parse_bytes_with_pages(data)

    assert caught.value.code == "invalid_input"


class CountingDecodes:
    """Counts requests to decode Pillow rasters (``ImageFile.load``, also called once loaded)."""

    def __init__(self, monkeypatch, on_decode: Callable[[], None] = lambda: None):
        self.count = 0
        original = ImageFile.ImageFile.load

        def load(image):
            self.count += 1
            on_decode()
            return original(image)

        monkeypatch.setattr(ImageFile.ImageFile, "load", load)


def tiff(frames: list[tuple[int, int]]) -> bytes:
    images = [Image.new("L", size, 255) for size in frames]
    buffer = io.BytesIO()
    images[0].save(buffer, format="TIFF", save_all=True, append_images=images[1:])
    return buffer.getvalue()


def test_tiff_with_too_many_frames_is_rejected_before_any_frame_is_decoded(monkeypatch):
    decodes = CountingDecodes(monkeypatch)

    with pytest.raises(InputLimitError) as caught:
        parse_bytes_with_pages(tiff([(20, 20)] * 3), limits=IngestLimits(max_pages=2))

    assert caught.value.code == "too_many_pages"
    assert "more than 2 TIFF frames" in str(caught.value)
    assert decodes.count == 0


def test_oversized_tiff_frame_is_rejected_before_any_frame_is_decoded(monkeypatch):
    decodes = CountingDecodes(monkeypatch)

    with pytest.raises(InputLimitError) as caught:
        parse_bytes_with_pages(tiff([(20, 20), (40, 30)]), limits=IngestLimits(max_page_pixels=1000))

    assert caught.value.code == "page_too_large"
    assert "Page 2 is 40x30 pixels" in str(caught.value)
    assert decodes.count == 0
    parse_bytes_with_pages(tiff([(20, 20), (40, 30)]), limits=IngestLimits(max_page_pixels=1200))
    assert decodes.count >= 2  # the spy does see decoding


def test_image_over_the_pixel_limit_is_rejected_from_its_header(monkeypatch):
    buffer = io.BytesIO()
    Image.new("RGB", (100, 50), "white").save(buffer, format="PNG")
    decodes = CountingDecodes(monkeypatch)

    with pytest.raises(InputLimitError) as caught:
        parse_bytes_with_pages(buffer.getvalue(), limits=IngestLimits(max_page_pixels=4999))

    assert caught.value.code == "page_too_large"
    assert decodes.count == 0


def png_header_only(width: int, height: int) -> bytes:
    """A PNG declaring ``width`` x ``height`` grayscale pixels with almost no data: an image bomb."""

    def chunk(kind: bytes, payload: bytes) -> bytes:
        body = kind + payload
        return len(payload).to_bytes(4, "big") + body + zlib.crc32(body).to_bytes(4, "big")

    header = width.to_bytes(4, "big") + height.to_bytes(4, "big") + bytes([8, 0, 0, 0, 0])
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(b"\x00" * 1024))
        + chunk(b"IEND", b"")
    )


@pytest.mark.filterwarnings("ignore::PIL.Image.DecompressionBombWarning")
@pytest.mark.parametrize(
    "size",
    [(10_000, 10_000), (50_000, 50_000)],
    ids=["above-the-default-limit", "above-pillows-own-bomb-limit"],
)
def test_image_bomb_is_rejected_with_default_limits(size):
    with pytest.raises(InputLimitError) as caught:
        parse_bytes_with_pages(png_header_only(*size), limits=IngestLimits())

    assert caught.value.code == "page_too_large"


class SlowClock:
    """The ingest deadline's clock, advanced 10 s by every decode or render it is attached to."""

    def __init__(self, monkeypatch):
        self.now = 0.0
        monkeypatch.setattr(limits_module, "time", SimpleNamespace(perf_counter=lambda: self.now))

    def tick(self) -> None:
        self.now += 10


def test_tiff_decoding_stops_at_the_frame_where_the_ingest_time_runs_out(monkeypatch):
    clock = SlowClock(monkeypatch)
    decodes = CountingDecodes(monkeypatch, on_decode=clock.tick)

    with pytest.raises(InputLimitError) as caught:
        parse_bytes_with_pages(tiff([(20, 20)] * 3), limits=IngestLimits(max_ingest_seconds=5))

    assert caught.value.code == "ingest_timeout"
    assert "stopped before page 2" in str(caught.value)
    assert decodes.count > 0  # the first frame was decoded


def test_pdf_rendering_stops_at_the_page_where_the_ingest_time_runs_out(monkeypatch):
    clock = SlowClock(monkeypatch)
    renders = CountingRenders(monkeypatch, on_render=clock.tick)

    with pytest.raises(InputLimitError) as caught:
        parse_bytes_with_pages(blank_pdf(3), limits=IngestLimits(max_ingest_seconds=5))

    assert caught.value.code == "ingest_timeout"
    assert "stopped before page 2" in str(caught.value)
    assert "OCRD_MAX_INGEST_SECONDS" in str(caught.value)
    assert renders.count == 1


def raw_pdf(*objects: bytes, trailer: bytes = b"") -> bytes:
    """A one-page PDF assembled by hand; ``objects`` are numbered from 4, after the page tree."""
    body = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >>",
        *objects,
    ]
    out, offsets = b"%PDF-1.4\n", []
    for number, content in enumerate(body, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, content)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(body) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    return out + b"trailer\n<< /Size %d /Root 1 0 R %s >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(body) + 1, trailer, xref
    )


def test_pdf_with_an_unsupported_security_handler_is_rejected_as_encrypted():
    handler = b"<< /Filter /OCRdUnknownHandler /V 1 /R 2 /O <%s> /U <%s> /P -4 >>" % (
        b"00" * 32, b"00" * 32
    )
    document_id = b"<00112233445566778899aabbccddeeff>"
    data = raw_pdf(handler, trailer=b"/Encrypt 4 0 R /ID [%s %s]" % (document_id, document_id))

    with pytest.raises(EncryptedInputError, match="unsupported security handler") as caught:
        parse_bytes_with_pages(data)

    assert caught.value.code == "encrypted_input"


def image_bytes(format: str) -> bytes:
    buffer = io.BytesIO()
    Image.effect_noise((200, 200), 64).save(buffer, format=format)  # noise does not compress away
    return buffer.getvalue()


@pytest.mark.parametrize("format", ["JPEG", "PNG", "TIFF"])
def test_truncated_image_is_rejected_as_invalid_input(format):
    data = image_bytes(format)

    with pytest.raises(InvalidInputError) as caught:
        parse_bytes_with_pages(data[: len(data) // 2])

    assert caught.value.code == "invalid_input"


def test_truncated_images_stay_rejected_after_a_reflowed_pdf_export():
    # Importing WeasyPrint used to make Pillow accept truncated images process-wide.
    try:
        canonical_to_reflowed_pdf(parse_bytes_with_pages(blank_pdf(1)).document)
    except ExportError:
        pytest.skip("WeasyPrint or its native libraries are not installed")
    data = image_bytes("PNG")

    with pytest.raises(InvalidInputError):
        parse_bytes_with_pages(data[: len(data) // 2])
