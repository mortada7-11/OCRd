from ocrd_eval.corpus import load_ground_truth
from ocrd_eval.metrics import evaluate_run
from ocrd_eval.report import build_summary, render_markdown


def test_evaluate_run_and_report_render_end_to_end():
    gt = load_ground_truth()
    pages = []
    for page in gt["pages"]:
        markdown = page["text"]
        if page.get("formulas"):
            markdown = markdown + "\n\n" + "\n\n".join(
                f"$${f['latex']}$$" for f in page["formulas"]
            )
        if page.get("tables"):
            rows = page["tables"][0]["rows"]
            html = "<table>" + "".join(
                "<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in rows
            ) + "</table>"
            markdown = markdown + "\n\n" + html
        pages.append(
            {
                "page_id": page["page_id"],
                "markdown": markdown,
                "bbox_granularity": "block",
                "bbox_count": 3,
            }
        )
    raw = {
        "engine": "fake_engine",
        "engine_version": "0.0",
        "pages": pages,
        "throughput": [
            {"concurrency": 1, "pages_per_sec": 2.0, "wall_s": 5.0, "mean_latency_s": 0.5}
        ],
        "vram": {"peak_mib": 1000, "total_mib": 8192},
    }
    evaluated = evaluate_run(gt, raw)
    assert evaluated["aggregate"]["cer"] == 0.0
    assert evaluated["aggregate"]["table_cell_accuracy"] == 1.0
    assert evaluated["aggregate"]["formula_exact_match_rate"] == 1.0
    summary = build_summary(gt, [evaluated])
    markdown = render_markdown(summary)
    assert "Engine comparison" in markdown
    assert "fake_engine" in markdown
    assert "2.00@1" in markdown
