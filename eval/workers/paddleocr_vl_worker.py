#!/usr/bin/env python3
"""PaddleOCR-VL-1.8 + PP-DocLayoutV4 worker (pipeline client for vLLM server).

Run inside the pinned PaddleOCR environment.  Layout runs with PaddlePaddle
(CPU or GPU, configurable); VLM recognition calls the pinned vLLM 0.19.0
OpenAI-compatible server at --server-url.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from typing import Any
from urllib.request import urlopen

os.environ.setdefault("PADDLE_PDX_MODEL_SOURCE", "huggingface")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--corpus-dir", required=True)
    parser.add_argument("--out-json", required=True)
    parser.add_argument("--artifacts-dir", required=True)
    parser.add_argument("--server-url", required=True)
    parser.add_argument("--device", default="cpu")
    parser.add_argument("--pipeline-version", default="v1.8")
    parser.add_argument("--use-layout-deform", action="store_true")
    parser.add_argument("--vl-rec-max-concurrency", type=int, default=None)
    parser.add_argument("--pages", default="")
    args = parser.parse_args()

    import paddle
    import paddleocr
    import paddlex
    from paddleocr import PaddleOCRVL

    corpus_dir = Path(args.corpus_dir)
    artifacts_dir = Path(args.artifacts_dir)
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    ground_truth = json.loads((corpus_dir / "ground_truth.json").read_text(encoding="utf-8"))

    # The launcher puts the checked revision and the budgets into the name of the model.
    with urlopen(args.server_url.rstrip("/") + "/models", timeout=10) as response:
        (served,) = json.load(response)["data"]

    init_kwargs: dict[str, Any] = {
        "pipeline_version": args.pipeline_version,
        "vl_rec_backend": "vllm-server",
        "vl_rec_server_url": args.server_url,
        "vl_rec_api_model_name": served["id"],
        "use_doc_orientation_classify": False,
        "use_doc_unwarping": False,
        "use_chart_recognition": False,
        "use_seal_recognition": False,
        "use_layout_deform": bool(args.use_layout_deform),
        "device": args.device,
        "enable_mkldnn": False,
    }
    if args.vl_rec_max_concurrency is not None:
        init_kwargs["vl_rec_max_concurrency"] = args.vl_rec_max_concurrency
    t0 = time.perf_counter()
    pipeline = PaddleOCRVL(**init_kwargs)
    init_s = time.perf_counter() - t0

    wanted = {p.strip() for p in args.pages.split(",") if p.strip()}
    pages_out: list[dict[str, Any]] = []
    for gt_page in ground_truth["pages"]:
        page_id = gt_page["page_id"]
        if wanted and page_id not in wanted:
            continue
        image_path = corpus_dir / gt_page["file"]
        t0 = time.perf_counter()
        results = list(pipeline.predict(str(image_path)))
        elapsed = time.perf_counter() - t0
        result = results[0] if results else None
        markdown = ""
        result_json: dict[str, Any] = {}
        if result is not None:
            try:
                markdown = result.markdown.get("markdown_texts", "")
            except Exception:
                try:
                    markdown = result.save_to_markdown
                except Exception:
                    markdown = ""
            try:
                result_json = result.json
            except Exception:
                result_json = {}
            try:
                (artifacts_dir / f"{page_id}.json").write_text(
                    json.dumps(result_json, ensure_ascii=False, indent=2, default=str) + "\n",
                    encoding="utf-8",
                )
            except Exception as exc:
                (artifacts_dir / f"{page_id}.json.error.txt").write_text(str(exc), encoding="utf-8")
        (artifacts_dir / f"{page_id}.md").write_text(markdown, encoding="utf-8")
        res = result_json.get("res", result_json) if isinstance(result_json, dict) else {}
        parsing = res.get("parsing_res_list", []) if isinstance(res, dict) else []
        block_boxes = []
        block_labels = []
        for block in parsing:
            if not isinstance(block, dict):
                continue
            bbox = block.get("block_bbox")
            if bbox:
                block_boxes.append(bbox)
                block_labels.append(block.get("block_label"))
        spotting = res.get("spotting_res") if isinstance(res, dict) else None
        spotting_boxes = 0
        if isinstance(spotting, dict):
            for key in ("rec_polys", "dt_polys", "rec_boxes"):
                value = spotting.get(key)
                if value:
                    spotting_boxes = max(spotting_boxes, len(value))
        granularity = "line" if spotting_boxes else ("block" if block_boxes else "none")
        bbox_count = spotting_boxes if spotting_boxes else len(block_boxes)
        pages_out.append(
            {
                "page_id": page_id,
                "markdown": markdown,
                "latency_s": elapsed,
                "bbox_granularity": granularity,
                "bbox_count": bbox_count,
                "block_boxes": block_boxes,
                "block_labels": block_labels,
                "block_count": len(block_boxes),
                "spotting_box_count": spotting_boxes,
                "artifacts_json": str(artifacts_dir / f"{page_id}.json"),
            }
        )

    payload = {
        "engine_versions": {
            "paddleocr": getattr(paddleocr, "__version__", None),
            "paddlex": getattr(paddlex, "__version__", None),
            "paddlepaddle": getattr(paddle, "__version__", None),
        },
        "pipeline_version": args.pipeline_version,
        "layout_model": "PP-DocLayoutV4",
        "vl_backend": "vllm-server",
        "vl_rec_server_url": args.server_url,
        "use_layout_deform": bool(args.use_layout_deform),
        "device": args.device,
        "init_s": init_s,
        "pages": pages_out,
    }
    out_path = Path(args.out_json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
