"""Overlay candidate: OCRmyPDF + Tesseract (fra+ara+eng)."""

from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from ..corpus import DEFAULT_CORPUS_DIR, load_ground_truth
from ..pdf_overlay import extract_overlay_pdf
from .base import command_version, environment_info, utc_now, write_run_json


def _tesseract_langs() -> list[str]:
    exe = shutil.which("tesseract")
    if not exe:
        return []
    result = subprocess.run([exe, "--list-langs"], capture_output=True, text=True, check=False)
    return [line.strip() for line in result.stdout.splitlines()[1:] if line.strip()]


def run_ocrmypdf_overlay(
    corpus_dir: Path | str = DEFAULT_CORPUS_DIR,
    *,
    out_json: Path | str,
    work_dir: Path | str,
    jobs_levels: list[int] | None = None,
    languages: str = "fra+ara+eng",
    optimize: int = 0,
    output_type: str = "pdf",
    timeout_s: int = 1800,
) -> dict[str, Any]:
    corpus_root = Path(corpus_dir).resolve()
    ground_truth = load_ground_truth(corpus_root)
    source_pdf = corpus_root / "corpus.pdf"
    work = Path(work_dir).resolve()
    work.mkdir(parents=True, exist_ok=True)
    jobs_levels = jobs_levels or [1, 4]

    ocrmypdf_exe = shutil.which("ocrmypdf")
    if not ocrmypdf_exe:
        raise RuntimeError("ocrmypdf executable not found in PATH")
    trials: list[dict[str, Any]] = []
    primary_pdf: Path | None = None
    primary_jobs: int | None = None
    for jobs in jobs_levels:
        out_pdf = work / f"ocrmypdf_j{jobs}.pdf"
        if out_pdf.exists():
            out_pdf.unlink()
        command = [
            ocrmypdf_exe,
            "--force-ocr",
            "--output-type",
            output_type,
            "--optimize",
            str(optimize),
            "-j",
            str(jobs),
            "-l",
            languages,
            str(source_pdf),
            str(out_pdf),
        ]
        start = time.perf_counter()
        result = subprocess.run(
            command,
            cwd=str(work),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        elapsed = time.perf_counter() - start
        if result.returncode != 0:
            raise RuntimeError(
                f"ocrmypdf failed (exit {result.returncode}):\n{result.stdout[-2000:]}\n{result.stderr[-2000:]}"
            )
        pages = len(ground_truth["pages"])
        trials.append(
            {
                "concurrency": jobs,
                "label": "ocrmypdf -j workers",
                "wall_s": elapsed,
                "pages_per_sec": pages / elapsed if elapsed > 0 else None,
                "mean_latency_s": elapsed / pages if pages else None,
                "p95_latency_s": None,
            }
        )
        if primary_pdf is None:
            primary_pdf = out_pdf
            primary_jobs = jobs

    assert primary_pdf is not None
    extracted = extract_overlay_pdf(primary_pdf, ground_truth)
    for page in extracted["pages"]:
        page.setdefault("overlay", {})["engine_bbox_granularity"] = "word"
        page["overlay"]["engine_bbox_source"] = "Tesseract word boxes (PDF text layer)"
    run = {
        "engine": "ocrmypdf_tesseract",
        "engine_version": f"OCRmyPDF {command_version(['ocrmypdf', '--version']) or 'unknown'} / "
        f"Tesseract {command_version(['tesseract', '--version']) or 'unknown'}",
        "pinned": {
            "ocrmypdf": command_version(["ocrmypdf", "--version"]),
            "tesseract": command_version(["tesseract", "--version"]),
            "languages": languages,
            "installed_tesseract_langs": _tesseract_langs(),
        },
        "config": {
            "candidate": "overlay",
            "source_pdf": str(source_pdf),
            "languages": languages,
            "optimize": optimize,
            "output_type": output_type,
            "jobs_levels": jobs_levels,
            "primary_pdf": str(primary_pdf),
            "primary_jobs": primary_jobs,
            "command": (
                "ocrmypdf --force-ocr --output-type {output_type} --optimize {optimize} "
                "-j {jobs} -l {languages} corpus.pdf out.pdf"
            ),
            "text_layer": "Tesseract invisible word-level text layer via OCRmyPDF",
        },
        "outputs": {"pdf": str(primary_pdf)},
        "use_overlay_text": True,
        "pages": extracted["pages"],
        "throughput": trials,
        "vram": {
            "peak_mib": None,
            "device": "CPU (Tesseract, no GPU used)",
        },
        "environment": environment_info(),
        "created_at": utc_now(),
    }
    write_run_json(out_json, run)
    return run
