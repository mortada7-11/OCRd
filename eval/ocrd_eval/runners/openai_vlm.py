"""End-to-end VLM runner using a vLLM OpenAI-compatible server.

Used for OvisOCR2: one image + prompt -> page Markdown (no bounding boxes).
"""

from __future__ import annotations

import base64
import concurrent.futures
import json
import math
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from ..corpus import DEFAULT_CORPUS_DIR, load_ground_truth
from ..vram import VramSampler, query_used_mib
from .base import environment_info, utc_now, write_run_json

OVISOCR2_PROMPT = (
    "\nExtract all readable content from the image in natural human reading order and output the "
    "result as a single Markdown document. For charts or images, represent them using an HTML image "
    'tag: <img src="images/bbox_{left}_{top}_{right}_{bottom}.jpg" />, where left, top, right, bottom '
    "are bounding box coordinates scaled to [0, 1000). Format formulas as LaTeX. Format tables as "
    "HTML: <table>...</table>. Transcribe all other text as standard Markdown. Preserve the original "
    "text without translation or paraphrasing."
)


def _data_uri(path: Path) -> str:
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def _http_json(url: str, payload: dict[str, Any] | None = None, timeout_s: float = 900.0) -> Any:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method="POST" if payload is not None else "GET")
    with urllib.request.urlopen(request, timeout=timeout_s) as response:
        return json.loads(response.read().decode("utf-8"))


def _chat_completion(
    server_url: str,
    model: str,
    image_uri: str,
    prompt: str,
    *,
    max_tokens: int,
    temperature: float,
    timeout_s: float,
    extra_body: dict[str, Any] | None,
) -> tuple[str, dict[str, Any]]:
    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": image_uri}},
                    {"type": "text", "text": prompt},
                ],
            }
        ],
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if extra_body:
        payload.update(extra_body)
    url = server_url.rstrip("/") + "/chat/completions"
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            response = _http_json(url, payload, timeout_s=timeout_s)
            message = response["choices"][0]["message"]
            content = message.get("content") or ""
            if isinstance(content, list):
                content = "".join(
                    part.get("text", "") if isinstance(part, dict) else str(part) for part in content
                )
            return content.strip(), {
                "usage": response.get("usage"),
                "finish_reason": response["choices"][0].get("finish_reason"),
            }
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:1000]
            last_error = RuntimeError(f"HTTP {exc.code} from {url}: {body}")
            if exc.code < 500:
                raise last_error from exc
        except Exception as exc:  # network/timeout errors
            last_error = exc
        time.sleep(2.0)
    assert last_error is not None
    raise last_error


def run_openai_vlm(
    corpus_dir: Path | str = DEFAULT_CORPUS_DIR,
    *,
    out_json: Path | str,
    work_dir: Path | str,
    server_url: str,
    model_name: str,
    engine: str,
    engine_version: str = "",
    prompt: str = OVISOCR2_PROMPT,
    concurrency_levels: list[int] | None = None,
    max_tokens: int = 16384,
    temperature: float = 0.0,
    timeout_s: float = 900.0,
    extra_body: dict[str, Any] | None = None,
    pinned: dict[str, Any] | None = None,
    warmup: bool = True,
) -> dict[str, Any]:
    corpus_root = Path(corpus_dir).resolve()
    ground_truth = load_ground_truth(corpus_root)
    work = Path(work_dir).resolve()
    work.mkdir(parents=True, exist_ok=True)
    concurrency_levels = concurrency_levels or [1, 2, 4]
    extra_body = extra_body if extra_body is not None else {"chat_template_kwargs": {"enable_thinking": False}}

    page_images = {
        page["page_id"]: _data_uri(corpus_root / page["file"]) for page in ground_truth["pages"]
    }
    page_ids = [page["page_id"] for page in ground_truth["pages"]]
    server_models: Any = None
    try:
        server_models = _http_json(server_url.rstrip("/") + "/models", timeout_s=30.0)
    except Exception as exc:
        server_models = {"error": str(exc)}

    warmup_s = None
    if warmup and page_ids:
        start = time.perf_counter()
        _chat_completion(
            server_url,
            model_name,
            page_images[page_ids[0]],
            prompt,
            max_tokens=min(max_tokens, 512),
            temperature=temperature,
            timeout_s=timeout_s,
            extra_body=extra_body,
        )
        warmup_s = time.perf_counter() - start

    idle_mib = query_used_mib()
    sampler = VramSampler(interval_s=0.2).start()
    trials: list[dict[str, Any]] = []
    primary_outputs: dict[str, dict[str, Any]] = {}
    for concurrency in concurrency_levels:
        latencies: dict[str, float] = {}
        results: dict[str, tuple[str, dict[str, Any]]] = {}

        def do_page(page_id: str) -> tuple[str, float, str, dict[str, Any]]:
            t0 = time.perf_counter()
            content, meta = _chat_completion(
                server_url,
                model_name,
                page_images[page_id],
                prompt,
                max_tokens=max_tokens,
                temperature=temperature,
                timeout_s=timeout_s,
                extra_body=extra_body,
            )
            return page_id, time.perf_counter() - t0, content, meta

        wall_start = time.perf_counter()
        with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
            futures = [pool.submit(do_page, pid) for pid in page_ids]
            for future in concurrent.futures.as_completed(futures):
                page_id, latency, content, meta = future.result()
                latencies[page_id] = latency
                results[page_id] = (content, meta)
        wall = time.perf_counter() - wall_start
        latency_values = sorted(latencies.values())
        p95 = (
            latency_values[max(0, math.ceil(0.95 * len(latency_values)) - 1)]
            if latency_values
            else None
        )
        pages = len(page_ids)
        trials.append(
            {
                "concurrency": concurrency,
                "label": "http requests in flight",
                "wall_s": wall,
                "pages_per_sec": pages / wall if wall > 0 else None,
                "mean_latency_s": (sum(latency_values) / len(latency_values)) if latency_values else None,
                "p95_latency_s": p95,
                "per_page_latency_s": latencies,
            }
        )
        if not primary_outputs:
            for page_id, (content, meta) in results.items():
                primary_outputs[page_id] = {
                    "markdown": content,
                    "bbox_granularity": "none",
                    "bbox_count": 0,
                    "latency_s": latencies.get(page_id),
                    "finish_reason": meta.get("finish_reason"),
                    "usage": meta.get("usage"),
                }
    vram = sampler.stop()
    vram["idle_mib_after_warmup"] = idle_mib

    pages = []
    for page_id in page_ids:
        output = primary_outputs.get(page_id, {"markdown": "", "bbox_granularity": "none", "bbox_count": 0})
        output = {"page_id": page_id, **output}
        (work / f"{page_id}.md").write_text(output["markdown"], encoding="utf-8")
        pages.append(output)

    run = {
        "engine": engine,
        "engine_version": engine_version,
        "pinned": pinned or {},
        "config": {
            "candidate": "primary" if engine == "paddleocr_vl" else "fast_path_challenger",
            "server_url": server_url,
            "model_name": model_name,
            "prompt": prompt,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "extra_body": extra_body,
            "concurrency_levels": concurrency_levels,
            "warmup_s": warmup_s,
            "bbox_granularity_note": "End-to-end Markdown output; no text bounding boxes exposed",
        },
        "server_models": server_models,
        "outputs": {"artifacts_dir": str(work)},
        "pages": pages,
        "throughput": trials,
        "vram": vram,
        "environment": environment_info(),
        "created_at": utc_now(),
    }
    write_run_json(out_json, run)
    return run
