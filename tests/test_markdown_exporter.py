import io
import json

from PIL import Image

from ocrd_v2 import SCHEMA_VERSION, NormalizedPage, canonical_to_json, canonical_to_markdown
from ocrd_v2.sanitize import sanitize_markdown

PAGE_W = 1000
PAGE_H = 1400


def block(block_id: str, kind: str, order: int, text: str = "", **fields) -> dict:
    return {
        "id": block_id,
        "type": kind,
        "bbox": fields.pop("bbox", [10.0, 10.0 + order * 50, 900.0, 50.0 + order * 50]),
        "reading_order": order,
        "text": text,
        **fields,
    }


def document(*pages: list[dict]) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "document_id": "doc_test",
        "source": {"sha256": "b" * 64, "mime": "image/png", "name": "t.png", "size_bytes": 10},
        "page_count": len(pages),
        "languages": ["fra", "ara"],
        "warnings": [],
        "engine": {"name": "fixture", "model": "m", "pipeline_version": "1"},
        "pages": [
            {"index": i, "width": PAGE_W, "height": PAGE_H, "blocks": blocks}
            for i, blocks in enumerate(pages)
        ],
    }


def test_headings_and_paragraphs_follow_reading_order_with_logical_arabic():
    doc = document(
        [
            block("b2", "paragraph", 2, "اللغة العربية جميلة"),
            block("b0", "heading", 0, "Rapport annuel", markdown="# Rapport annuel"),
            block("b1", "paragraph", 1, "Ceci est un paragraphe français."),
        ]
    )

    result = canonical_to_markdown(doc)

    assert result.markdown == (
        "<!-- page 1 -->\n\n"
        "# Rapport annuel\n\n"
        "Ceci est un paragraphe français.\n\n"
        "اللغة العربية جميلة\n"
    )
    assert result.assets == ()


def test_heading_and_list_without_markdown_are_structured_from_text():
    doc = document(
        [
            block("h", "heading", 0, "Résumé"),
            block("l", "list", 1, "Premier point\n• Deuxième point\n3. Troisième point"),
        ]
    )

    markdown = canonical_to_markdown(doc).markdown

    assert markdown == (
        "<!-- page 1 -->\n\n"
        "## Résumé\n\n"
        "- Premier point\n- Deuxième point\n3. Troisième point\n"
    )


def test_tables_prefer_gfm_then_html_then_tab_separated_text():
    gfm = "| Région | Pages |\n| --- | --- |\n| Nord | 1250 |"
    html = "<table><tr><th>المنطقة</th></tr><tr><td colspan=\"2\">الشمال</td></tr></table>"
    doc = document(
        [
            block("t0", "table", 0, "ignored", markdown=gfm, html="<table></table>"),
            block("t1", "table", 1, "ignored", html=html),
            block("t2", "table", 2, "Nom\tA|B\nAlice\t42"),
        ]
    )

    markdown = canonical_to_markdown(doc).markdown

    assert markdown == (
        "<!-- page 1 -->\n\n"
        f"{gfm}\n\n"
        f"{html}\n\n"
        "| Nom | A\\|B |\n| --- | --- |\n| Alice | 42 |\n"
    )


def test_formulas_emit_display_latex_from_canonical_latex():
    doc = document(
        [
            block("f0", "formula", 0, "E = mc^2", latex="E = mc^2", markdown="$E=mc^2$"),
            block("f1", "formula", 1, "\\frac{a}{b}"),
        ]
    )

    markdown = canonical_to_markdown(doc).markdown

    assert markdown == (
        "<!-- page 1 -->\n\n"
        "$$\nE = mc^2\n$$\n\n"
        "$$\n\\frac{a}{b}\n$$\n"
    )


