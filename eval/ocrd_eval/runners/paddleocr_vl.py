"""Primary engine runner: PaddleOCR-VL-1.8 + PP-DocLayoutV4 via vLLM server."""

from __future__ import annotations

import json
import math
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from ..corpus import DEFAULT_CORPUS_DIR, load_ground_truth
from ..vram import VramSampler, query_gpu_info
from .base import environment_info, utc_now, write_run_json

DEFAULT_WORKER = Path(__file__).resolve().parents[2] / "workers" / "paddleocr_vl_worker.py"


def run_paddleocr_vl(
    corpus_dir: Path | str = DEFAULT_CORPUS_DIR,
    *,
    out_json: Path | str,
    work_dir: Path | str,
    paddle_python: str,
    server_url: str,
    device: str = "cpu",
    pipeline_version: str = "v1.8",
    use_layout_deform: bool = False,
    worker_script: Path | str = DEFAULT_WORKER,
    pinned: dict[str, Any] | None = None,
    timeout_s: int = 3600,
    extra_worker_args: list[str] | None = None,
) -> dict[str, Any]:
    corpus_root = Path(corpus_dir).resolve()
    ground_truth = load_ground_truth(corpus_root)
    work = Path(work_dir).resolve()
    artifacts_dir = work / "artifacts"
    work.mkdir(parents=True, exist_ok=True)
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    worker_json = work / "paddleocr_vl_worker.json"
    command = [
        str(Path(paddle_python).expanduser()),
        str(Path(worker_script).resolve()),
        "--corpus-dir",
        str(corpus_root),
        "--out-json",
        str(worker_json),
        "--artifacts-dir",
        str(artifacts_dir),
        "--server-url",
        server_url,
        "--device",
        device,
        "--pipeline-version",
        pipeline_version,
    ]
    if use_layout_deform:
        command.append("--use-layout-deform")
    if extra_worker_args:
        command.extend(extra_worker_args)

    baseline_info = query_gpu_info()
    baseline_mib = (baseline_info or {}).get("gpu", {}).get("used_mib")
    sampler = VramSampler(interval_s=0.2).start()
    env = dict(os.environ)
    env.setdefault("PADDLE_PDX_MODEL_SOURCE", "huggingface")
    env.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")
    start = time.perf_counter()
    result = subprocess.run(
        command,
        cwd=str(work),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    wall = time.perf_counter() - start
    vram = sampler.stop()
    if result.returncode != 0:
        raise RuntimeError(
            f"PaddleOCR-VL worker failed (exit {result.returncode}):\n"
            f"{result.stdout[-3000:]}\n{result.stderr[-3000:]}"
        )
    worker = json.loads(worker_json.read_text(encoding="utf-8"))
    pages = []
    latencies = []
    for worker_page in worker["pages"]:
        latency = worker_page.get("latency_s")
        if latency is not None:
            latencies.append(float(latency))
        pages.append(
            {
                "page_id": worker_page["page_id"],
                "markdown": worker_page.get("markdown", ""),
                "latency_s": latency,
                "bbox_granularity": worker_page.get("bbox_granularity", "none"),
                "bbox_count": worker_page.get("bbox_count", 0),
                "block_count": worker_page.get("block_count", 0),
                "block_labels": worker_page.get("block_labels", []),
                "spotting_box_count": worker_page.get("spotting_box_count", 0),
                "artifacts_json": worker_page.get("artifacts_json"),
            }
        )
    latency_sorted = sorted(latencies)
    p95 = (
        latency_sorted[max(0, math.ceil(0.95 * len(latency_sorted)) - 1)]
        if latency_sorted
        else None
    )
    page_count = len(pages)
    versions = worker.get("engine_versions", {})
    vram.update(
        {
            "server_idle_or_baseline_mib": baseline_mib,
            "note": "GPU memory sampled across the vLLM server and PaddleX layout client",
        }
    )
    run = {
        "engine": "paddleocr_vl",
        "engine_version": "PaddleOCR {paddleocr} / PaddleX {paddlex} / PaddlePaddle {paddlepaddle} / "
        "PaddleOCR-VL-1.8 + PP-DocLayoutV4 / vLLM 0.19.0".format(
            paddleocr=versions.get("paddleocr"),
            paddlex=versions.get("paddlex"),
            paddlepaddle=versions.get("paddlepaddle"),
        ),
        "pinned": pinned or {},
        "config": {
            "candidate": "primary",
            "pipeline_version": pipeline_version,
            "layout_model": worker.get("layout_model", "PP-DocLayoutV4"),
            "vl_backend": worker.get("vl_backend"),
            "vl_rec_server_url": server_url,
            "use_layout_deform": use_layout_deform,
            "device_layout": device,
            "init_s": worker.get("init_s"),
            "worker_command": command,
            "bbox_granularity_note": "PP-DocLayoutV4 layout blocks; VLM Markdown output",
        },
        "outputs": {"artifacts_dir": str(artifacts_dir), "worker_json": str(worker_json)},
        "pages": pages,
        "throughput": [
            {
                "concurrency": 1,
                "label": "sequential page pipeline",
                "wall_s": wall,
                "pages_per_sec": page_count / wall if wall > 0 else None,
                "mean_latency_s": (sum(latencies) / len(latencies)) if latencies else None,
                "p95_latency_s": p95,
            }
        ],
        "vram": vram,
        "environment": environment_info(),
        "created_at": utc_now(),
    }
    write_run_json(out_json, run)
    return run
