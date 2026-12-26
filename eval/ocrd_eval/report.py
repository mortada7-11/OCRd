"""Aggregate evaluated runs into summary JSON and Markdown report."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .metrics import evaluate_run


def _fmt(value: Any, digits: int = 3, *, pct: bool = False) -> str:
    if value is None:
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if pct:
        number *= 100.0
        return f"{number:.{max(0, digits - 2)}f}%"
    return f"{number:.{digits}f}"


def _overlay_extras(evaluated: dict[str, Any]) -> dict[str, Any]:
    pages = evaluated.get("pages", [])
    text_pages = [p for p in pages if p.get("formula", {}).get("gt_count", 0) == 0]
    edits = sum(p["char_edits"] for p in text_pages)
    ref_chars = sum(p["ref_chars"] for p in text_pages)
    w_edits = sum(p["word_edits"] for p in text_pages)
    ref_words = sum(p["ref_words"] for p in text_pages)
    show_ops = [p.get("overlay", {}).get("show_ops", 0) for p in pages if p.get("overlay")]
    ratios = [
        p["overlay"]["show_ops_per_word"]
        for p in pages
        if p.get("overlay") and p["overlay"].get("show_ops_per_word") is not None
    ]
    heights = [
        p["overlay"]["median_char_height_pt"]
        for p in pages
        if p.get("overlay") and p["overlay"].get("median_char_height_pt")
    ]
    coverages = [
        p["overlay"]["char_box_coverage"]
        for p in pages
        if p.get("overlay") and p["overlay"].get("char_box_coverage") is not None
    ]
    return {
        "text_cer_excluding_formula_page": (edits / ref_chars) if ref_chars else None,
        "text_wer_excluding_formula_page": (w_edits / ref_words) if ref_words else None,
        "formula_pages_excluded": len(pages) - len(text_pages),
        "show_ops_total": sum(show_ops),
        "show_ops_per_word_mean": (sum(ratios) / len(ratios)) if ratios else None,
        "median_char_height_pt_mean": (sum(heights) / len(heights)) if heights else None,
        "char_box_coverage_mean": (sum(coverages) / len(coverages)) if coverages else None,
    }


def build_summary(ground_truth: dict[str, Any], evaluated_runs: list[dict[str, Any]]) -> dict[str, Any]:
    entries = []
    for run in evaluated_runs:
        agg = run.get("aggregate", {})
        entry = {
            "engine": run.get("engine"),
            "engine_version": run.get("engine_version"),
            "pinned": run.get("pinned"),
            "config": run.get("config"),
            "aggregate": agg,
            "throughput": run.get("throughput", []),
            "vram": run.get("vram"),
            "overlay_extras": _overlay_extras(run)
            if any(p.get("overlay") for p in run.get("pages", []))
            else None,
            "pages": run.get("pages", []),
        }
        entries.append(entry)
    return {
        "schema_version": 1,
        "corpus_version": ground_truth.get("corpus_version"),
        "corpus_description": ground_truth.get("description"),
        "page_count": len(ground_truth.get("pages", [])),
        "runs": entries,
    }


def _throughput_cell(run: dict[str, Any]) -> str:
    parts = []
    for trial in run.get("throughput", []):
        conc = trial.get("concurrency")
        pps = trial.get("pages_per_sec")
        if pps is not None:
            parts.append(f"{float(pps):.2f}@{conc}")
    return ", ".join(parts) or "—"


def _vram_cell(run: dict[str, Any]) -> str:
    vram = run.get("vram") or {}
    config = run.get("config") or {}
    if config.get("device") == "cpu" and not str(config.get("vl_backend", "")).startswith("vllm"):
        return "CPU (no GPU)"
    device = str(vram.get("device") or "")
    if "no GPU" in device and vram.get("peak_mib") is None:
        return "CPU (no GPU)"
    peak = vram.get("peak_mib")
    total = vram.get("total_mib")
    if peak is None:
        gpu = (vram.get("gpu") or vram.get("gpu_name")) or vram.get("device")
        return f"n/a ({gpu})" if gpu else "n/a"
    if total:
        return f"{peak} / {total} MiB"
    return f"{peak} MiB"


def render_markdown(summary: dict[str, Any]) -> str:
    runs = summary.get("runs", [])
    lines: list[str] = []
    lines.append("# OCR engine and overlay evaluation report")
    lines.append("")
    lines.append(
        f"Corpus: `{summary.get('corpus_description', '')}` "
        f"(v{summary.get('corpus_version')}, {summary.get('page_count')} pages)."
    )
    lines.append("")
    lines.append("## Engine comparison")
    lines.append("")
    lines.append(
        "| Engine | Version | CER | WER | Reading order | Table cell acc | Formula exact | "
        "Formula sim. | Arabic logical CER | Arabic presentation chars | Arabic reversed glyphs | "
        "Arabic token order | BBox granularity | Blank false positive | Pages/s @ concurrency | "
        "VRAM peak |"
    )
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|---|---|")
    for run in runs:
        agg = run.get("aggregate", {})
        gran = ", ".join(
            f"{k}:{v}" for k, v in (agg.get("bbox_granularity_counts") or {}).items()
        )
        blank_fp = (
            f"{agg.get('blank_false_positive_pages', 0)} "
            f"({agg.get('blank_output_chars_total', 0)} chars)"
        )
        lines.append(
            "| {engine} | {version} | {cer} | {wer} | {ro} ({cov}) | {table} | {fexact} | "
            "{fsim} | {ar_cer} | {ar_forms} | {ar_rev} | {ar_order} | {gran} | {blank_fp} | "
            "{tput} | {vram} |".format(
                engine=run.get("engine"),
                version=(run.get("engine_version") or "—").replace("|", "/"),
                cer=_fmt(agg.get("cer")),
                wer=_fmt(agg.get("wer")),
                ro=_fmt(agg.get("reading_order")),
                cov=_fmt(agg.get("reading_order_coverage"), 2),
                table=_fmt(agg.get("table_cell_accuracy")),
                fexact=_fmt(agg.get("formula_exact_match_rate")),
                fsim=_fmt(agg.get("formula_similarity")),
                ar_cer=_fmt(agg.get("arabic_logical_cer")),
                ar_forms=agg.get("arabic_presentation_form_chars"),
                ar_rev=_fmt(agg.get("arabic_reversed_word_fraction")),
                ar_order=_fmt(agg.get("arabic_token_order_accuracy")),
                gran=gran or "—",
                blank_fp=blank_fp,
                tput=_throughput_cell(run),
                vram=_vram_cell(run),
            )
        )
    lines.append("")
    lines.append("Notes: CER/WER are micro-averaged over non-blank pages. For overlay runs, text is "
                 "extracted from the searchable PDF; table/formula structure is not expected from "
                 "a text layer (structure is scored on the primary engine) and formula pages are "
                 "excluded from overlay text CER/WER. BBox granularity is the engine-reported or "
                 "PDF-observed text box level. Blank pages are reported separately so a hallucinated "
                 "blank does not inflate CER. VRAM peak is total GPU usage sampled via nvidia-smi and "
                 "includes the host baseline; CPU-only candidates report no GPU use.")
    lines.append("")

    lines.append("## Overlay candidates")
    lines.append("")
    lines.append("Overlay candidates are compared on searchable text fidelity and PDF text-layer "
                 "bounding-box granularity; table and formula structure comes from the primary engine.")
    lines.append("")
    lines.append(
        "| Overlay candidate | Version | Text CER (excl. formula) | Text WER | Arabic logical CER | "
        "Presentation-form chars | Reversed glyph frac. | Token order | PDF bbox granularity | "
        "Show ops/word | Median char height pt | Char box coverage | Pages/s @ workers | VRAM peak |"
    )
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|---|---|")
    for run in runs:
        extras = run.get("overlay_extras")
        if not extras:
            continue
        agg = run.get("aggregate", {})
        gran = ", ".join(
            f"{k}:{v}" for k, v in (agg.get("bbox_granularity_counts") or {}).items()
        )
        lines.append(
            "| {engine} | {version} | {cer} | {wer} | {ar_cer} | {forms} | {rev} | {order} | "
            "{gran} | {ops} | {height} | {cov} | {tput} | {vram} |".format(
                engine=run.get("engine"),
                version=(run.get("engine_version") or "—").replace("|", "/"),
                cer=_fmt(extras.get("text_cer_excluding_formula_page")),
                wer=_fmt(extras.get("text_wer_excluding_formula_page")),
                ar_cer=_fmt(agg.get("arabic_logical_cer")),
                forms=agg.get("arabic_presentation_form_chars"),
                rev=_fmt(agg.get("arabic_reversed_word_fraction")),
                order=_fmt(agg.get("arabic_token_order_accuracy")),
                gran=gran or "—",
                ops=_fmt(extras.get("show_ops_per_word_mean"), 2),
                height=_fmt(extras.get("median_char_height_pt_mean"), 1),
                cov=_fmt(extras.get("char_box_coverage_mean"), 2),
                tput=_throughput_cell(run),
                vram=_vram_cell(run),
            )
        )
    lines.append("")

    lines.append("## Accuracy by language")
    lines.append("")
    lines.append(
        "| Engine | Lang | Pages | CER | WER | Reading order | Table cell acc | Formula sim. | Arabic logical CER |"
    )
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|")
    for run in runs:
        by_lang = run.get("aggregate", {}).get("by_language") or {}
        for lang, metrics in sorted(by_lang.items()):
            lines.append(
                f"| {run.get('engine')} | {lang} | {metrics.get('pages')} | "
                f"{_fmt(metrics.get('cer'))} | {_fmt(metrics.get('wer'))} | "
                f"{_fmt(metrics.get('reading_order'))} | "
                f"{_fmt(metrics.get('table_cell_accuracy'))} | "
                f"{_fmt(metrics.get('formula_similarity'))} | "
                f"{_fmt(metrics.get('arabic_logical_cer'))} |"
            )
    lines.append("")

    lines.append("## Throughput and VRAM")
    lines.append("")
    lines.append("| Engine | Concurrency | Label | Wall s | Pages/s | Mean latency s | P95 latency s | VRAM peak MiB |")
    lines.append("|---|---:|---|---:|---:|---:|---:|---:|")
    for run in runs:
        run_vram = _vram_cell(run)
        for trial in run.get("throughput", []):
            if run_vram == "CPU (no GPU)":
                peak = None
            else:
                peak = (trial.get("vram") or {}).get("peak_mib") or (
                    (run.get("vram") or {}).get("peak_mib")
                )
            lines.append(
                f"| {run.get('engine')} | {trial.get('concurrency')} | "
                f"{trial.get('label', '')} | {_fmt(trial.get('wall_s'), 2)} | "
                f"{_fmt(trial.get('pages_per_sec'), 3)} | {_fmt(trial.get('mean_latency_s'), 3)} | "
                f"{_fmt(trial.get('p95_latency_s'), 3)} | {peak if peak is not None else '—'} |"
            )
    lines.append("")

    lines.append("## Per-page detail")
    lines.append("")
    for run in runs:
        lines.append(f"### {run.get('engine')}")
        lines.append("")
        lines.append(
            "| Page | CER | WER | Reading order | Table cell | Formula sim. | Arabic logical CER | "
            "Arabic forms | Reversed glyphs | Arabic token order | BBox granularity | BBox count | "
            "Latency s |"
        )
        lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|")
        for page in run.get("pages", []):
            lines.append(
                f"| {page.get('page_id')} | {_fmt(page.get('cer'))} | {_fmt(page.get('wer'))} | "
                f"{_fmt(page.get('reading_order', {}).get('score'), 2)} | "
                f"{_fmt(page.get('table', {}).get('cell_accuracy'), 2)} | "
                f"{_fmt(page.get('formula', {}).get('mean_similarity'), 2)} | "
                f"{_fmt(page.get('arabic', {}).get('logical_cer'))} | "
                f"{page.get('arabic', {}).get('presentation_form_chars')} | "
                f"{_fmt(page.get('arabic', {}).get('reversed_word_fraction'))} | "
                f"{_fmt(page.get('arabic', {}).get('token_order_accuracy'))} | "
                f"{page.get('bbox_granularity')} | {page.get('bbox_count')} | "
                f"{_fmt(page.get('latency_s'), 2)} |"
            )
        lines.append("")
    return "\n".join(lines) + "\n"


def write_report(
    ground_truth: dict[str, Any],
    raw_runs: list[dict[str, Any]],
    out_dir: Path | str,
) -> dict[str, Any]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    evaluated_dir = out / "evaluated"
    evaluated_dir.mkdir(parents=True, exist_ok=True)
    evaluated_runs: list[dict[str, Any]] = []
    for raw in raw_runs:
        evaluated = evaluate_run(ground_truth, raw)
        evaluated_runs.append(evaluated)
        engine = str(evaluated.get("engine") or "unknown")
        (evaluated_dir / f"{engine}.evaluated.json").write_text(
            json.dumps(evaluated, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    summary = build_summary(ground_truth, evaluated_runs)
    (out / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (out / "report.md").write_text(render_markdown(summary), encoding="utf-8")
    return summary
