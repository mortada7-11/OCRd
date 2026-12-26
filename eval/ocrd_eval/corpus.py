"""Golden corpus loading and integrity verification."""

from __future__ import annotations

import hashlib
import json
import os
import unicodedata
from pathlib import Path
from typing import Any

DEFAULT_CORPUS_DIR = Path(__file__).resolve().parent.parent / "corpus"
DEFAULT_PINS_PATH = Path(__file__).resolve().parent.parent / "pins.json"


def load_ground_truth(corpus_dir: Path | str = DEFAULT_CORPUS_DIR) -> dict[str, Any]:
    path = Path(corpus_dir) / "ground_truth.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _match_text(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", unicodedata.normalize("NFC", text or ""))
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(stripped.replace("\u00a0", " ").split()).casefold()


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_corpus(corpus_dir: Path | str = DEFAULT_CORPUS_DIR) -> dict[str, Any]:
    """Verify corpus manifest hashes, files, and ground-truth coverage."""
    root = Path(corpus_dir)
    errors: list[str] = []
    manifest_path = root / "manifest.json"
    gt_path = root / "ground_truth.json"
    if not manifest_path.exists():
        return {"ok": False, "errors": [f"missing {manifest_path}"]}
    if not gt_path.exists():
        return {"ok": False, "errors": [f"missing {gt_path}"]}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    gt = json.loads(gt_path.read_text(encoding="utf-8"))
    gt_manifest = manifest.get("ground_truth") or {}
    if gt_manifest.get("sha256") and file_sha256(gt_path) != gt_manifest["sha256"]:
        errors.append("sha256 mismatch for ground truth: ground_truth.json")

    def check_file(rel: str, expected_sha: str, label: str) -> None:
        path = root / rel
        if not path.exists():
            errors.append(f"missing {label}: {rel}")
            return
        actual = file_sha256(path)
        if expected_sha and actual != expected_sha:
            errors.append(f"sha256 mismatch for {label}: {rel}")

    pdf = manifest.get("pdf") or {}
    if pdf.get("file"):
        check_file(pdf["file"], pdf.get("sha256", ""), "pdf")
    for entry in manifest.get("pages", []):
        check_file(entry["file"], entry.get("sha256", ""), "page")
    gt_manifest = manifest.get("ground_truth") or {}
    if not gt_manifest:
        errors.append("manifest missing ground_truth entry")
    else:
        if gt_manifest.get("file"):
            check_file(gt_manifest["file"], gt_manifest.get("sha256", ""), "ground_truth")
        if gt_manifest.get("pages") is not None:
            try:
                expected_pages = int(gt_manifest["pages"])
            except (TypeError, ValueError):
                expected_pages = -1
            if expected_pages != len(gt.get("pages", [])):
                errors.append(
                    f"ground truth page count mismatch: manifest has {gt_manifest['pages']}, "
                    f"ground_truth.json has {len(gt.get('pages', []))}"
                )

    gt_files = {p.get("page_id"): p.get("file") for p in gt.get("pages", [])}
    manifest_ids = {p.get("page_id") for p in manifest.get("pages", [])}
    if set(gt_files) != manifest_ids:
        errors.append(
            f"page id mismatch between manifest and ground truth: "
            f"{sorted(manifest_ids ^ set(gt_files))}"
        )
    for page in gt.get("pages", []):
        rel = page.get("file")
        if rel and not (root / rel).exists():
            errors.append(f"ground truth references missing page: {rel}")
        haystack = _match_text(page.get("overlay_text") or page.get("text", ""))
        for block in page.get("blocks", []):
            anchor = str(block.get("anchor") or "").strip()
            if not anchor:
                continue
            needle = _match_text(anchor)
            if needle not in haystack:
                errors.append(
                    f"anchor not found in ground-truth text: {page.get('page_id')} "
                    f"{block.get('id')} {anchor!r}"
                )
    if (gt.get("pdf") or {}).get("sha256") != pdf.get("sha256"):
        errors.append("pdf sha256 differs between ground truth and manifest")
    # Category coverage required by the Phase 0 ticket.
    tags = {tag for page in gt.get("pages", []) for tag in page.get("tags", [])}
    required_tags = {
        "french",
        "arabic",
        "english",
        "mixed_language",
        "multi_column",
        "table",
        "formula",
        "skewed",
        "blank",
    }
    missing_tags = sorted(required_tags - tags)
    if missing_tags:
        errors.append(f"corpus missing required categories: {missing_tags}")
    return {
        "ok": not errors,
        "errors": errors,
        "pages": len(gt.get("pages", [])),
        "tags": sorted(tags),
        "corpus_version": gt.get("corpus_version"),
    }


def verify_pins(
    pins_path: Path | str = DEFAULT_PINS_PATH,
    *,
    models_dir: Path | str | None = None,
    paddlex_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Verify downloaded model weights against the SHA-256 values in pins.json."""
    pins_file = Path(pins_path)
    if not pins_file.exists():
        return {"ok": False, "errors": [f"missing {pins_file}"], "checks": []}
    pins = json.loads(pins_file.read_text(encoding="utf-8"))
    engines = pins.get("engines", {})
    models_root = Path(
        models_dir or os.environ.get("OCRD_MODELS_DIR") or Path.home() / "models"
    )
    paddlex_root = Path(
        paddlex_dir
        or os.environ.get("PADDLEX_MODELS_DIR")
        or Path.home() / ".paddlex" / "official_models"
    )
    checks_spec: list[tuple[str, Path, str | None]] = [
        (
            "paddleocr_vl.model_weights_sha256",
            models_root / "PaddleOCR-VL-1.8" / "model.safetensors",
            engines.get("paddleocr_vl", {}).get("model_weights_sha256"),
        ),
        (
            "ovisocr2.model_weights_sha256",
            models_root / "OvisOCR2" / "model.safetensors",
            engines.get("ovisocr2", {}).get("model_weights_sha256"),
        ),
        (
            "paddleocr_vl.layout_weights_sha256",
            paddlex_root / "PP-DocLayoutV4" / "inference.pdiparams",
            engines.get("paddleocr_vl", {}).get("layout_weights_sha256"),
        ),
        (
            "ppocrv6_overlay.latin_det_weights_sha256",
            paddlex_root / "PP-OCRv6_medium_det" / "inference.pdiparams",
            engines.get("ppocrv6_overlay", {}).get("latin_det_weights_sha256"),
        ),
        (
            "ppocrv6_overlay.latin_rec_weights_sha256",
            paddlex_root / "PP-OCRv6_medium_rec" / "inference.pdiparams",
            engines.get("ppocrv6_overlay", {}).get("latin_rec_weights_sha256"),
        ),
        (
            "ppocrv6_overlay.arabic_rec_weights_sha256",
            paddlex_root / "arabic_PP-OCRv5_mobile_rec" / "inference.pdiparams",
            engines.get("ppocrv6_overlay", {}).get("arabic_rec_weights_sha256"),
        ),
    ]
    checks: list[dict[str, Any]] = []
    errors: list[str] = []
    for label, path, expected in checks_spec:
        if not expected:
            continue
        check: dict[str, Any] = {"label": label, "path": str(path), "expected": expected, "ok": False}
        if not path.exists():
            check["error"] = "missing model file"
            errors.append(f"missing {label}: {path}")
        else:
            actual = file_sha256(path)
            check["actual"] = actual
            check["ok"] = actual == expected
            if not check["ok"]:
                errors.append(f"sha256 mismatch for {label}: {path}")
        checks.append(check)
    return {"ok": not errors, "errors": errors, "checks": checks}
