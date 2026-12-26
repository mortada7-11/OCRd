import io
import json
from pathlib import Path

import pikepdf
import pytest
from engine_spies import RecordingEngine
from PIL import Image

from ocrd_v2 import (
    EngineMetadata,
    EnginePageResult,
    EngineRequest,
    EngineResult,
    EngineUnavailableError,
    FixtureEngine,
    parse_image_with_pages,
    validate_canonical_document,
)
from ocrd_v2.cli import main

TESTS = Path(__file__).resolve().parent
CORPUS_PAGES = TESTS.parent / "eval" / "corpus" / "pages"
FIXTURES = TESTS / "fixtures" / "ingestion"  # rebuilt by tools/build_ingestion_fixtures.py


def scan(name: str, size: tuple[int, int] | None = None) -> Image.Image:
    with Image.open(CORPUS_PAGES / name) as source:
        image = source.convert("RGB")
    return image.resize(size) if size else image


class FailingOnPage:
    """Engine that raises ``error`` for one page index and parses the rest with the fixture."""

    def __init__(self, index: int, error: Exception) -> None:
        self.index, self.error = index, error

    def parse(self, request: EngineRequest) -> EngineResult:
        if any(page.index == self.index for page in request.pages):
            raise self.error
        return FixtureEngine().parse(request)


class FindsNothing:
    """Engine that recognizes nothing on any page, like a real engine on a blank photo."""

    def parse(self, request: EngineRequest) -> EngineResult:
        return EngineResult(
            engine=EngineMetadata(name="empty", model="empty", pipeline_version="1"),
            pages=[EnginePageResult(index=page.index) for page in request.pages],
        )


def helvetica(pdf: pikepdf.Pdf) -> pikepdf.Dictionary:
    return pikepdf.Dictionary(
        Type=pikepdf.Name.Font,
        Subtype=pikepdf.Name.Type1,
        BaseFont=pikepdf.Name.Helvetica,
        Encoding=pikepdf.Name.WinAnsiEncoding,
    )


def add_native_text_page(pdf: pikepdf.Pdf) -> None:
    """A born-digital page with two native lines, cropped and rotated 90 degrees."""
    page = pdf.add_blank_page(page_size=(180, 150))
    page.obj.CropBox = pikepdf.Array([10, 10, 170, 140])
    page.obj.Rotate = 90
    page.obj.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=helvetica(pdf)))
    page.obj.Contents = pdf.make_stream(
        rb"BT /F1 12 Tf 24 105 Td (Rapport \351crit) Tj 0 -20 Td (Deuxi\350me ligne) Tj ET"
    )


def test_multipage_tiff_preserves_frame_order_and_parses_each_frame(tmp_path):
    first = scan("01-french-article.png", (310, 439))
    second = scan("02-english-article.png", (248, 351))
    path = tmp_path / "scans.bin"
    first.save(path, format="TIFF", save_all=True, append_images=[second], compression="tiff_lzw")

    parsed = parse_image_with_pages(path)

    assert parsed.document.source.mime == "image/tiff"
    assert parsed.document.page_count == 2
    for index, (page, raster, source) in enumerate(
        zip(parsed.document.pages, parsed.page_images, [first, second], strict=True)
    ):
        assert page.index == raster.index == index
        assert (page.width, page.height) == source.size
        assert [block.reading_order for block in page.blocks] == list(range(6))
        assert page.blocks[0].id == f"p{index}-b0"
        with Image.open(io.BytesIO(raster.image_bytes)) as normalized:
            assert normalized.format == "PNG"
            assert normalized.tobytes() == source.tobytes()


def test_scanner_group4_tiff_parses_every_page_at_its_scan_resolution():
    parsed = parse_image_with_pages(FIXTURES / "scanner-g4.tiff")

    assert parsed.document.source.mime == "image/tiff"
    assert [(page.index, page.width, page.height) for page in parsed.document.pages] == [
        (0, 1240, 1754),
        (1, 1240, 1754),
    ]
    assert [page.blocks[0].id for page in parsed.document.pages] == ["p0-b0", "p1-b0"]
    for raster in parsed.page_images:
        with Image.open(io.BytesIO(raster.image_bytes)) as normalized:
            assert normalized.mode == "RGB"
            assert [round(value) for value in normalized.info["dpi"]] == [150, 150]