def test_message_headers_signatures_and_page_numbers_keep_their_lines():
    doc = document(
        [
            block("h", "header", 0, "FM: ÉTAT-MAJOR\nTO: DIRECTION RÉGIONALE\nOBJ: Transmission\nREF: N° 123/2026"),
            block("a", "header", 1, "من: القيادة العامة\nإلى: المديرية الجهوية"),
            block("p", "paragraph", 2, "Corps du message sur\nplusieurs lignes."),
            block("s", "footer", 3, "Le Directeur\nSigné : A. Benali"),
            block("n", "page_number", 4, "1/2"),
        ]
    )

    assert body(canonical_to_markdown(doc).markdown) == (
        "FM: ÉTAT-MAJOR  \nTO: DIRECTION RÉGIONALE  \nOBJ: Transmission  \nREF: N° 123/2026\n\n"
        "من: القيادة العامة  \nإلى: المديرية الجهوية\n\n"
        "Corps du message sur\nplusieurs lignes.\n\n"
        "Le Directeur  \nSigné : A. Benali\n\n"
        "1/2"
    )


def test_multipage_documents_keep_blank_pages_and_emit_page_breaks():
    doc = document(
        [
            block("h", "header", 0, "En-tête répété"),
            block("p", "paragraph", 1, "Page un."),
            block("f", "footer", 2, "Pied de page"),
        ],
        [],
        [block("p", "paragraph", 0, "Page trois.")],
    )

    markdown = canonical_to_markdown(doc).markdown

    assert markdown == (
        "<!-- page 1 -->\n\n"
        "En-tête répété\n\n"
        "Page un.\n\n"
        "Pied de page\n\n"
        '<div class="page-break"></div>\n\n'
        "<!-- page 2 -->\n\n"
        '<div class="page-break"></div>\n\n'
        "<!-- page 3 -->\n\n"
        "Page trois.\n"
    )


def test_engine_and_ocr_html_is_sanitized_to_an_inert_allowlist():
    doc = document(
        [
            block(
                "p0",
                "paragraph",
                0,
                "ignored",
                markdown=(
                    "Voir <script>alert(1)</script> <!-- x --> et [lien](javascript:alert(1)) "
                    "ou [masqué](&#106;avascript:alert(2)) ou [ok](https://example.org) <b>gras</b>."
                ),
            ),
            block("p1", "paragraph", 1, "<img src=x onerror=alert(1)> a < b"),
            block(
                "t",
                "table",
                2,
                "ignored",
                html=(
                    '<TABLE onclick="steal()"><tr><td colspan="2" style="color:red">A &amp; B</td>'
                    '<td rowspan=abc>C<br/></td></tr></table >'
                ),
            ),
            block("r", "paragraph", 3, "ignored", markdown="[ref]: javascript:alert(3)"),
            block("f", "formula", 4, "ignored", latex="a<b>c"),
        ]
    )

    markdown = canonical_to_markdown(doc).markdown

    assert markdown == (
        "<!-- page 1 -->\n\n"
        "Voir &lt;script>alert(1)&lt;/script> &lt;!-- x --> et [lien](#) "
        "ou [masqué](#) ou [ok](https://example.org) <b>gras</b>.\n\n"
        "&lt;img src=x onerror=alert(1)> a &lt; b\n\n"
        '<table><tr><td colspan="2">A &amp; B</td><td>C<br></td></tr></table>\n\n'
        "[ref]: #\n\n"
        "$$\na\\lt b\\gt c\n$$\n"
    )


def paragraphs(*markdowns: str) -> dict:
    return document(
        [block(f"p{i}", "paragraph", i, "ignored", markdown=md) for i, md in enumerate(markdowns)]
    )


def body(markdown: str) -> str:
    return markdown.removeprefix("<!-- page 1 -->\n\n").removesuffix("\n")


