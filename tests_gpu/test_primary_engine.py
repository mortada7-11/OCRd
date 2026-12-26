"""Production engine contract; run explicitly with the pinned vLLM server."""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from ocrd_v2 import (
    PaddleOCREngine,
    canonical_to_json,
    canonical_to_txt,
    parse_image,
    validate_canonical_document,
)

EVAL = Path(__file__).resolve().parents[1] / "eval"
CORPUS = EVAL / "corpus" / "pages"
ARTICLES = [
    ("01-french-article.png", "fra", "La transition énergétique en France"),
    ("02-english-article.png", "eng", "Urban Water Systems"),
    ("03-arabic-article.png", "ara", "اللغة العربية في العصر الرقمي"),
]


@pytest.fixture(scope="module")
def engine():
    return PaddleOCREngine.from_env()


@pytest.mark.parametrize(("filename", "language", "title"), ARTICLES)
def test_printed_scan_returns_canonical_json_and_logical_txt(engine, filename, language, title):
    document = parse_image(CORPUS / filename, engine=engine)
    document = validate_canonical_document(json.loads(canonical_to_json(document)))
    (page,) = document.pages
    assert language in document.languages
    if language in {"fra", "eng"}:
        assert page.blocks[0].type == "heading"
    assert title.casefold() in canonical_to_txt(document).casefold()
    assert [block.reading_order for block in page.blocks] == list(range(len(page.blocks)))
    assert document.engine.model == "PaddlePaddle/PaddleOCR-VL-1.8"
    assert document.engine.pipeline_version == "v1.8"
    assert document.engine.config["vllm"] == "0.19.0"
    assert document.engine.config["use_layout_deform"] is True
    pins = json.loads((EVAL / "pins.json").read_text(encoding="utf-8"))["engines"]["paddleocr_vl"]
    assert document.engine.config["model_revision"] == pins["model_revision"]
    assert document.engine.config["layout_weights_sha256"] == pins["layout_weights_sha256"]
    budget = document.engine.config["vllm_config"]
    assert 0 < budget["gpu_memory_utilization"] <= 1
    assert budget["max_model_len"] > 0
    assert budget["max_num_seqs"] > 0
    assert budget["max_num_batched_tokens"] > 0


def test_mixed_scan_has_logical_overlay_lines_with_page_boxes_and_block_links(engine):
    document = parse_image(CORPUS / "04-mixed-languages.png", engine=engine)
    (page,) = document.pages
    assert set(page.languages) == {"ara", "eng", "fra"}
    assert document.overlay_engine is not None
    assert document.overlay_engine.model == (
        "PP-OCRv6_medium_det + PP-OCRv6_medium_rec + arabic_PP-OCRv5_mobile_rec"
    )
    assert document.overlay_engine.config["paddleocr"] == "3.8.0"
    lines = page.text_lines_in_reading_order()
    assert {line.language for line in lines} >= {"ara", "eng", "fra"}
    expected_order = [
        "Dossier multilingue",
        "Le présent document",
        "الحفاظ",
        "العربي",
        "Accurate language identification",
        "Une dernière phrase",
    ]
    # Assert anchor coverage and relative order in both layers. Only the
    # anchors need to be exact; the line recognizers can introduce other typos.
    for text in (
        canonical_to_txt(document),
        "\n".join(line.text for line in lines),
    ):
        positions = [text.index(anchor) for anchor in expected_order]
        assert positions == sorted(positions)
    assert any("العربي" in line.text for line in lines if line.language == "ara")
    blocks = {block.id: block for block in page.blocks}
    assert any(line.block_id for line in lines)
    for line in lines:
        x0, y0, x1, y1 = line.bbox
        assert 0 <= x0 < x1 <= page.width and 0 <= y0 < y1 <= page.height
        assert line.text.splitlines() == [line.text]
        if line.block_id:
            bx0, by0, bx1, by1 = blocks[line.block_id].bbox
            assert bx0 <= x0 < x1 <= bx1 and by0 <= y0 < y1 <= by1


def test_overlay_finishes_left_column_before_starting_right_column(engine):
    document = parse_image(CORPUS / "05-two-column.png", engine=engine)
    overlay = "\n".join(line.text for line in document.pages[0].text_lines_in_reading_order())
    anchors = [
        "Rapport de synthèse",
        "Left Column: Background",
        "Adaptive reading order must",
        "Colonne de droite",
        "Une lecture correcte respecte",
    ]
    positions = [overlay.index(anchor) for anchor in anchors]
    assert positions == sorted(positions)


def test_overlay_finds_arabic_even_when_primary_misses_it(monkeypatch):
    import paddleocr

    # Simulate a primary response that merges the page into one French block
    # and misses Arabic. The overlay still detects and recognizes the real scan.
    class FrenchOnlyPipeline:
        def __init__(self, **_kwargs):
            pass

        def predict(self, image):
            height, width = image.shape[:2]
            block = {
                "block_label": "text",
                "block_bbox": [0, 0, width, height],
                "block_content": "Le présent document rassemble trois langues sur une même page.",
            }
            return [SimpleNamespace(json={"res": {"parsing_res_list": [block]}})]

    monkeypatch.setattr(paddleocr, "PaddleOCRVL", FrenchOnlyPipeline)
    document = parse_image(
        CORPUS / "04-mixed-languages.png", engine=PaddleOCREngine.from_env(), language_hints="ara"
    )
    (page,) = document.pages
    (block,) = page.blocks
    assert block.language == "fra"
    assert any(
        line.block_id == block.id and line.language == "ara"
        and "الحفاظ" in line.text and "العربي" in line.text
        for line in page.text_lines
    )


def test_tables_and_formulas_reach_canonical_json_and_txt(engine):
    table_doc = parse_image(CORPUS / "06-table.png", engine=engine)
    (table,) = [block for block in table_doc.pages[0].blocks if block.type == "table"]
    assert table.html and "<tr>" in table.html
    assert "Nord\t1250\t98,4 %" in canonical_to_txt(table_doc)

    formula_doc = parse_image(CORPUS / "07-formulas.png", engine=engine)
    formulas = [block.latex for block in formula_doc.pages[0].blocks if block.type == "formula"]
    assert len(formulas) == 4
    assert formulas[0] == "E=mc^{2}"
    assert r"x=\frac{-b\pm\sqrt{b^{2}-4ac}}{2a}" in canonical_to_txt(formula_doc)


def test_blank_scan_does_not_emit_text_or_overlay_provenance(engine):
    document = parse_image(CORPUS / "10-blank.png", engine=engine)
    (page,) = document.pages
    assert not any(block.text.strip() for block in page.blocks)
    assert not page.text_lines
    assert document.overlay_engine is None
    assert canonical_to_txt(document) == "===== Page 1 =====\n"


@pytest.mark.parametrize(("filename", "language", "title"), ARTICLES)
def test_cli_selects_the_real_engine_for_utf8_json_and_txt(tmp_path, filename, language, title):
    image = CORPUS / filename
    run = subprocess.run(
        [sys.executable, "-m", "ocrd_v2", "parse", str(image),
         "--engine", "paddleocr-vl", "--out-dir", str(tmp_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
    )
    assert run.returncode == 0, run.stderr
    json_path = tmp_path / image.with_suffix(".json").name
    txt_path = tmp_path / image.with_suffix(".txt").name
    document = validate_canonical_document(json.loads(json_path.read_text(encoding="utf-8")))
    assert document.engine.name == "paddleocr-vl"
    assert language in document.languages
    assert title in txt_path.read_text(encoding="utf-8")