def test_cli_parses_scanned_pdf_in_source_page_order(tmp_path):
    path = tmp_path / "scans.jpg"
    first = scan("01-french-article.png", (310, 439))
    second = scan("02-english-article.png", (248, 351))
    first.save(path, format="PDF", save_all=True, append_images=[second], resolution=150)
    json_path = tmp_path / "result.json"
    txt_path = tmp_path / "result.txt"

    assert main(["parse", str(path), "--json", str(json_path), "--txt", str(txt_path)]) == 0

    document = validate_canonical_document(json.loads(json_path.read_text(encoding="utf-8")))
    assert document.source.mime == "application/pdf"
    assert any("extension .jpg" in warning for warning in document.warnings)
    assert document.page_count == 2
    for page, expected in zip(document.pages, [first.size, second.size], strict=True):
        # Rendering rounds fractional PDF points up to the next pixel.
        assert abs(page.width - expected[0]) <= 1
        assert abs(page.height - expected[1]) <= 1
        assert [block.reading_order for block in page.blocks] == list(range(6))
    text = txt_path.read_text(encoding="utf-8")
    assert text.startswith("===== Page 1 =====")
    assert text.count("Rapport de démonstration") == 2
    assert text.index("===== Page 2 =====") > text.index("Rapport de démonstration")


def test_born_digital_pdf_extracts_french_and_arabic_text_without_ocr():
    engine = RecordingEngine()

    parsed = parse_image_with_pages(FIXTURES / "born-digital-fr-ar.pdf", engine=engine)

    assert engine.seen_pages == []
    assert parsed.document.engine.name == "pdfium"
    assert [[block.text for block in page.blocks] for page in parsed.document.pages] == [
        [
            "Rapport trimestriel",
            "Les résultats du trimestre sont présentés ci-dessous.",
            "Élément clé : la qualité de la reconnaissance.",
        ],
        ["التقرير الفصلي", "تعرض النتائج أدناه بالتفصيل"],  # logical order, not reversed
    ]


def test_mixed_pdf_sends_only_its_scanned_page_to_ocr(tmp_path):
    path = tmp_path / "mixed.pdf"
    with pikepdf.Pdf.new() as pdf:
        add_native_text_page(pdf)
        scanned = io.BytesIO()
        scan("01-french-article.png", (310, 439)).save(scanned, format="PDF", resolution=150)
        with pikepdf.Pdf.open(scanned) as scan_pdf:
            pdf.pages.extend(scan_pdf.pages)
        pdf.save(path)
    engine = RecordingEngine()

    parsed = parse_image_with_pages(path, engine=engine)

    assert engine.seen_pages == [1]
    native, scanned_page = parsed.document.pages
    # A 90° page rotation places the second source line to the left of the first.
    assert [block.text for block in native.blocks] == ["Deuxième ligne", "Rapport écrit"]
    assert scanned_page.blocks[0].id == "p1-b0"
    assert parsed.document.engine.name == "fixture"
    assert parsed.document.engine.config["native_pdf"]["page_indices"] == [0]


def test_native_text_blocks_sit_on_their_ink_in_the_rotated_cropped_page(tmp_path):
    path = tmp_path / "native.pdf"
    with pikepdf.Pdf.new() as pdf:
        add_native_text_page(pdf)
        pdf.save(path)

    parsed = parse_image_with_pages(path)

    (page,) = parsed.document.pages
    assert (page.width, page.height) == (271, 334)  # 130 x 160 pt crop box, rotated, at 150 dpi
    assert [block.reading_order for block in page.blocks] == [0, 1]
    with Image.open(io.BytesIO(parsed.page_images[0].image_bytes)) as raster:
        for block in page.blocks:
            left, top, right, bottom = block.bbox
            assert 0 <= left < right <= page.width and 0 <= top < bottom <= page.height
            assert raster.crop(block.bbox).convert("L").getextrema()[0] < 128


def test_scanned_page_with_a_native_stamp_is_still_sent_to_ocr(tmp_path):
    path = tmp_path / "stamped-scan.pdf"
    scanned = io.BytesIO()
    scan("01-french-article.png", (310, 439)).save(scanned, format="PDF", resolution=150)
    with pikepdf.Pdf.open(scanned) as pdf:
        page = pdf.pages[0]
        page.add_resource(helvetica(pdf), pikepdf.Name.Font, pikepdf.Name.Stamp)
        page.contents_add(pdf.make_stream(b"BT /Stamp 8 Tf 10 10 Td (Page 1) Tj ET"))
        pdf.save(path)
    engine = RecordingEngine()

    parsed = parse_image_with_pages(path, engine=engine)

    assert engine.seen_pages == [0]
    assert parsed.document.pages[0].blocks[0].text == "Rapport de démonstration"


def test_blank_and_plain_gray_pages_are_reported_without_ocr(tmp_path):
    path = tmp_path / "with-blanks.tiff"
    gray_paper = Image.new("RGB", (310, 439), (228, 228, 228))
    frames = [
        scan("01-french-article.png", (310, 439)),
        scan("10-blank.png", (310, 439)),
        gray_paper,
        scan("02-english-article.png", (310, 439)),
    ]
    frames[0].save(path, format="TIFF", save_all=True, append_images=frames[1:])
    engine = RecordingEngine()

    parsed = parse_image_with_pages(path, engine=engine)

    assert engine.seen_pages == [0, 3]
    assert [page.warnings for page in parsed.document.pages] == [[], ["Blank page"], ["Blank page"], []]
    assert [bool(page.blocks) for page in parsed.document.pages] == [True, False, False, True]
    assert [page.index for page in parsed.page_images] == [0, 1, 2, 3]


