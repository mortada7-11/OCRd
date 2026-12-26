"""Command-line entrypoint for the OCRd evaluation harness."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .baseline import as_baseline, losses
from .corpus import DEFAULT_CORPUS_DIR, load_ground_truth, verify_corpus, verify_pins
from .release import run_release
from .report import write_report
from .runners.base import read_run_json
from .runners.ocrmypdf_tesseract import run_ocrmypdf_overlay
from .runners.openai_vlm import run_openai_vlm
from .runners.paddleocr_vl import run_paddleocr_vl
from .runners.ppocr_overlay import run_ppocr_overlay

DEFAULT_BASELINE = Path(__file__).resolve().parent.parent / "release-baseline.json"
DEFAULT_PINS = Path(__file__).resolve().parent.parent / "pins.json"
DEFAULT_WORKER = Path(__file__).resolve().parent.parent / "workers" / "pp_overlay_worker.py"
DEFAULT_PADDLE_VL_WORKER = (
    Path(__file__).resolve().parent.parent / "workers" / "paddleocr_vl_worker.py"
)


def _load_pins(path: Path | str | None, engine: str) -> dict[str, Any]:
    if not path:
        return {}
    pins_path = Path(path)
    if not pins_path.exists():
        return {}
    data = json.loads(pins_path.read_text(encoding="utf-8"))
    engines = data.get("engines", data)
    return dict(engines.get(engine, {})) if isinstance(engines, dict) else {}


def _int_list(value: str) -> list[int]:
    return [int(part.strip()) for part in value.split(",") if part.strip()]


def cmd_verify_corpus(args: argparse.Namespace) -> int:
    report = verify_corpus(args.corpus)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


def cmd_verify_pins(args: argparse.Namespace) -> int:
    report = verify_pins(
        args.pins,
        models_dir=args.models_dir,
        paddlex_dir=args.paddlex_dir,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


def cmd_run_ocrmypdf(args: argparse.Namespace) -> int:
    run = run_ocrmypdf_overlay(
        args.corpus,
        out_json=args.out,
        work_dir=args.work_dir,
        jobs_levels=_int_list(args.jobs),
        languages=args.languages,
        optimize=args.optimize,
        output_type=args.output_type,
        timeout_s=args.timeout,
    )
    print(f"Wrote {args.out}: {len(run['pages'])} pages")
    return 0


def cmd_run_ppocr_overlay(args: argparse.Namespace) -> int:
    run = run_ppocr_overlay(
        args.corpus,
        out_json=args.out,
        work_dir=args.work_dir,
        paddle_python=args.paddle_python,
        device=args.device,
        worker_script=args.worker_script,
        pinned=_load_pins(args.pinned_file, "ppocrv6_overlay"),
        timeout_s=args.timeout,
    )
    print(f"Wrote {args.out}: {len(run['pages'])} pages")
    return 0


def cmd_run_openai_vlm(args: argparse.Namespace) -> int:
    extra_body: dict[str, Any] | None = None
    if args.chat_template_kwargs:
        extra_body = {"chat_template_kwargs": json.loads(args.chat_template_kwargs)}
    run = run_openai_vlm(
        args.corpus,
        out_json=args.out,
        work_dir=args.work_dir,
        server_url=args.server_url,
        model_name=args.model_name,
        engine=args.engine,
        engine_version=args.engine_version,
        prompt=args.prompt,
        concurrency_levels=_int_list(args.concurrency),
        max_tokens=args.max_tokens,
        temperature=args.temperature,
        timeout_s=args.timeout,
        extra_body=extra_body,
        pinned=_load_pins(args.pinned_file, args.engine),
        warmup=not args.no_warmup,
    )
    print(f"Wrote {args.out}: {len(run['pages'])} pages")
    return 0


def cmd_run_paddleocr_vl(args: argparse.Namespace) -> int:
    run = run_paddleocr_vl(
        args.corpus,
        out_json=args.out,
        work_dir=args.work_dir,
        paddle_python=args.paddle_python,
        server_url=args.server_url,
        device=args.device,
        pipeline_version=args.pipeline_version,
        use_layout_deform=args.use_layout_deform,
        worker_script=args.worker_script,
        pinned=_load_pins(args.pinned_file, "paddleocr_vl"),
        timeout_s=args.timeout,
        extra_worker_args=args.worker_arg,
    )
    print(f"Wrote {args.out}: {len(run['pages'])} pages")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    ground_truth = load_ground_truth(args.corpus)
    raw_runs = [read_run_json(path) for path in args.runs]
    summary = write_report(ground_truth, raw_runs, args.out_dir)
    print(f"Wrote {args.out_dir}/summary.json and report.md ({len(summary['runs'])} runs)")
    return 0


def cmd_release(args: argparse.Namespace) -> int:
    ground_truth = load_ground_truth()
    runs = run_release(args.out_dir, label=args.label, passes=args.passes)
    summary = write_report(ground_truth, [read_run_json(path) for path in runs], args.out_dir)
    print(f"Wrote {args.out_dir}/summary.json and report.md")
    return _compare(summary, args.baseline)


def cmd_check_pdfs(args: argparse.Namespace) -> int:
    from .pdf_checks import check_pdfs, fetch_artifacts  # only this command needs pikepdf

    directory = Path(args.dir)
    if args.api:
        key = Path(args.key_file).read_text(encoding="utf-8").strip()
        fetch_artifacts(args.api, key, DEFAULT_CORPUS_DIR / "corpus.pdf", directory)
    results = check_pdfs(
        directory, load_ground_truth(), verapdf=not args.without_verapdf, tolerance=args.tolerance
    )
    (directory / "pdf-checks.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    for problem in results["problems"]:
        print(f"problem: {problem}")
    print(json.dumps({name: value for name, value in results.items() if name != "problems"}, indent=2))
    return 1 if results["problems"] else 0


def _compare(summary: dict[str, Any], path: str) -> int:
    baseline = Path(path)
    if not baseline.exists():
        print(f"worse: there is no baseline in {path} to compare with (see `ocrd-eval accept`)")
        return 1
    worse = losses(summary, json.loads(baseline.read_text(encoding="utf-8")))
    for loss in worse:
        print(f"worse: {loss}")
    print(f"{len(worse)} losses against {path}" if worse else f"Nothing is worse than in {path}")
    return 1 if worse else 0


def cmd_compare(args: argparse.Namespace) -> int:
    return _compare(json.loads(Path(args.summary).read_text(encoding="utf-8")), args.baseline)


def cmd_accept(args: argparse.Namespace) -> int:
    summary = json.loads(Path(args.summary).read_text(encoding="utf-8"))
    accepted = as_baseline(summary)
    if missing := losses(summary, accepted):
        print("Not accepted: " + "; ".join(missing))
        return 1
    Path(args.baseline).write_text(
        json.dumps(accepted, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    print(f"Wrote {args.baseline}. Commit it with the reason for every score that is worse.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ocrd-eval", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("verify-corpus", help="Verify golden corpus integrity and category coverage")
    p.add_argument("--corpus", default=str(DEFAULT_CORPUS_DIR))
    p.set_defaults(func=cmd_verify_corpus)

    p = sub.add_parser("verify-pins", help="Verify downloaded model weights against pins.json SHA-256s")
    p.add_argument("--pins", default=str(DEFAULT_PINS))
    p.add_argument("--models-dir", default=None)
    p.add_argument("--paddlex-dir", default=None)
    p.set_defaults(func=cmd_verify_pins)

    p = sub.add_parser("run-ocrmypdf", help="Run OCRmyPDF + Tesseract overlay candidate")
    p.add_argument("--corpus", default=str(DEFAULT_CORPUS_DIR))
    p.add_argument("--out", required=True)
    p.add_argument("--work-dir", required=True)
    p.add_argument("--jobs", default="1,4", help="Comma-separated OCRmyPDF -j values for throughput")
    p.add_argument("--languages", default="fra+ara+eng")
    p.add_argument("--optimize", type=int, default=0)
    p.add_argument("--output-type", default="pdf")
    p.add_argument("--timeout", type=int, default=1800)
    p.set_defaults(func=cmd_run_ocrmypdf)

    p = sub.add_parser("run-ppocrv6-overlay", help="Run PP-OCRv6 (+ Arabic) overlay candidate")
    p.add_argument("--corpus", default=str(DEFAULT_CORPUS_DIR))
    p.add_argument("--out", required=True)
    p.add_argument("--work-dir", required=True)
    p.add_argument("--paddle-python", required=True)
    p.add_argument("--device", default="cpu")
    p.add_argument("--worker-script", default=str(DEFAULT_WORKER))
    p.add_argument("--pinned-file", default=str(DEFAULT_PINS))
    p.add_argument("--timeout", type=int, default=3600)
    p.set_defaults(func=cmd_run_ppocr_overlay)

    p = sub.add_parser("run-openai-vlm", help="Run an end-to-end VLM through a vLLM OpenAI server")
    p.add_argument("--corpus", default=str(DEFAULT_CORPUS_DIR))
    p.add_argument("--out", required=True)
    p.add_argument("--work-dir", required=True)
    p.add_argument("--server-url", required=True)
    p.add_argument("--model-name", required=True)
    p.add_argument("--engine", required=True)
    p.add_argument("--engine-version", default="")
    p.add_argument("--prompt", default=None)
    p.add_argument("--concurrency", default="1,2,4")
    p.add_argument("--max-tokens", type=int, default=16384)
    p.add_argument("--temperature", type=float, default=0.0)
    p.add_argument("--timeout", type=float, default=900.0)
    p.add_argument("--chat-template-kwargs", default='{"enable_thinking": false}')
    p.add_argument("--no-warmup", action="store_true")
    p.add_argument("--pinned-file", default=str(DEFAULT_PINS))
    p.set_defaults(func=cmd_run_openai_vlm)

    p = sub.add_parser("run-paddleocr-vl", help="Run PaddleOCR-VL-1.8 + PP-DocLayoutV4")
    p.add_argument("--corpus", default=str(DEFAULT_CORPUS_DIR))
    p.add_argument("--out", required=True)
    p.add_argument("--work-dir", required=True)
    p.add_argument("--paddle-python", required=True)
    p.add_argument("--server-url", required=True)
    p.add_argument("--device", default="cpu", help="Layout device: cpu or gpu:0")
    p.add_argument("--pipeline-version", default="v1.8")
    p.add_argument("--use-layout-deform", action="store_true")
    p.add_argument("--worker-script", default=str(DEFAULT_PADDLE_VL_WORKER))
    p.add_argument("--worker-arg", action="append", default=[])
    p.add_argument("--pinned-file", default=str(DEFAULT_PINS))
    p.add_argument("--timeout", type=int, default=3600)
    p.set_defaults(func=cmd_run_paddleocr_vl)

    p = sub.add_parser("report", help="Evaluate raw run JSON files and write summary + report")
    p.add_argument("--corpus", default=str(DEFAULT_CORPUS_DIR))
    p.add_argument("--runs", nargs="+", required=True)
    p.add_argument("--out-dir", required=True)
    p.set_defaults(func=cmd_report)

    p = sub.add_parser(
        "release",
        help="Evaluate the running deployment's GPU worker image over the corpus; exit 1 if a score"
        " is worse than in the baseline",
    )
    p.add_argument("--out-dir", required=True)
    p.add_argument("--label", required=True, help="Names the runs, for example cpu for the devices used")
    p.add_argument("--passes", type=int, default=1, help="Passes after the first, which loads the models")
    p.add_argument("--baseline", default=str(DEFAULT_BASELINE))
    p.set_defaults(func=cmd_release)

    p = sub.add_parser("compare", help="Exit 1 if a score of a release is worse than in the baseline")
    p.add_argument("summary", help="The summary.json of the release")
    p.add_argument("--baseline", default=str(DEFAULT_BASELINE))
    p.set_defaults(func=cmd_compare)

    p = sub.add_parser("accept", help="Make the scores of a release the baseline, better or worse")
    p.add_argument("summary", help="The summary.json of the release")
    p.add_argument("--baseline", default=str(DEFAULT_BASELINE))
    p.set_defaults(func=cmd_accept)

    p = sub.add_parser("check-pdfs", help="Check the PDFs that a deployment makes of the corpus")
    p.add_argument("--dir", required=True, help="Holds canonical.json, searchable.pdf and reflowed.pdf")
    p.add_argument("--api", metavar="URL", help="Run the job on this deployment first, and fetch them")
    p.add_argument("--key-file", help="Holds the API key for --api")
    p.add_argument("--without-verapdf", action="store_true", help="Leave out the PDF/A-2b validation")
    p.add_argument("--tolerance", type=float, default=0.02, help="How much of a page's text may differ")
    p.set_defaults(func=cmd_check_pdfs)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "check-pdfs" and args.api and not args.key_file:
        parser.error("--api needs --key-file")
    if getattr(args, "prompt", None) is None and args.command == "run-openai-vlm":
        from .runners.openai_vlm import OVISOCR2_PROMPT

        args.prompt = OVISOCR2_PROMPT
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
