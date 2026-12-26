import io

import pikepdf
import pypdfium2 as pdfium
from PIL import Image

from ocrd_v2 import (
    SCHEMA_VERSION,
    NormalizedPage,
    canonical_to_reflowed_pdf,
    validate_canonical_document,
)


def block(order, kind, text, **fields):
    return {
        "id": f"block-{order}",
        "reading_order": order,
        "type": kind,
        "bbox": [10, 20, 90, 60],
        "text": text,
        **fields,
    }


def document(*pages, schema_version=SCHEMA_VERSION):
    return {
        "schema_version": schema_version,
        "document_id": "doc_reflowed",
        "source": {
            "sha256": "c" * 64, "mime": "image/png", "name": "scan.png", "size_bytes": 10,
        },
        "page_count": len(pages),
        "languages": ["fra", "ara"],
        "engine": {"name": "fixture", "model": "m", "pipeline_version": "1"},
        "pages": [
            {"index": index, "width": 100, "height": 100, "blocks": blocks}
            for index, blocks in enumerate(pages)
        ],
    }


def test_reflowed_pdf_keeps_logical_text_and_embeds_fonts_for_both_scripts():
    arabic = "اللغة العربية جميلة"
    mixed = "نص عربي مع كلمة Paris داخل الجملة"
    mixed_with_number = "نص عربي، ثم French 123، ثم كلمة أخرى."
    french = "Résumé de l’année"
    canonical = validate_canonical_document(document([
        block(2, "paragraph", "", markdown=f"Le paragraphe est bilingue.\n\n{arabic}"),
        block(0, "heading", french),
        block(1, "paragraph", "Élève à Montréal."),
        block(3, "paragraph", mixed),
        block(4, "paragraph", mixed_with_number),
    ], schema_version="1.0.0"))
    before = canonical.model_dump()

    pdf_bytes = canonical_to_reflowed_pdf(canonical)

    assert canonical.model_dump() == before
    with pdfium.PdfDocument(pdf_bytes) as pdf:
        assert len(pdf) == 1
        page = pdf[0]
        text_page = page.get_textpage()
        text = text_page.get_text_range()
        assert text.index(french) < text.index("Élève à Montréal.") < text.index(arabic)
        assert text_page.get_charbox(text.index(arabic))[0] > page.get_width() / 2
        start = text.index(mixed)
        paris = text.index("Paris")
        visual_order = [start + len(mixed) - 1, paris, paris + 4, start]
        x_coordinates = [text_page.get_charbox(index)[0] for index in visual_order]
        assert x_coordinates == sorted(set(x_coordinates))
        assert text_page.get_charbox(text.index("French"))[0] < (
            text_page.get_charbox(text.index("123"))[0]
        )
        assert page.render().to_pil().convert("L").getextrema()[0] < 128
        assert not any("\ufb50" <= ch <= "\ufdff" or "\ufe70" <= ch <= "\ufeff" for ch in text)
    with pikepdf.Pdf.open(io.BytesIO(pdf_bytes)) as pdf:
        assert pdf.check_pdf_syntax() == []
        fonts = list(pdf.pages[0].Resources.Font.values())
        names = {str(font.BaseFont) for font in fonts}
        for family in ("Amiri", "Liberation"):
            assert any(family in name for name in names)
        assert all("/FontFile2" in font.DescendantFonts[0].FontDescriptor for font in fonts)


def test_reflowed_pdf_has_no_build_time_font_timestamps(monkeypatch):
    canonical = document([block(0, "heading", "Résumé"), block(1, "paragraph", "تقرير")])
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1700000000")
    first = canonical_to_reflowed_pdf(canonical)
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1800000000")
    second = canonical_to_reflowed_pdf(canonical)

    assert first == second


def test_reflowed_pdf_keeps_structure_and_blank_pages():
    formula = r"\frac{a_1}{b} < x * y"
    canonical = document(
        [
            block(0, "heading", "Résultats"),
            block(1, "list", "1. Première étape\n2. Deuxième étape"),
            block(2, "table", "Ville\tTotal\nLyon\t25"),
            block(3, "table", "", html=(
                '<table><tr><th colspan="2">Total mensuel</th></tr>'
                '<tr><td>Avril</td><td>18</td></tr></table>'
            )),
            block(4, "formula", "", latex=formula),
        ],
        [],
        [],
        [block(0, "paragraph", "Fin du document")],
        [],
    )

    pdf_bytes = canonical_to_reflowed_pdf(canonical)

    with pdfium.PdfDocument(pdf_bytes) as pdf:
        assert len(pdf) == 5
        text = pdf[0].get_textpage().get_text_range()
        contents = [
            "Résultats", "Première étape", "Deuxième étape", "Ville", "Total", "Lyon", "25",
            "Total mensuel", "Avril", "18", formula,
        ]
        positions = [text.index(content) for content in contents]
        assert positions == sorted(positions)
        for index in (1, 2, 4):
            blank_page = pdf[index]
            assert blank_page.get_textpage().get_text_range() == ""
            assert blank_page.render().to_pil().convert("L").getextrema() == (255, 255)
        assert pdf[3].get_textpage().get_text_range() == "Fin du document"
    with pikepdf.Pdf.open(io.BytesIO(pdf_bytes)) as pdf:
        assert str(pdf.Root.Outlines.First.Title) == "Résultats"


