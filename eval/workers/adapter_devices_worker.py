#!/usr/bin/env python3
"""Runs the production adapter over the corpus, with layout and overlay on the devices of its environment.

Run inside the image of a GPU worker, with its settings (OCRD_VLLM_URL, OCRD_LAYOUT_DEVICE, ...) and
this repository's eval/ on PYTHONPATH. It writes two runs for `ocrd-eval report`: the text of the
primary engine as Markdown, and the overlay's lines. The first pass also loads the models, so
its time is reported apart from that of the passes after it, unless it is the only one (`--passes 0`).
"""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

from ocrd_eval.runners.base import environment_info, utc_now, write_run_json
from ocrd_eval.vram import VramSampler, query_used_mib

from ocrd_v2 import PaddleOCREngine, canonical_to_json, canonical_to_markdown, parse_image


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus-dir", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--label", required=True, help="Names this combination of devices")
    parser.add_argument("--passes", type=int, default=3, help="Passes after the first one")
    args = parser.parse_args()

    corpus = Path(args.corpus_dir)
    out = Path(args.out_dir)
    (out / args.label).mkdir(parents=True, exist_ok=True)
    pages = json.loads((corpus / "ground_truth.json").read_text(encoding="utf-8"))["pages"]
    engine = PaddleOCREngine.from_env()

    before = query_used_mib()
    sampler = VramSampler(interval_s=0.2).start()
    passes: list[dict[str, float]] = []
    documents = {}
    changed = set()
    for number in range(1 + args.passes):
        seconds = {}
        for page in pages:
            start = time.perf_counter()
            document = parse_image(corpus / page["file"], engine=engine)
            seconds[page["page_id"]] = time.perf_counter() - start
            page_text = [block.text for block in document.pages[0].blocks] + [
                line.text for line in document.pages[0].text_lines_in_reading_order()
            ]
            if documents.setdefault(page["page_id"], (document, page_text))[1] != page_text:
                changed.add(page["page_id"])
        passes.append(seconds)
        print(args.label, "pass", number, f"{sum(seconds.values()):.1f} s", flush=True)
    vram = sampler.stop() | {"before_mib": before, "after_mib": query_used_mib()}

    warm = passes[1:]
    label = f"adapter, {len(warm)} warm passes" if warm else "adapter, first pass with loading"
    measured = warm or passes
    wall = sum(sum(seconds.values()) for seconds in measured)
    mean = {p["page_id"]: sum(s[p["page_id"]] for s in measured) / len(measured) for p in pages}
    texts = {}
    for page_id, (document, _) in documents.items():
        (out / args.label / f"{page_id}.json").write_text(canonical_to_json(document), encoding="utf-8")
        lines = document.pages[0].text_lines_in_reading_order()
        texts[page_id] = {
            "primary": canonical_to_markdown(document).markdown,
            "overlay": "\n".join(line.text for line in lines),
        }
    common = {
        "engine_version": f"{PaddleOCREngine.name} {PaddleOCREngine.version}",
        "config": {
            "device": os.getenv("OCRD_OVERLAY_DEVICE", "cpu"),
            "device_layout": os.getenv("OCRD_LAYOUT_DEVICE", "cpu"),
            "vl_backend": "vllm-server",
            "cpu_threads": os.getenv("OCRD_PADDLE_CPU_THREADS", "4"),
            "pages_that_changed_between_passes": sorted(changed),
            "seconds_by_pass": passes,
        },
        "throughput": [{
            "concurrency": 1,
            "label": label,
            "wall_s": wall,
            "pages_per_sec": len(measured) * len(pages) / wall,
            "mean_latency_s": wall / (len(measured) * len(pages)),
        }],
        "vram": vram,
        "environment": environment_info(),
        "created_at": utc_now(),
    }
    for layer, granularity in (("primary", "block"), ("overlay", "line")):
        write_run_json(
            out / f"{args.label}-{layer}.run.json",
            {
                "engine": f"{args.label}-{layer}",
                **common,
                # The overlay also reads the words in tables, which only this reference text has.
                "use_overlay_text": layer == "overlay",
                "pages": [
                    {
                        "page_id": page_id,
                        "markdown": text[layer],
                        "latency_s": mean[page_id],
                        "bbox_granularity": granularity,
                    }
                    for page_id, text in texts.items()
                ],
            },
        )


if __name__ == "__main__":
    main()
