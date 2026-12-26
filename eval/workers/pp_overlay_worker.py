#!/usr/bin/env python3
"""PP-OCRv6 (+ PP-OCRv5 Arabic fallback) line-box worker for overlay evaluation.

Run inside the pinned PaddleOCR environment (paddleocr==3.8.0, paddlex==3.8.0).
PP-OCRv6 only covers Latin/CJK scripts; Arabic lines are recognised by
arabic_PP-OCRv5_mobile_rec using the shared PP-OCRv6_medium_det detector
(PP-OCRv5_server_det exceeds the 7.3 GiB WSL host RAM).  The output is
line-level text and boxes.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
from pathlib import Path
from typing import Any

os.environ.setdefault("PADDLE_PDX_MODEL_SOURCE", "huggingface")

ARABIC_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]")


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if hasattr(obj, "get"):
        try:
            return obj.get(key, default)
        except Exception:
            pass
    return getattr(obj, key, default)


def _poly_to_bbox(poly: Any) -> list[float] | None:
    try:
        points = poly.tolist() if hasattr(poly, "tolist") else poly
        if isinstance(points, dict):
            points = points.get("points") or points.get("coords")
        if not points:
            return None
        xs = [float(p[0]) for p in points]
        ys = [float(p[1]) for p in points]
        return [min(xs), min(ys), max(xs), max(ys)]
    except Exception:
        return None


def _poly_to_list(poly: Any) -> list[list[float]] | None:
    try:
        points = poly.tolist() if hasattr(poly, "tolist") else poly
        if isinstance(points, dict):
            points = points.get("points") or points.get("coords")
        return [[float(p[0]), float(p[1])] for p in points] if points else None
    except Exception:
        return None


def _lines_from_result(result: Any, source: str) -> list[dict[str, Any]]:
    texts = _get(result, "rec_texts") or []
    scores = _get(result, "rec_scores") or []
    polys = _get(result, "rec_polys")
    if polys is None:
        polys = _get(result, "dt_polys")
    lines: list[dict[str, Any]] = []
    if polys is None:
        return lines
    polys_list = polys.tolist() if hasattr(polys, "tolist") else list(polys)
    for index, text in enumerate(texts):
        text = str(text)
        if not text.strip() or index >= len(polys_list):
            continue
        bbox = _poly_to_bbox(polys_list[index])
        if not bbox:
            continue
        score = float(scores[index]) if index < len(scores) else None
        lines.append(
            {
                "text": text,
                "score": score,
                "bbox": bbox,
                "polygon": _poly_to_list(polys_list[index]),
                "source_model": source,
            }
        )
    return lines


def _iou(a: list[float], b: list[float]) -> float:
    x0 = max(a[0], b[0])
    y0 = max(a[1], b[1])
    x1 = min(a[2], b[2])
    y1 = min(a[3], b[3])
    if x1 <= x0 or y1 <= y0:
        return 0.0
    inter = (x1 - x0) * (y1 - y0)
    area_a = max(1.0, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(1.0, (b[2] - b[0]) * (b[3] - b[1]))
    return inter / (area_a + area_b - inter)


def _merge_lines(latin: list[dict[str, Any]], arabic: list[dict[str, Any]]) -> list[dict[str, Any]]:
    arabic_keep = [line for line in arabic if ARABIC_RE.search(line["text"])]
    latin_keep = []
    for line in latin:
        if ARABIC_RE.search(line["text"]):
            continue
        if any(_iou(line["bbox"], ar["bbox"]) > 0.25 for ar in arabic_keep):
            continue
        latin_keep.append(line)
    return latin_keep + arabic_keep


def _order_lines(lines: list[dict[str, Any]], page_width: float) -> list[dict[str, Any]]:
    if not lines:
        return []

    def by_y(line: dict[str, Any]) -> tuple[float, float]:
        bbox = line["bbox"]
        return (round(bbox[1] / 6.0), bbox[0])

    mid = page_width / 2.0
    # Lines that cross the page midline are single-column / spanning lines.
    spanning = [
        line for line in lines if line["bbox"][0] < mid - 10 and line["bbox"][2] > mid + 10
    ]
    others = [line for line in lines if line not in spanning]
    left = [line for line in others if (line["bbox"][0] + line["bbox"][2]) / 2.0 < mid]
    right = [line for line in others if (line["bbox"][0] + line["bbox"][2]) / 2.0 >= mid]
    if not spanning and len(left) >= 2 and len(right) >= 2:
        max_left = max(line["bbox"][2] for line in left)
        min_right = min(line["bbox"][0] for line in right)
        if max_left <= min_right + 24:
            return sorted(left, key=by_y) + sorted(right, key=by_y)
    if spanning and len(left) >= 2 and len(right) >= 2:
        max_left = max(line["bbox"][2] for line in left)
        min_right = min(line["bbox"][0] for line in right)
        if max_left <= min_right + 24:
            columns = sorted(left, key=by_y) + sorted(right, key=by_y)
            min_col_y = min(line["bbox"][1] for line in others)
            before = [line for line in spanning if line["bbox"][3] <= min_col_y + 12]
            after = [line for line in spanning if line not in before]
            return sorted(before, key=by_y) + columns + sorted(after, key=by_y)
    return sorted(lines, key=by_y)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--corpus-dir", required=True)
    parser.add_argument("--out-json", required=True)
    parser.add_argument("--device", default="cpu")
    parser.add_argument("--pages", default="", help="Optional comma-separated page ids for a probe")
    parser.add_argument("--baseline-latin-only", action="store_true")
    args = parser.parse_args()

    import paddle
    import paddleocr
    import paddlex
    from paddleocr import PaddleOCR

    corpus_dir = Path(args.corpus_dir)
    ground_truth = json.loads((corpus_dir / "ground_truth.json").read_text(encoding="utf-8"))

    common = dict(
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_textline_orientation=False,
        device=args.device,
        enable_mkldnn=False,
    )
    t0 = time.perf_counter()
    latin_ocr = PaddleOCR(
        text_detection_model_name="PP-OCRv6_medium_det",
        text_recognition_model_name="PP-OCRv6_medium_rec",
        return_word_box=False,
        **common,
    )
    init_latin_s = time.perf_counter() - t0
    arabic_ocr = None
    init_arabic_s = None
    if not args.baseline_latin_only:
        t0 = time.perf_counter()
        arabic_ocr = PaddleOCR(
            text_detection_model_name="PP-OCRv6_medium_det",
            text_recognition_model_name="arabic_PP-OCRv5_mobile_rec",
            return_word_box=False,
            **common,
        )
        init_arabic_s = time.perf_counter() - t0

    wanted = {p.strip() for p in args.pages.split(",") if p.strip()}
    pages_out: list[dict[str, Any]] = []
    for gt_page in ground_truth["pages"]:
        page_id = gt_page["page_id"]
        if wanted and page_id not in wanted:
            continue
        image_path = str(corpus_dir / gt_page["file"])
        t0 = time.perf_counter()
        latin_results = list(latin_ocr.predict(image_path))
        latin_s = time.perf_counter() - t0
        latin_lines: list[dict[str, Any]] = []
        for result in latin_results:
            latin_lines.extend(
                _lines_from_result(result, "PP-OCRv6_medium_det+PP-OCRv6_medium_rec")
            )
        arabic_lines: list[dict[str, Any]] = []
        arabic_s = 0.0
        if arabic_ocr is not None:
            t0 = time.perf_counter()
            arabic_results = list(arabic_ocr.predict(image_path))
            arabic_s = time.perf_counter() - t0
            for result in arabic_results:
                arabic_lines.extend(
                    _lines_from_result(
                        result, "PP-OCRv6_medium_det+arabic_PP-OCRv5_mobile_rec"
                    )
                )
        merged = _merge_lines(latin_lines, arabic_lines)
        ordered = _order_lines(merged, float(gt_page.get("width", 1240)))
        segments: list[dict[str, Any]] = [
            {
                "text": line["text"],
                "bbox": line["bbox"],
                "granularity": "line",
                "source_model": line["source_model"],
            }
            for line in ordered
        ]
        page_granularity = "line" if segments else "none"
        pages_out.append(
            {
                "page_id": page_id,
                "lines": ordered,
                "segments": segments,
                "bbox_granularity": page_granularity,
                "bbox_count": len(segments),
                "line_count": len(ordered),
                "latin_latency_s": latin_s,
                "arabic_latency_s": arabic_s,
                "latency_s": latin_s + arabic_s,
                "latin_line_count": len(latin_lines),
                "arabic_line_count": len(arabic_lines),
            }
        )

    payload = {
        "engine_versions": {
            "paddleocr": getattr(paddleocr, "__version__", None),
            "paddlex": getattr(paddlex, "__version__", None),
            "paddlepaddle": getattr(paddle, "__version__", None),
        },
        "models": {
            "latin_det": "PP-OCRv6_medium_det",
            "latin_rec": "PP-OCRv6_medium_rec",
            "arabic_det": None if args.baseline_latin_only else "PP-OCRv6_medium_det",
            "arabic_rec": None if args.baseline_latin_only else "arabic_PP-OCRv5_mobile_rec",
        },
        "device": args.device,
        "init_latin_s": init_latin_s,
        "init_arabic_s": init_arabic_s,
        "pages": pages_out,
    }
    out_path = Path(args.out_json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