def test_reflowed_content_can_overflow_before_the_next_source_page():
    first = "\n\n".join(f"Paragraphe {number:03d}" for number in range(100))
    canonical = document(
        [block(0, "paragraph", "", markdown=first)],
        [block(0, "paragraph", "Page suivante")],
    )

    with pdfium.PdfDocument(canonical_to_reflowed_pdf(canonical)) as pdf:
        assert len(pdf) >= 3
        texts = [page.get_textpage().get_text_range() for page in pdf]
        assert "Paragraphe 000" in texts[0]
        assert "Paragraphe 099" in texts[-2]
        assert texts[-1] == "Page suivante"


def test_reflowed_pdf_renders_html_only_blocks():
    canonical = document([
        block(0, "heading", "", html="<h1>Rapport annuel</h1>"),
        block(1, "paragraph", "", html="<p>Un paragraphe <em>en français</em>.</p>"),
        block(2, "list", "", html="<ol><li>Premier élément</li><li>Deuxième élément</li></ol>"),
    ])

    pdf_bytes = canonical_to_reflowed_pdf(canonical)

    with pdfium.PdfDocument(pdf_bytes) as pdf:
        text = pdf[0].get_textpage().get_text_range()
        expected = [
            "Rapport annuel",
            "Un paragraphe en français.",
            "Premier élément",
            "Deuxième élément",
        ]
        offsets = [text.index(phrase) for phrase in expected]
        assert offsets == sorted(offsets)
    with pikepdf.Pdf.open(io.BytesIO(pdf_bytes)) as pdf:
        assert str(pdf.Root.Outlines.First.Title) == "Rapport annuel"


def test_reflowed_pdf_wraps_an_unbroken_heading_within_the_page():
    heading = "A" * 120
    canonical = document([block(0, "heading", heading)])

    with pdfium.PdfDocument(canonical_to_reflowed_pdf(canonical)) as pdf:
        page = pdf[0]
        text_page = page.get_textpage()
        text = text_page.get_text_range()
        assert text.count("A") == len(heading)
        assert len(text.splitlines()) > 1
        assert all(
            text_page.get_charbox(index)[2] < page.get_width()
            for index in range(text_page.count_chars())
        )


def test_reflowed_pdf_embeds_only_the_canonical_figure_crop():
    image = Image.new("RGB", (200, 200), "blue")
    image.paste("red", (20, 40, 180, 120))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    raster = NormalizedPage(index=0, width=200, height=200, image_bytes=buffer.getvalue())
    canonical = document([
        block(0, "figure", "Schéma"),
        block(1, "paragraph", "", markdown=(
            'Voir [le rapport](https://example.invalid/report).\n\n'
            '![Une image externe](https://example.invalid/image.png)\n\n'
            '<img src="file:///outside.png"><style>p { display: none; }</style>'
        )),
    ])

    pdf_bytes = canonical_to_reflowed_pdf(canonical, page_images=[raster])

    with pikepdf.Pdf.open(io.BytesIO(pdf_bytes)) as pdf:
        assert "/Annots" not in pdf.pages[0]
        images = [
            image for image in pdf.pages[0].Resources.XObject.values()
            if image.Subtype == "/Image"
        ]
        assert len(images) == 1
        crop = pikepdf.PdfImage(images[0]).as_pil_image()
        assert crop.size == (160, 80)
        assert crop.convert("RGB").getcolors() == [(160 * 80, (255, 0, 0))]
    with pdfium.PdfDocument(pdf_bytes) as pdf:
        text = pdf[0].get_textpage().get_text_range()
        assert "Schéma" in text
        assert "Voir le rapport." in text
    with pdfium.PdfDocument(canonical_to_reflowed_pdf(canonical)) as pdf:
        assert "[Figure: Schéma]" in pdf[0].get_textpage().get_text_range()