def test_only_the_golden_corpus_blank_page_is_treated_as_blank(tmp_path):
    names = sorted(path.name for path in CORPUS_PAGES.glob("*.png"))
    path = tmp_path / "corpus.tiff"
    frames = [scan(name) for name in names]  # full resolution: scan noise matters here
    frames[0].save(path, format="TIFF", save_all=True, append_images=frames[1:])

    parsed = parse_image_with_pages(path)

    blank = [names[page.index] for page in parsed.document.pages if "Blank page" in page.warnings]
    assert blank == ["10-blank.png"]


def test_page_where_ocr_finds_nothing_is_reported_blank(tmp_path):
    path = tmp_path / "speck.png"
    speck = Image.new("RGB", (310, 439), "white")
    speck.paste((0, 0, 0), (150, 200, 153, 203))  # dust: too dark to skip OCR, nothing to read
    speck.save(path)

    parsed = parse_image_with_pages(path, engine=FindsNothing())

    assert parsed.document.pages[0].warnings == ["Blank page"]


def test_single_blank_pdf_is_a_blank_page_without_ocr(tmp_path):
    path = tmp_path / "blank.pdf"
    with pikepdf.Pdf.new() as pdf:
        pdf.add_blank_page()
        pdf.save(path)
    engine = RecordingEngine()

    parsed = parse_image_with_pages(path, engine=engine)

    assert engine.seen_pages == []
    assert parsed.document.page_count == 1
    assert parsed.document.pages[0].warnings == ["Blank page"]
    assert parsed.document.pages[0].blocks == []
    assert parsed.document.overlay_engine is None


def pdf_of_three_scans(path: Path) -> None:
    first = scan("01-french-article.png", (310, 439))
    second = scan("02-english-article.png", (248, 351))
    third = scan("03-arabic-article.png", (217, 307))
    first.save(path, format="PDF", save_all=True, append_images=[second, third], resolution=150)


def test_ocr_failure_keeps_successful_pdf_pages_and_the_failed_page_position(tmp_path):
    path = tmp_path / "with-failed-page.pdf"
    pdf_of_three_scans(path)
    engine = FailingOnPage(1, EngineUnavailableError("inference failed for page 1"))

    parsed = parse_image_with_pages(path, engine=engine)

    assert parsed.document.page_count == 3
    assert [image.index for image in parsed.page_images] == [0, 1, 2]
    first_page, failed_page, last_page = parsed.document.pages
    assert first_page.blocks[0].id == "p0-b0"
    assert failed_page.index == 1
    assert failed_page.blocks == []
    assert failed_page.text_lines == []
    assert failed_page.warnings == ["OCR parse failed (EngineUnavailableError)"]
    assert last_page.blocks[0].id == "p2-b0"
    assert parsed.document.overlay_engine is not None


def test_unexpected_engine_exception_is_not_downgraded_to_a_page_warning(tmp_path):
    path = tmp_path / "three.pdf"
    pdf_of_three_scans(path)

    with pytest.raises(RuntimeError, match="adapter bug"):
        parse_image_with_pages(path, engine=FailingOnPage(1, RuntimeError("adapter bug")))


@pytest.mark.parametrize(
    ("fmt", "source", "phone_orientation"),
    [
        ("PNG", "01-french-article.png", False),
        ("JPEG", "02-english-article.png", False),
        ("JPEG", "08-skewed-french.png", True),
    ],
    ids=["png-scan", "jpeg-scan", "skewed-phone-photo"],
)
def test_scans_and_skewed_phone_photo_use_the_same_parse_path(
    tmp_path, fmt, source, phone_orientation
):
    path = tmp_path / "scan"
    image = scan(source, (310, 439))
    if phone_orientation:
        # Simulate a phone storing the rotated raster with its display orientation in EXIF.
        exif = Image.Exif()
        exif[0x0112] = 6
        image.transpose(Image.Transpose.ROTATE_90).save(path, format=fmt, exif=exif)
    else:
        image.save(path, format=fmt)

    parsed = parse_image_with_pages(path)

    assert parsed.document.source.mime == f"image/{fmt.lower()}"
    assert parsed.document.page_count == 1
    (page,) = parsed.document.pages
    assert (page.width, page.height) == (310, 439)
    assert page.blocks[0].id == "p0-b0"
    with Image.open(io.BytesIO(parsed.page_images[0].image_bytes)) as normalized:
        assert (normalized.format, normalized.mode, normalized.size) == ("PNG", "RGB", (310, 439))