def test_link_sanitizer_blocks_escaped_schemes_and_reference_definitions_anywhere():
    doc = paragraphs(
        "[a](javascript\\:alert(1)) ![i](javascript\\:alert(1))",
        "[r]: javascript\\:alert(1)",
        "[a\\]b]: javascript:alert(1)",
        "> [q]: javascript:alert(1)",
        "- [l]: javascript:alert(1)",
        "[n]:\n  javascript:alert(1)",
        "<https://example.org/a?b=1> et <javascript:alert(1)>",
    )

    assert body(canonical_to_markdown(doc).markdown) == (
        "[a](#) ![i](#)\n\n"
        "[r]: #\n\n"
        "[a\\]b]: #\n\n"
        "> [q]: #\n\n"
        "- [l]: #\n\n"
        "[n]:\n  #\n\n"
        "<https://example.org/a?b=1> et &lt;javascript:alert(1)>"
    )


def test_formula_latex_cannot_break_out_of_display_math():
    payload = "x $$\n\n[x](javascript:alert(1))\n\n$$ y"
    doc = document(
        [
            block("f0", "formula", 0, "ignored", latex=payload),
            block("f1", "formula", 1, payload),
        ]
    )

    expected_math = "$$\nx \\$\\$\n[x](#)\n\\$\\$ y\n$$"
    assert body(canonical_to_markdown(doc).markdown) == f"{expected_math}\n\n{expected_math}"


def test_code_and_math_in_engine_markdown_keep_angle_brackets_readable():
    doc = paragraphs(
        "Utiliser `a < b` et $x<y$ ou ``c`d<e`` mais `sans chevron`.",
        "```python\nif a < b:\n    pass\n```",
        "~~~\nplain",
    )
    doc["pages"][0]["blocks"].append(block("f", "formula", 3, "ignored", markdown="$$a<b$$"))

    assert body(canonical_to_markdown(doc).markdown) == (
        "Utiliser <code>a &lt; b</code> et $x\\lt y$ ou <code>c&#96;d&lt;e</code> "
        "mais `sans chevron`.\n\n"
        "<pre><code>if a &lt; b:\n    pass</code></pre>\n\n"
        "~~~\nplain\n~~~\n\n"
        "$$a\\lt b$$"
    )


def test_plain_text_is_escaped_so_ocr_text_cannot_become_markup():
    doc = document(
        [
            block("h", "heading", 0, "# Titre <x>"),
            block("p", "paragraph", 1, "1. Introduction *important*\n# Pas un titre\n    indenté_x & [y]"),
        ]
    )

    assert body(canonical_to_markdown(doc).markdown) == (
        "## \\# Titre &lt;x>\n\n"
        "1\\. Introduction \\*important\\*\n\\# Pas un titre\nindenté\\_x &amp; \\[y\\]"
    )


def test_text_lists_and_tables_handle_wrapping_arabic_numbering_and_single_column():
    doc = document(
        [
            block("l0", "list", 0, "- premier élément qui\ncontinue ici\n- second"),
            block("l1", "list", 1, "١. أول\n٢. ثاني"),
            block("t", "table", 2, "Seule\nColonne"),
        ]
    )

    assert body(canonical_to_markdown(doc).markdown) == (
        "- premier élément qui continue ici\n- second\n\n"
        "- ١. أول\n- ٢. ثاني\n\n"
        "| Seule |\n| --- |\n| Colonne |"
    )


def test_unbalanced_engine_html_is_closed_within_its_block():
    doc = document(
        [
            block("t", "table", 0, "ignored", html="</td><table><tr><td>x"),
            block("p", "paragraph", 1, "après"),
        ]
    )

    assert body(canonical_to_markdown(doc).markdown) == (
        "<table><tr><td>x</td></tr></table>\n\naprès"
    )


def test_sanitizing_exported_markdown_again_is_a_no_op():
    doc = document(
        [
            block("p", "paragraph", 0, "ignored", markdown="<script>x</script> `a<b` [l](javascript:x)"),
            block("t", "table", 1, "ignored", html='<table><tr><td colspan="2">a</td></tr></table>'),
            block("f", "formula", 2, "a<b", latex="a<b $"),
            block("q", "paragraph", 3, "R&D <i> *x*"),
        ],
        [],
    )

    markdown = canonical_to_markdown(doc).markdown

    assert '<div class="page-break"></div>' in markdown
    assert sanitize_markdown(markdown) == markdown


