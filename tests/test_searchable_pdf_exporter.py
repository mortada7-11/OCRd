import io
import json
import random
from dataclasses import replace
from pathlib import Path

import pikepdf
import pypdfium2 as pdfium
import pytest
from PIL import Image
from verapdf import assert_verapdf_accepts, needs_verapdf

from ocrd_v2 import (
    SCHEMA_VERSION,
    ExportError,
    NormalizedPage,
    canonical_to_searchable_pdf,
    normalize_image,
    pdfa_2b_problems,
)

PAGE_W = 600
PAGE_H = 800


def page_image(index: int = 0, size: tuple[int, int] = (PAGE_W, PAGE_H), dpi=None) -> NormalizedPage:
    """A patterned page raster (stripes + a dark 'stamp') so appearance changes are visible."""
    width, height = size
    image = Image.new("RGB", size, (250, 248, 240))
    for y in range(0, height, 40):
        for x in range(width):
            image.putpixel((x, y), (40, 60, 200))
    for y in range(height // 2, height // 2 + 60):
        for x in range(width // 3, width // 3 + 90):
            image.putpixel((x, y), (180, 20, 30))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", **({"dpi": (dpi, dpi)} if dpi else {}))
    return NormalizedPage(index=index, width=width, height=height, image_bytes=buffer.getvalue())


def line(order: int, text: str, bbox: list[float], **fields) -> dict:
    return {"bbox": bbox, "reading_order": order, "text": text, **fields}


def document(*pages_lines: list[dict], blocks=None) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "document_id": "doc_test",
        "source": {"sha256": "c" * 64, "mime": "image/png", "name": "scan.png", "size_bytes": 10},
        "page_count": len(pages_lines),
        "languages": ["fra", "ara", "eng"],
        "warnings": [],
        "engine": {"name": "fixture", "model": "m", "pipeline_version": "1"},
        "overlay_engine": (
            {"name": "fixture-overlay", "model": "m", "pipeline_version": "1"} if any(pages_lines) else None
        ),
        "pages": [
            {
                "index": i,
                "width": PAGE_W,
                "height": PAGE_H,
                "blocks": (blocks or {}).get(i, []),
                "text_lines": lines,
            }
            for i, lines in enumerate(pages_lines)
        ],
    }


def extracted_lines(pdf_bytes: bytes) -> list[list[str]]:
    """Text per page as PDFium (Chrome's PDF engine) extracts it, split into non-empty lines."""
    pdf = pdfium.PdfDocument(pdf_bytes)
    pages = []
    for page in pdf:
        text = page.get_textpage().get_text_range()
        pages.append([row.strip() for row in text.replace("\r", "").split("\n") if row.strip()])
    return pages


def rendered(pdf_bytes: bytes, page_index: int, size: tuple[int, int]) -> Image.Image:
    page = pdfium.PdfDocument(pdf_bytes)[page_index]
    return page.render(scale=size[0] / page.get_width()).to_pil().convert("RGB").resize(size)


def mean_abs_diff(a: Image.Image, b: Image.Image) -> float:
    pa, pb = a.tobytes(), b.tobytes()
    return sum(abs(x - y) for x, y in zip(pa, pb)) / len(pa)


def test_page_shows_the_original_raster_unchanged_with_an_invisible_text_layer():
    image = page_image(dpi=150)
    doc = document([line(0, "TEXTE INVISIBLE SUR LA PAGE", [40, 40, 560, 140])])

    pdf_bytes = canonical_to_searchable_pdf(doc, page_images=[image])

    page = pdfium.PdfDocument(pdf_bytes)[0]
    assert (page.get_width(), page.get_height()) == (PAGE_W * 72 / 150, PAGE_H * 72 / 150)
    with Image.open(io.BytesIO(image.image_bytes)) as original:
        assert mean_abs_diff(rendered(pdf_bytes, 0, original.size), original.convert("RGB")) < 1.0
    assert extracted_lines(pdf_bytes) == [["TEXTE INVISIBLE SUR LA PAGE"]]


MIXED_DIRECTION_LINES = [
    "اللغة العربية جميلة",
    "الصفحة 12 من 30",
    "رقم الملف ١٢٣٤ لسنة ٢٠٢٦",
    "نص عربي مع كلمة Paris داخل الجملة",
    "المرجع (رقم 45) مرفق.",
    "هل هذا صحيح؟",
    "مَرْحَبًا بِكُمْ",
    "Le mot عربي au milieu de la phrase.",
    "Réf. 2026/045 — objet : تقرير شهري",
    "Total: 1 250,50 € (TTC)",
    "OBJ : مَرْحَبًا بِكُمْ في الرباط",
    "objet : تقرير 12 شهري",
    "Voir (المرجع السابق) ici",
    "نص مع Rapport annuel 2026 داخل",
    "REF : ٤٥/٢٠٢٦ بتاريخ 12/03",
]


def test_arabic_and_mixed_lines_extract_as_the_exact_logical_canonical_text():
    lines = [
        line(i, text, [40, 20 + i * 50, 560, 50 + i * 50]) for i, text in enumerate(MIXED_DIRECTION_LINES)
    ]

    pdf_bytes = canonical_to_searchable_pdf(document(lines), page_images=[page_image()])

    with pikepdf.Pdf.open(io.BytesIO(pdf_bytes)) as pdf:
        assert pdf.check_pdf_syntax() == []
    extracted = extracted_lines(pdf_bytes)[0]
    assert extracted == MIXED_DIRECTION_LINES
    assert not any("\ufb50" <= ch <= "\ufdff" or "\ufe70" <= ch <= "\ufeff" for ch in "".join(extracted))


def test_multi_page_document_keeps_column_reading_order_and_blank_pages():
    two_columns = [
        line(0, "Titre sur toute la largeur", [40, 30, 560, 60]),
        line(1, "Colonne gauche ligne un", [40, 100, 280, 125]),
        line(2, "Colonne gauche ligne deux", [40, 135, 280, 160]),
        line(3, "Colonne droite ligne un", [320, 100, 560, 125]),
        line(4, "Colonne droite ligne deux", [320, 135, 560, 160]),
        line(5, "Pied de page commun", [40, 700, 560, 725]),
    ]
    arabic_columns = [
        line(0, "العمود الأيمن السطر الأول", [320, 100, 560, 125]),
        line(1, "العمود الأيمن السطر الثاني", [320, 135, 560, 160]),
        line(2, "العمود الأيسر السطر الأول", [40, 100, 280, 125]),
        line(3, "العمود الأيسر السطر الثاني", [40, 135, 280, 160]),
    ]
    doc = document(two_columns, [], arabic_columns)

    pdf_bytes = canonical_to_searchable_pdf(doc, page_images=[page_image(i) for i in range(3)])

    assert extracted_lines(pdf_bytes) == [
        [entry["text"] for entry in two_columns],
        [],
        [entry["text"] for entry in arabic_columns],
    ]


def block(block_id: str, kind: str, order: int, text: str, bbox: list[float]) -> dict:
    return {"id": block_id, "type": kind, "bbox": bbox, "reading_order": order, "text": text}


def test_pages_without_text_lines_fall_back_to_block_text_in_block_boxes():
    blocks = [
        block("t", "table", 1, "Région\tPages\nNord\t1250", [40, 200, 560, 260]),
        block("h", "heading", 0, "Rapport mensuel", [40, 40, 560, 80]),
        block("f", "figure", 2, "Logo du ministère", [40, 300, 200, 400]),
        block("p", "paragraph", 3, "اللغة العربية\nجميلة جدا", [40, 450, 560, 510]),
    ]
    doc = document([], blocks={0: blocks})

    pdf_bytes = canonical_to_searchable_pdf(doc, page_images=[page_image()])

    assert extracted_lines(pdf_bytes) == [
        ["Rapport mensuel", "Région Pages", "Nord 1250", "اللغة العربية", "جميلة جدا"]
    ]


def test_neighbouring_lines_whose_boxes_touch_or_slightly_overlap_stay_separate():
    doc = document(
        [
            line(0, "Première ligne du message", [40, 100, 560, 130]),
            line(1, "Deuxième ligne collée", [40, 130, 560, 160]),
            line(2, "Troisième ligne chevauchante", [40, 157, 560, 187]),
        ]
    )

    pdf_bytes = canonical_to_searchable_pdf(doc, page_images=[page_image()])

    assert extracted_lines(pdf_bytes) == [
        ["Première ligne du message", "Deuxième ligne collée", "Troisième ligne chevauchante"]
    ]


def test_lines_sharing_a_row_extract_as_one_line_with_each_text_intact():
    doc = document(
        [
            # French first, Arabic reference to its right
            line(0, "FM : Direction régionale", [40, 40, 300, 70]),
            line(1, "رقم المرجع ٤٥", [380, 42, 560, 68]),
            # Arabic first (right), French to its left
            line(2, "المملكة المغربية وزارة الداخلية", [330, 100, 560, 130]),
            line(3, "Royaume du Maroc", [40, 101, 260, 129]),
            # a short line in a wide box, then the next line
            line(4, "1", [40, 200, 560, 230]),
            line(5, "Suite du texte", [40, 236, 560, 266]),
        ]
    )

    pdf_bytes = canonical_to_searchable_pdf(doc, page_images=[page_image()])

    assert extracted_lines(pdf_bytes) == [
        [
            "FM : Direction régionale رقم المرجع ٤٥",
            "المملكة المغربية وزارة الداخلية Royaume du Maroc",
            "1",
            "Suite du texte",
        ]
    ]


NEIGHBOUR_PAIRS = [  # (first, second) in reading order: (text, x0, x1)
    (("OBJ : Rapport", 40, 300), ("تقرير شهري عن الوضع", 330, 560)),
    (("Rabat", 40, 200), ("رقم 45 المرجع Paris", 330, 560)),
    (("المرجع السابق", 40, 300), ("Direction de la sécurité", 330, 560)),
    (("المملكة المغربية", 330, 560), ("وزارة الداخلية", 40, 300)),
    (("رقم ٤٥", 400, 560), ("Direction régionale de Rabat", 40, 380)),
]


@pytest.mark.parametrize(("first", "second"), NEIGHBOUR_PAIRS)
def test_neighbouring_lines_at_any_vertical_offset_extract_intact_in_reading_order(first, second):
    for dy in range(0, 41, 2):
        doc = document(
            [
                line(0, first[0], [first[1], 100, first[2], 130]),
                line(1, second[0], [second[1], 100 + dy, second[2], 130 + dy]),
            ]
        )

        extracted = extracted_lines(canonical_to_searchable_pdf(doc, page_images=[page_image()]))[0]

        assert extracted in ([first[0], second[0]], [f"{first[0]} {second[0]}"]), f"dy={dy}"


def test_spaces_stay_narrower_than_the_pdfjs_word_gap_even_in_stretched_lines():
    # pdf.js splits a line into word items at spaces of 0.6 em or more, then leaves
    # Arabic words in visual order; box-filling stretch must not widen spaces that far.
    doc = document([line(0, "اللغة العربية جميلة", [40, 40, 560, 70]), line(1, "a b", [40, 100, 560, 130])])
    pdf_bytes = canonical_to_searchable_pdf(doc, page_images=[page_image()])

    with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        cid_font = pdf.pages[0].Resources.Font.F0.DescendantFonts[0]
        space_code, (space_width,) = int(cid_font.W[0]), cid_font.W[1]
        stretches = [
            float(instruction.operands[0])
            for instruction in pikepdf.parse_content_stream(pdf.pages[0])
            if str(instruction.operator) == "Tz"
        ]
    assert max(stretches) == 200  # both lines are stretched to fill their boxes
    assert float(space_width) / 1000 * max(stretches) / 100 < 0.6
    assert space_code > 0


def test_lines_of_very_different_sizes_stay_separate_lines():
    doc = document(
        [
            line(0, "TITRE PRINCIPAL", [40, 40, 560, 160]),
            line(1, "سطر صغير تحت العنوان", [300, 160, 560, 175]),
            line(2, "petite ligne", [40, 175, 200, 190]),
        ]
    )

    assert extracted_lines(canonical_to_searchable_pdf(doc, page_images=[page_image()])) == [
        ["TITRE PRINCIPAL", "سطر صغير تحت العنوان", "petite ligne"]
    ]


def test_each_line_is_selectable_at_its_position_on_the_page():
    entries = [
        line(0, "En-tête à gauche", [40, 40, 300, 70]),
        line(1, "رقم المرجع", [380, 40, 560, 70]),
        line(2, "Signature en bas", [300, 700, 560, 730]),
    ]
    pdf_bytes = canonical_to_searchable_pdf(document(entries), page_images=[page_image()], dpi=72)
    textpage = pdfium.PdfDocument(pdf_bytes)[0].get_textpage()
    text = textpage.get_text_range()

    for entry in entries:
        x0, y0, x1, y1 = entry["bbox"]  # 72 dpi: one pixel is one point
        start = text.index(entry["text"])
        for index in range(start, start + len(entry["text"])):
            left, bottom, right, top = textpage.get_charbox(index)
            assert x0 - 0.01 <= left <= right <= x1 + 0.01
            assert PAGE_H - y1 - 0.01 <= bottom <= top <= PAGE_H - y0 + 0.01


def test_missing_page_image_is_an_export_error():
    doc = document([line(0, "page un", [40, 40, 300, 70])], [line(0, "page deux", [40, 40, 300, 70])])

    with pytest.raises(ExportError, match="page 2"):
        canonical_to_searchable_pdf(doc, page_images=[page_image(0)])


def test_output_is_deterministic():
    doc = document(
        [line(0, "Rapport", [40, 40, 300, 70]), line(1, "اللغة العربية", [300, 100, 560, 130])], []
    )
    images = [page_image(0), page_image(1)]

    assert canonical_to_searchable_pdf(doc, page_images=images) == canonical_to_searchable_pdf(
        doc, page_images=images
    )


PDFA_DOC_LINES = [
    line(0, "Rapport mensuel", [40, 40, 400, 70]),
    line(1, "اللغة العربية جميلة", [300, 100, 560, 130]),
]


def test_pdfa_mode_writes_pdfa_2b_identification_output_intent_and_the_same_text():
    pdf_bytes = canonical_to_searchable_pdf(
        document(PDFA_DOC_LINES, []), page_images=[page_image(0), page_image(1)], pdfa=True
    )

    assert pdfa_2b_problems(pdf_bytes) == []
    with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        metadata = pdf.open_metadata()
        assert (metadata["pdfaid:part"], metadata["pdfaid:conformance"]) == ("2", "B")
        assert metadata["dc:title"] == "scan.png"
        intent = pdf.Root.OutputIntents[0]
        assert intent.S == "/GTS_PDFA1" and intent.DestOutputProfile.N == 3
    assert extracted_lines(pdf_bytes) == [["Rapport mensuel", "اللغة العربية جميلة"], []]


def test_pdfa_checker_flags_a_plain_searchable_pdf():
    plain = canonical_to_searchable_pdf(document(PDFA_DOC_LINES), page_images=[page_image()])

    problems = "\n".join(pdfa_2b_problems(plain))

    assert "pdfaid" in problems
    assert "OutputIntent" in problems


@pytest.mark.parametrize("show", ["[<0000>] TJ", "<0000> '", "0 0 <0000> \""])
def test_pdfa_checker_flags_notdef_shown_by_any_text_operator(show):
    pdf_bytes = canonical_to_searchable_pdf(document(PDFA_DOC_LINES), page_images=[page_image()], pdfa=True)
    with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        page = pdf.pages[0]
        page.Contents = pdf.make_stream(page.Contents.read_bytes() + f"\nBT /F0 12 Tf {show} ET".encode())
        output = io.BytesIO()
        pdf.save(output)

    assert any(".notdef" in problem for problem in pdfa_2b_problems(output.getvalue()))


def test_pdfa_checker_flags_pages_outside_the_pdfa_size_limits():
    pdf_bytes = canonical_to_searchable_pdf(document(PDFA_DOC_LINES), page_images=[page_image()], pdfa=True)
    with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        pdf.pages[0].MediaBox = pikepdf.Array([0, 0, 2, 20000])
        output = io.BytesIO()
        pdf.save(output)

    assert any("page 1 size" in problem for problem in pdfa_2b_problems(output.getvalue()))


def test_pdfa_output_is_deterministic():
    images = [page_image()]
    first = canonical_to_searchable_pdf(document(PDFA_DOC_LINES), page_images=images, pdfa=True)
    assert first == canonical_to_searchable_pdf(document(PDFA_DOC_LINES), page_images=images, pdfa=True)


@needs_verapdf
def test_pdfa_output_is_compliant_according_to_verapdf(tmp_path):
    (jpeg,) = normalize_image(noisy_scan_jpeg(progressive=True))
    images = [page_image(0), replace(jpeg, index=1), page_image(2)]
    pdf_bytes = canonical_to_searchable_pdf(
        document(PDFA_DOC_LINES, PDFA_DOC_LINES, []), page_images=images, pdfa=True
    )

    assert_verapdf_accepts(pdf_bytes, tmp_path / "searchable.pdf")


CORPUS = Path(__file__).resolve().parents[1] / "eval" / "corpus"
CORPUS_PAGES = ("03-arabic-article", "04-mixed-languages", "05-two-column", "10-blank")


def corpus_fixture() -> tuple[dict, list[NormalizedPage]]:
    """Golden-corpus scans (Arabic, mixed, two-column, blank) with ground-truth blocks."""
    ground_truth = json.loads((CORPUS / "ground_truth.json").read_text("utf-8"))
    truth = {page["page_id"]: page for page in ground_truth["pages"]}
    pages, images = [], []
    for index, page_id in enumerate(CORPUS_PAGES):
        page = truth[page_id]
        blocks = [
            block(item["id"], "heading" if item["type"] == "subheading" else item["type"],
                  item["reading_order"], item["text"], item["bbox"])
            for item in page["blocks"]
        ]
        pages.append({"index": index, "width": page["width"], "height": page["height"], "blocks": blocks})
        data = (CORPUS / page["file"]).read_bytes()
        images.append(
            NormalizedPage(index=index, width=page["width"], height=page["height"], image_bytes=data)
        )
    doc = document(*([[]] * len(pages)))
    doc["pages"] = pages
    return doc, images


def test_golden_corpus_scans_export_as_valid_pdfa_with_block_text_in_reading_order():
    doc, images = corpus_fixture()

    pdf_bytes = canonical_to_searchable_pdf(doc, page_images=images, pdfa=True, dpi=150)  # corpus scan dpi

    assert pdfa_2b_problems(pdf_bytes) == []
    expected = [
        [b["text"] for b in sorted(page["blocks"], key=lambda b: b["reading_order"])] for page in doc["pages"]
    ]
    assert extracted_lines(pdf_bytes) == expected
    page = pdfium.PdfDocument(pdf_bytes)[0]
    assert (round(page.get_width(), 1), round(page.get_height(), 1)) == (595.2, 841.9)  # A4 at 150 dpi
    with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        for pdf_page, image in zip(pdf.pages, images):
            embedded = pikepdf.PdfImage(pdf_page.Resources.XObject.Im0).as_pil_image()
            with Image.open(io.BytesIO(image.image_bytes)) as original:
                assert embedded.mode == original.mode and embedded.tobytes() == original.tobytes()


def test_page_size_uses_explicit_dpi_then_default_300_dpi():
    doc = document([])
    explicit = pdfium.PdfDocument(
        canonical_to_searchable_pdf(doc, page_images=[page_image(dpi=150)], dpi=200)
    )[0]
    default = pdfium.PdfDocument(canonical_to_searchable_pdf(doc, page_images=[page_image()]))[0]

    assert (explicit.get_width(), explicit.get_height()) == (216, 288)
    assert (default.get_width(), default.get_height()) == (144, 192)


@pytest.mark.parametrize("metadata_dpi", [10, 72, 96])
def test_implausible_or_software_default_image_dpi_falls_back_to_300_dpi(metadata_dpi):
    # 72/96 dpi are what editors and screenshots write when no scan resolution is known.
    image = page_image(dpi=metadata_dpi)
    page = pdfium.PdfDocument(canonical_to_searchable_pdf(document([]), page_images=[image]))[0]

    assert (page.get_width(), page.get_height()) == (144, 192)


@pytest.mark.parametrize("dpi", [0.0, -150.0, float("nan"), float("inf")])
def test_invalid_explicit_dpi_is_an_export_error(dpi):
    with pytest.raises(ExportError, match="dpi"):
        canonical_to_searchable_pdf(document([]), page_images=[page_image()], dpi=dpi)


def test_page_too_small_for_a_pdf_page_is_an_export_error():
    doc = document([])
    doc["pages"][0].update(width=8, height=8)
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(buffer, format="PNG")  # 1.9 pt at 300 dpi
    tiny = NormalizedPage(index=0, width=8, height=8, image_bytes=buffer.getvalue())

    with pytest.raises(ExportError, match="page 1"):
        canonical_to_searchable_pdf(doc, page_images=[tiny])


def noisy_scan_jpeg(mode="RGB", **save) -> bytes:
    rng = random.Random(4)
    image = Image.new(mode, (PAGE_W, PAGE_H))
    sample_count = PAGE_W * PAGE_H * len(image.getbands())
    image.frombytes(bytes(rng.randrange(180, 256) for _ in range(sample_count)))
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=85, **save)
    return buffer.getvalue()


