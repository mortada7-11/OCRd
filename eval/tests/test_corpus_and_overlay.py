import io
import json
from pathlib import Path

from reportlab.pdfgen import canvas

from ocrd_eval.corpus import (
    DEFAULT_CORPUS_DIR,
    file_sha256,
    load_ground_truth,
    verify_corpus,
    verify_pins,
)
from ocrd_eval.pdf_overlay import (
    build_searchable_pdf,
    classify_pdf_granularity,
    count_pdf_text_show_ops,
    extract_overlay_pdf,
)


def test_golden_corpus_verifies_and_covers_all_categories():
    report = verify_corpus(DEFAULT_CORPUS_DIR)
    assert report["ok"], report["errors"]
    assert report["pages"] >= 10
    gt = load_ground_truth(DEFAULT_CORPUS_DIR)
    tags = {tag for page in gt["pages"] for tag in page["tags"]}
    for required in (
        "french",
        "arabic",
        "english",
        "mixed_language",
        "multi_column",
        "table",
        "formula",
        "skewed",
        "blank",
    ):
        assert required in tags


def test_verify_corpus_checks_ground_truth_hash_and_page_count(tmp_path: Path):
    (tmp_path / "corpus.pdf").write_bytes(b"%PDF-1.4\n")
    (tmp_path / "pages").mkdir()
    page = tmp_path / "pages" / "p1.png"
    page.write_bytes(b"fake page")
    tags = [
        "french",
        "arabic",
        "english",
        "mixed_language",
        "multi_column",
        "table",
        "formula",
        "skewed",
        "blank",
    ]
    ground_truth = {
        "corpus_version": "test",
        "pdf": {"sha256": file_sha256(tmp_path / "corpus.pdf")},
        "pages": [
            {
                "page_id": "p1",
                "file": "pages/p1.png",
                "tags": tags,
                "text": "",
                "blocks": [],
                "tables": [],
                "formulas": [],
            }
        ],
    }
    gt_path = tmp_path / "ground_truth.json"
    gt_path.write_text(json.dumps(ground_truth), encoding="utf-8")
    manifest = {
        "pdf": {"file": "corpus.pdf", "sha256": file_sha256(tmp_path / "corpus.pdf")},
        "pages": [{"page_id": "p1", "file": "pages/p1.png", "sha256": file_sha256(page)}],
        "ground_truth": {
            "file": "ground_truth.json",
            "sha256": file_sha256(gt_path),
            "pages": 1,
        },
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    assert verify_corpus(tmp_path)["ok"]

    ground_truth["pages"][0]["text"] = "tampered"
    gt_path.write_text(json.dumps(ground_truth), encoding="utf-8")
    report = verify_corpus(tmp_path)
    assert not report["ok"]
    assert any("ground_truth" in err for err in report["errors"])


def test_corpus_ground_truth_has_logical_arabic_and_overlay_text():
    gt = load_ground_truth(DEFAULT_CORPUS_DIR)
    arabic_page = next(p for p in gt["pages"] if p["page_id"] == "03-arabic-article")
    assert "اللغة العربية" in arabic_page["text"]
    assert not any("\ufb50" <= ch <= "\ufdff" or "\ufe70" <= ch <= "\ufeff" for ch in arabic_page["text"])
    table_page = next(p for p in gt["pages"] if p["page_id"] == "06-table")
    assert "Nord" in table_page["overlay_text"]
    assert "Nord" not in table_page["text"]


def test_verify_pins_checks_model_weight_sha256(tmp_path: Path):
    import hashlib
    import json

    model_file = tmp_path / "models" / "PaddleOCR-VL-1.8" / "model.safetensors"
    model_file.parent.mkdir(parents=True)
    model_file.write_bytes(b"golden model bytes")
    good_sha = hashlib.sha256(model_file.read_bytes()).hexdigest()
    pins = tmp_path / "pins.json"
    pins.write_text(
        json.dumps({"engines": {"paddleocr_vl": {"model_weights_sha256": good_sha}}}),
        encoding="utf-8",
    )
    ok = verify_pins(pins, models_dir=tmp_path / "models", paddlex_dir=tmp_path / "paddlex")
    assert ok["ok"], ok["errors"]
    pins.write_text(
        json.dumps({"engines": {"paddleocr_vl": {"model_weights_sha256": "0" * 64}}}),
        encoding="utf-8",
    )
    bad = verify_pins(pins, models_dir=tmp_path / "models", paddlex_dir=tmp_path / "paddlex")
    assert not bad["ok"]
    assert any("mismatch" in error for error in bad["errors"])


def test_classify_pdf_granularity():
    assert classify_pdf_granularity(0, 10) == "none"
    assert classify_pdf_granularity(10, 10) == "word"
    assert classify_pdf_granularity(3, 10) == "line"
    assert classify_pdf_granularity(25, 10) == "char"


def test_build_searchable_pdf_preserves_logical_arabic(tmp_path: Path):
    source = tmp_path / "source.pdf"
    c = canvas.Canvas(str(source), pagesize=(595.2, 841.92))
    c.setFillGray(0.95)
    c.rect(0, 0, 595.2, 841.92, fill=1, stroke=0)
    c.showPage()
    c.save()

    gt = {
        "pages": [
            {
                "page_id": "p1",
                "overlay_text": "اللغة العربية جميلة",
                "text": "اللغة العربية جميلة",
                "blocks": [],
                "tables": [],
                "formulas": [],
            }
        ]
    }
    lines = [
        {"text": "اللغة العربية جميلة", "bbox": [100, 100, 600, 140]},
        {"text": "Deuxieme ligne", "bbox": [100, 160, 400, 200]},
    ]
    output = tmp_path / "out.pdf"
    build_searchable_pdf(source, output, [lines], dpi=150)

    ops = count_pdf_text_show_ops(output)
    assert ops[0]["show_ops"] >= 2
    extracted = extract_overlay_pdf(output, gt)
    page = extracted["pages"][0]
    assert "اللغة العربية جميلة" in page["markdown"]
    assert not any("\ufb50" <= ch <= "\ufdff" or "\ufe70" <= ch <= "\ufeff" for ch in page["markdown"])
    assert page["overlay"]["char_box_coverage"] > 0.5
    assert page["overlay"]["median_char_height_pt"] > 0