def page_image(index: int, size: tuple[int, int], red_box: tuple[int, int, int, int]) -> NormalizedPage:
    image = Image.new("RGB", size, (255, 255, 255))
    image.paste((255, 0, 0), red_box)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return NormalizedPage(index=index, width=size[0], height=size[1], image_bytes=buffer.getvalue())


def test_figures_are_cropped_from_page_images_and_referenced_as_assets():
    doc = document(
        [
            block("fig-a", "figure", 0, "Schéma [réseau]", bbox=[200.0, 400.0, 600.0, 800.0]),
            block("cap", "caption", 1, "Figure 1 : réseau"),
        ],
        [block("fig-b", "figure", 0, "", markdown="![](imgs/engine.jpg)", bbox=[0.0, 0.0, 500.0, 700.0])],
    )
    # Page images at half the canonical resolution: canonical bboxes must be scaled.
    images = [
        page_image(0, (500, 700), (100, 200, 300, 400)),
        page_image(1, (500, 700), (0, 0, 250, 350)),
    ]

    result = canonical_to_markdown(doc, page_images=images, asset_dir="scan_figures")

    assert result.markdown == (
        "<!-- page 1 -->\n\n"
        "![Schéma \\[réseau\\]](scan_figures/page-001-figure-01.png)\n\n"
        "Figure 1 : réseau\n\n"
        '<div class="page-break"></div>\n\n'
        "<!-- page 2 -->\n\n"
        "![Figure](scan_figures/page-002-figure-01.png)\n"
    )
    assert [(a.path, a.page_index, a.block_id, a.mime_type) for a in result.assets] == [
        ("scan_figures/page-001-figure-01.png", 0, "fig-a", "image/png"),
        ("scan_figures/page-002-figure-01.png", 1, "fig-b", "image/png"),
    ]
    for asset in result.assets:
        with Image.open(io.BytesIO(asset.content)) as crop:
            assert crop.format == "PNG"
            assert crop.size == ((200, 200) if asset.block_id == "fig-a" else (250, 350))
            assert crop.convert("RGB").getcolors() == [(crop.width * crop.height, (255, 0, 0))]


def test_output_is_deterministic_for_the_same_canonical_document():
    doc = document(
        [
            block("h", "heading", 0, "تقرير", language="ara"),
            block("t", "table", 1, "a\tb\n1\t2"),
            block("fig", "figure", 2, "Plan", bbox=[0.0, 0.0, 400.0, 400.0]),
            block("f", "formula", 3, "x^2", latex="x^2"),
        ],
        [],
    )
    images = [page_image(0, (1000, 1400), (0, 0, 200, 200))]
    round_tripped = json.loads(canonical_to_json(doc))

    first = canonical_to_markdown(doc, page_images=images)
    second = canonical_to_markdown(round_tripped, page_images=images)

    assert first == second
    assert "## تقرير" in first.markdown


def test_figures_without_usable_page_images_render_a_text_placeholder():
    doc = document(
        [
            block("fig", "figure", 0, "Carte <du> site"),
            block("flat", "figure", 1, "", bbox=[50.0, 50.0, 50.0, 300.0]),
        ]
    )

    without_images = canonical_to_markdown(doc)
    degenerate = canonical_to_markdown(doc, page_images=[page_image(0, (1000, 1400), (0, 0, 1, 1))])

    assert without_images.markdown == "<!-- page 1 -->\n\n_[Figure: Carte &lt;du> site]_\n\n_[Figure]_\n"
    assert without_images.assets == ()
    assert [asset.block_id for asset in degenerate.assets] == ["fig"]
    assert degenerate.markdown.endswith("_[Figure]_\n")