@pytest.mark.parametrize(
    "save",
    [{}, {"progressive": True}, {"keep_rgb": True}, {"mode": "L"}],
    ids=["baseline", "progressive", "rgb", "grayscale"],
)
def test_jpeg_scans_are_embedded_as_the_original_jpeg_not_re_encoded(save):
    jpeg = noisy_scan_jpeg(**save)
    (image,) = normalize_image(jpeg)

    pdf_bytes = canonical_to_searchable_pdf(document([]), page_images=[image], pdfa=True)

    assert len(pdf_bytes) < len(jpeg) + 20_000  # lossless PNG data would be several times larger
    with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        embedded = pdf.pages[0].Resources.XObject.Im0
        assert embedded.Filter == "/DCTDecode" and embedded.read_raw_bytes() == image.source_jpeg
    with Image.open(io.BytesIO(image.image_bytes)) as normalized:
        assert mean_abs_diff(rendered(pdf_bytes, 0, normalized.size), normalized) < 2.0
    assert pdfa_2b_problems(pdf_bytes) == []


def test_page_images_deeper_than_8_bits_are_rejected_not_clipped():
    buffer = io.BytesIO()
    Image.new("I;16", (PAGE_W, PAGE_H), 1000).save(buffer, format="PNG")
    image = NormalizedPage(index=0, width=PAGE_W, height=PAGE_H, image_bytes=buffer.getvalue())

    with pytest.raises(ExportError, match="8-bit"):
        canonical_to_searchable_pdf(document([]), page_images=[image])


def test_text_lines_are_extractable_in_logical_reading_order():
    doc = document(
        [
            line(1, "Ceci est un paragraphe français.", [40, 120, 560, 150]),
            line(0, "Rapport annuel", [40, 40, 400, 80]),
            line(2, "اللغة العربية جميلة", [200, 200, 560, 230], language="ara"),
            line(3, "The final English line.", [40, 280, 560, 310], language="eng"),
        ]
    )

    pdf_bytes = canonical_to_searchable_pdf(doc, page_images=[page_image()])

    assert pdf_bytes.startswith(b"%PDF-")
    assert extracted_lines(pdf_bytes) == [
        [
            "Rapport annuel",
            "Ceci est un paragraphe français.",
            "اللغة العربية جميلة",
            "The final English line.",
        ]
    ]
