from ocrd_eval.metrics import (
    arabic_fidelity,
    evaluate_page,
    formula_metrics,
    levenshtein,
    normalize_text,
    reading_order_metrics,
    table_metrics,
    text_accuracy,
)


def test_levenshtein_basic():
    assert levenshtein("chat", "chat") == 0
    assert levenshtein("chat", "chats") == 1
    assert levenshtein("", "abc") == 3
    assert levenshtein("kitten", "sitting") == 3


def test_text_accuracy_preserves_french_diacritics_and_arabic_logical_order():
    ref = "L'été à Paris. اللغة العربية جميلة."
    hyp = "L'ete a Paris. اللغة العربية جميلة."
    acc = text_accuracy(ref, hyp)
    assert 0.0 < acc["wer"] < 0.5
    assert 0.0 < acc["cer"] < 0.2
    # Presentation-form Arabic is not equivalent to logical Unicode.
    shaped = "ﺔﻴﺒﺮﻌﻟﺍ ﺔﻐﻠﻟﺍ"
    acc2 = text_accuracy("اللغة العربية", shaped)
    assert acc2["cer"] == 1.0


def test_text_accuracy_blank_reference():
    assert text_accuracy("", "")["cer"] == 0.0
    assert text_accuracy("", "")["wer"] == 0.0
    assert text_accuracy("", "bruit")["cer"] == 1.0


def test_normalize_text_collapses_whitespace_and_nfc():
    assert normalize_text("  Cafe\u0301 \n\t test ") == "Café test"


def test_reading_order_metrics_detects_interleaved_columns():
    blocks = [
        {"id": "title", "anchor": "Summary Report"},
        {"id": "l1", "anchor": "Left Column Background"},
        {"id": "l2", "anchor": "first column introduces"},
        {"id": "r1", "anchor": "Colonne de droite Resultats"},
        {"id": "r2", "anchor": "deuxieme colonne presente"},
    ]
    good = (
        "Summary Report\nLeft Column Background\nfirst column introduces\n"
        "Colonne de droite Resultats\ndeuxieme colonne presente"
    )
    interleaved = (
        "Summary Report\nLeft Column Background\nColonne de droite Resultats\n"
        "first column introduces\ndeuxieme colonne presente"
    )
    g = reading_order_metrics(blocks, good)
    bad = reading_order_metrics(blocks, interleaved)
    assert g["score"] == 1.0
    assert g["coverage"] == 1.0
    assert bad["score"] < 1.0


def test_formula_metrics_matches_latex_variants():
    gt = {"formulas": [{"latex": r"E = mc^2"}, {"latex": r"x = \frac{-b \pm \sqrt{b^2 - 4ac}}{2a}"}]}
    markdown = r"""Energy:
$$E = mc^{2}$$

Quadratic:
\[
x = \dfrac{-b \pm \sqrt{b^2 - 4ac}}{2a}
\]
"""
    m = formula_metrics(gt, markdown)
    assert m["gt_count"] == 2
    assert m["predicted_count"] == 2
    assert m["exact_match_rate"] == 1.0
    assert m["mean_similarity"] == 1.0


def test_formula_metrics_unwraps_single_command_exponents():
    gt = {"formulas": [{"latex": r"f(x) = \int_0^\infty e^{-t^2} dt = \frac{\sqrt{\pi}}{2}"}]}
    markdown = r"$$ f(x)=\int_{0}^{\infty}e^{-t^{2}}dt=\frac{\sqrt{\pi}}{2} $$"
    m = formula_metrics(gt, markdown)
    assert m["exact_match_rate"] == 1.0
    assert m["mean_similarity"] == 1.0


def test_formula_metrics_missing_formulas_scores_zero():
    gt = {"formulas": [{"latex": "E = mc^2"}]}
    m = formula_metrics(gt, "No math here")
    assert m["predicted_count"] == 0
    assert m["exact_match_rate"] == 0.0
    assert m["mean_similarity"] == 0.0


