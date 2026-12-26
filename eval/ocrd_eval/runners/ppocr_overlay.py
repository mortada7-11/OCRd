"""Overlay candidate: PP-OCRv6 (+ PP-OCRv5 Arabic fallback) line boxes."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from ..corpus import DEFAULT_CORPUS_DIR, load_ground_truth
from ..pdf_overlay import build_searchable_pdf, extract_overlay_pdf
from ..vram import VramSampler
from .base import environment_info, utc_now, write_run_json

DEFAULT_WORKER = Path(__file__).resolve().parents[2] / "workers" / "pp_overlay_worker.py"


def run_ppocr_overlay(
    corpus_dir: Path | str = DEFAULT_CORPUS_DIR,
    *,
    out_json: Path | str,
    work_dir: Path | str,
    paddle_python: str,
    device: str = "cpu",
    worker_script: Path | str = DEFAULT_WORKER,
    pinned: dict[str, Any] | None = None,
    timeout_s: int = 3600,
) -> dict[str, Any]:
    corpus_root = Path(corpus_dir).resolve()
    ground_truth = load_ground_truth(corpus_root)
    work = Path(work_dir).resolve()
    work.mkdir(parents=True, exist_ok=True)
    worker_json = work / "pp_overlay_lines.json"
    command = [
        str(Path(paddle_python).expanduser()),
        str(Path(worker_script).resolve()),
        "--corpus-dir",
        str(corpus_root),
        "--out-json",
        str(worker_json),
        "--device",
        device,
    ]
    use_gpu = device.lower().startswith("gpu") or device.lower() == "cuda"
    sampler = VramSampler(interval_s=0.2).start() if use_gpu else None
    start = time.perf_counter()
    env = dict(os.environ)
    env.setdefault("PADDLE_PDX_MODEL_SOURCE", "huggingface")
    env.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")
    result = subprocess.run(
        command,
        cwd=str(work),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    worker_wall = time.perf_counter() - start
    vram = (
        sampler.stop()
        if sampler is not None
        else {"peak_mib": None, "device": "CPU (no GPU used)"}
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"pp overlay worker failed (exit {result.returncode}):\n"
            f"{result.stdout[-3000:]}\n{result.stderr[-3000:]}"
        )
    worker_data = json.loads(worker_json.read_text(encoding="utf-8"))
    pages_by_id = {p["page_id"]: p for p in worker_data["pages"]}
    pages_lines: list[list[dict[str, Any]]] = []
    for gt_page in ground_truth["pages"]:
        page = pages_by_id.get(gt_page["page_id"], {"segments": []})
        pages_lines.append(page.get("segments") or page.get("lines") or [])

    pdf_path = work / "ppocrv6_overlay.pdf"
    t0 = time.perf_counter()
    build_searchable_pdf(corpus_root / "corpus.pdf", pdf_path, pages_lines, dpi=ground_truth.get("dpi", 150))
    overlay_build_s = time.perf_counter() - t0

    extracted = extract_overlay_pdf(pdf_path, ground_truth)
    for page in extracted["pages"]:
        page_id = page["page_id"]
        worker_page = pages_by_id.get(page_id, {})
        page.setdefault("overlay", {}).update(
            {
                "pdf_bbox_granularity": page.get("bbox_granularity"),
                "engine_bbox_granularity": worker_page.get("bbox_granularity", "line"),
                "engine_bbox_source": "PP-OCRv6 medium det + line polygons; Arabic lines via "
                "PP-OCRv5 mobile rec (return_word_box available but splits accented Latin words)",
                "line_count": worker_page.get("line_count", len(worker_page.get("lines", []))),
                "segment_count": len(worker_page.get("segments", [])),
                "latin_latency_s": worker_page.get("latin_latency_s"),
                "arabic_latency_s": worker_page.get("arabic_latency_s"),
            }
        )
        page["bbox_granularity"] = page["overlay"].get("engine_bbox_granularity") or page["bbox_granularity"]
        page["latency_s"] = worker_page.get("latency_s")

    page_count = len(ground_truth["pages"])
    versions = worker_data.get("engine_versions", {})
    run = {
        "engine": "ppocrv6_overlay",
        "engine_version": "PaddleOCR {paddleocr} / PaddleX {paddlex} / PaddlePaddle {paddlepaddle} "
        "(PP-OCRv6 medium + PP-OCRv5 Arabic rec)".format(
            paddleocr=versions.get("paddleocr"),
            paddlex=versions.get("paddlex"),
            paddlepaddle=versions.get("paddlepaddle"),
        ),
        "pinned": pinned or {},
        "config": {
            "candidate": "overlay",
            "device": device,
            "models": worker_data.get("models"),
            "init_latin_s": worker_data.get("init_latin_s"),
            "init_arabic_s": worker_data.get("init_arabic_s"),
            "overlay_build_s": overlay_build_s,
            "worker_command": command,
            "text_layer": "invisible line-level text layer via reportlab + pypdf; Latin detected/"
            "recognised by PP-OCRv6 medium, Arabic lines by arabic_PP-OCRv5_mobile_rec",
        },
        "outputs": {"pdf": str(pdf_path), "worker_lines": str(worker_json)},
        "use_overlay_text": True,
        "pages": extracted["pages"],
        "throughput": [
            {
                "concurrency": 1,
                "label": "sequential pages (pipeline)",
                "wall_s": worker_wall,
                "pages_per_sec": page_count / worker_wall if worker_wall > 0 else None,
                "mean_latency_s": worker_wall / page_count if page_count else None,
                "p95_latency_s": None,
            }
        ],
        "vram": vram,
        "environment": environment_info(),
        "created_at": utc_now(),
    }
    write_run_json(out_json, run)
    return run