def test_table_metrics_parses_html_and_pipe_tables():
    gt = {
        "tables": [
            {
                "rows": [
                    ["Région", "Pages", "Taux"],
                    ["Nord", "1250", "98,4 %"],
                    ["Sud", "1420", "96,8 %"],
                ]
            }
        ]
    }
    html = """<table><tr><th>Région</th><th>Pages</th><th>Taux</th></tr>
<tr><td>Nord</td><td>1250</td><td>98,4 %</td></tr>
<tr><td>Sud</td><td>1420</td><td>96,8 %</td></tr></table>"""
    pipe = """| Région | Pages | Taux |
| --- | --- | --- |
| Nord | 1250 | 98,4 % |
| Sud | 1420 | 96,8 % |"""
    for md in (html, pipe):
        m = table_metrics(gt, md)
        assert m["tables_found"] == 1
        assert m["cell_accuracy"] == 1.0
        assert m["exact_match_rate"] == 1.0


def test_table_metrics_reports_partial_accuracy():
    gt = {"tables": [{"rows": [["A", "B"], ["1", "2"]]}]}
    m = table_metrics(gt, "<table><tr><td>A</td><td>X</td></tr><tr><td>1</td><td>2</td></tr></table>")
    assert m["cell_accuracy"] == 0.75
    assert m["exact_match_rate"] == 0.0


def test_arabic_fidelity_detects_presentation_forms_and_reversal():
    gt = "اللغة العربية في العصر الرقمي"
    ok = arabic_fidelity(gt, gt)
    assert ok["presentation_form_chars"] == 0
    assert ok["logical_cer"] == 0.0
    assert ok["reversed_word_fraction"] == 0.0
    assert ok["token_order_accuracy"] == 1.0

    # Word-order reversal is captured by token order, not glyph reversal.
    reversed_order = " ".join(reversed(gt.split()))
    rev = arabic_fidelity(gt, reversed_order)
    assert rev["reversed_word_fraction"] == 0.0
    assert rev["token_order_accuracy"] < 0.5

    # Missing tokens do not masquerade as order inversions.
    missing = " ".join(gt.split()[:2])
    partial = arabic_fidelity(gt, missing)
    assert partial["token_order_accuracy"] == 1.0

    # Character-level (visual-order) reversal is captured separately.
    glyph_reversed = " ".join(word[::-1] for word in gt.split())
    glyph = arabic_fidelity(gt, glyph_reversed)
    assert glyph["reversed_word_fraction"] > 0.5

    shaped = "اﻟﻠﻐﺔ اﻟﻌﺮﺑﻴﺔ ﻓﻲ اﻟﻌﺼﺮ اﻟﺮﻗﻤﻲ"
    sh = arabic_fidelity(gt, shaped)
    assert sh["presentation_form_chars"] > 0


def test_arabic_fidelity_handles_repeated_tokens_without_false_inversions():
    gt = "اللغة العربية في العصر الرقمي اللغة العربية"
    result = arabic_fidelity(gt, gt)
    assert result["logical_cer"] == 0.0
    assert result["token_order_accuracy"] == 1.0
    assert result["reversed_word_fraction"] == 0.0


def test_blank_hallucination_is_reported_separately_from_corpus_cer():
    from ocrd_eval.metrics import aggregate_pages, evaluate_page

    gt_text = {
        "page_id": "p1",
        "languages": ["eng"],
        "tags": ["printed"],
        "text": "Hello world",
        "blocks": [],
        "tables": [],
        "formulas": [],
    }
    gt_blank = {
        "page_id": "p2",
        "languages": ["und"],
        "tags": ["blank"],
        "blank": True,
        "text": "",
        "blocks": [],
        "tables": [],
        "formulas": [],
    }
    results = [
        evaluate_page(gt_text, {"markdown": "Hello world"}),
        evaluate_page(gt_blank, {"markdown": "loop " * 10000}),
    ]
    agg = aggregate_pages(results)
    assert agg["cer"] == 0.0
    assert agg["blank_false_positive_pages"] == 1
    assert agg["blank_output_chars_total"] == 49999


def test_evaluate_page_handles_blank_and_markdown_cleanup():
    gt = {
        "page_id": "10-blank",
        "languages": ["und"],
        "blank": True,
        "text": "",
        "blocks": [],
        "tables": [],
        "formulas": [],
    }
    pred = "# \n\n<script>ignored</script>\n"
    res = evaluate_page(gt, {"markdown": pred})
    assert res["cer"] == 0.0
    assert res["wer"] == 0.0
    assert res["is_blank"] is True
