"""The commands that check a release: `release`, `compare`, `accept` and `check-pdfs`."""

import copy
import io
import json
import re

import pytest
from pypdf import PdfReader, PdfWriter

from ocrd_eval import pdf_checks, release
from ocrd_eval.cli import main
from ocrd_eval.corpus import load_ground_truth


def perfect_run(**fields):
    """A run that read every page as it is, with the blank page left empty."""
    pages = []
    for page in load_ground_truth()["pages"]:
        text = page["text"]
        for formula in page["formulas"]:
            text += f"\n\n$${formula['latex']}$$"
        for table in page["tables"]:
            rows = ("".join(f"<td>{cell}</td>" for cell in row) for row in table["rows"])
            text += "\n\n<table>" + "".join(f"<tr>{row}</tr>" for row in rows) + "</table>"
        pages.append({"page_id": page["page_id"], "markdown": text, "bbox_granularity": "block"})
    return {"engine_version": "1", "pages": pages, "throughput": [], **fields}


def with_page(run, page_id, change):
    run = copy.deepcopy(run)
    page = next(page for page in run["pages"] if page["page_id"] == page_id)
    page["markdown"] = change(page["markdown"])
    return run


@pytest.fixture
def summary(tmp_path):
    """Makes the summary of a release from the runs of its two layers."""

    def make(primary=None, overlay=None):
        runs = {"cpu-primary": primary or perfect_run(), "cpu-overlay": overlay or perfect_run()}
        paths = []
        for name, run in runs.items():
            paths.append(tmp_path / f"{name}.run.json")
            paths[-1].write_text(json.dumps(run | {"engine": name}), encoding="utf-8")
        out = tmp_path / "report"
        assert main(["report", "--runs", *map(str, paths), "--out-dir", str(out)]) == 0
        return out / "summary.json"

    return make


@pytest.fixture
def baseline(tmp_path, summary):
    path = tmp_path / "baseline.json"
    assert main(["accept", str(summary()), "--baseline", str(path)]) == 0
    return path


@pytest.fixture
def compare(baseline, summary, capsys):
    """Compares a release with the stored baseline: the exit code, and what is printed."""

    def run(**layers):
        capsys.readouterr()
        code = main(["compare", str(summary(**layers)), "--baseline", str(baseline)])
        return code, capsys.readouterr().out

    return run


def test_a_release_as_good_as_the_baseline_passes(compare):
    assert compare()[0] == 0


WORSE = [
    ("01-french-article", lambda text: text[: len(text) // 2], "cer"),
    ("01-french-article", lambda text: text[: len(text) // 2], "wer"),
    ("05-two-column", lambda text: " ".join(reversed(text.split(". "))), "reading_order"),
    ("03-arabic-article", lambda text: " ".join(w[::-1] for w in text.split()), "arabic_reversed"),
    ("03-arabic-article", lambda text: text.replace("ا", ""), "arabic_logical_cer"),
    ("06-table", lambda text: text.replace("1250", "7"), "table_cell_accuracy"),
    ("07-formulas", lambda text: text.replace("$$", "", 2), "formula"),
    ("10-blank", lambda text: "x", "blank_output_chars_total"),
]


@pytest.mark.parametrize("layer", ["primary", "overlay"])
@pytest.mark.parametrize(("page", "change", "named"), WORSE)
def test_a_worse_score_of_either_layer_blocks_the_release(compare, layer, page, change, named):
    code, printed = compare(**{layer: with_page(perfect_run(), page, change)})

    assert code == 1
    assert re.search(rf"^worse: {layer}: .*{named}", printed, re.MULTILINE)


def test_a_loss_in_one_language_counts_although_the_total_hides_it(compare):
    """Two characters of 2,970 are within the noise of the total, but not of the Arabic pages."""
    code, printed = compare(primary=with_page(perfect_run(), "09-skewed-arabic", lambda t: t[:-2]))

    assert code == 1
    assert "primary: ara: cer" in printed and "primary: cer" not in printed


def edited(path, change):
    content = json.loads(path.read_text(encoding="utf-8"))
    change(content)
    path.write_text(json.dumps(content), encoding="utf-8")
    return path


def test_what_two_good_runs_differ_by_is_not_a_loss(tmp_path, summary, baseline):
    """The overlay on the CPU and on the GPU, in the runs saved in eval/results/layout-device/raw/."""

    def scores(cer, arabic_logical_cer, arabic_pages_cer):
        def change(content):
            overlay = content["runs"][1]["aggregate"]
            overlay.update(cer=cer, arabic_logical_cer=arabic_logical_cer)
            overlay["by_language"]["ara"].update(cer=arabic_pages_cer, arabic_logical_cer=arabic_logical_cer)

        return change

    cpu = edited(summary(), scores(0.08017, 0.19127, 0.13620))
    assert main(["accept", str(cpu), "--baseline", str(baseline)]) == 0
    gpu = edited(summary(), scores(0.08055, 0.19238, 0.13742))
    assert main(["compare", str(gpu), "--baseline", str(baseline)]) == 0
    # What the adapter's overlay scored is another matter.
    adapter = edited(summary(), scores(0.09544, 0.19238, 0.13742))
    assert main(["compare", str(adapter), "--baseline", str(baseline)]) == 1


@pytest.mark.parametrize("page_id", ["01-french-article", "10-blank"])
def test_a_missing_page_blocks_the_release(compare, page_id):
    run = perfect_run()
    run["pages"] = [page for page in run["pages"] if page["page_id"] != page_id]

    code, printed = compare(primary=run)

    assert code == 1
    assert f"no result for {page_id}" in printed


@pytest.mark.parametrize(
    "change",
    [
        lambda summary: summary["runs"].pop(),  # the overlay was not run
        lambda summary: summary["runs"][0]["aggregate"].pop("cer"),
        lambda summary: summary["runs"][0]["aggregate"].update(wer=None),
        lambda summary: summary["runs"][0]["aggregate"].update(wer=float("nan")),
        lambda summary: summary["runs"][0]["aggregate"]["by_language"].pop("ara"),
        lambda summary: summary.update(corpus_version="other"),
    ],
)
def test_what_is_missing_or_cannot_be_compared_blocks_the_release(baseline, summary, change):
    path = edited(summary(), change)

    assert main(["compare", str(path), "--baseline", str(baseline)]) == 1


def test_without_a_baseline_nothing_can_be_released(tmp_path, summary):
    assert main(["compare", str(summary()), "--baseline", str(tmp_path / "none.json")]) == 1


def test_a_worse_release_passes_only_after_the_baseline_was_changed(baseline, compare, summary):
    worse = with_page(perfect_run(), "01-french-article", lambda text: text[:-40])
    before = baseline.read_text(encoding="utf-8")

    assert compare(primary=worse)[0] == 1
    assert baseline.read_text(encoding="utf-8") == before
    assert main(["accept", str(summary(primary=worse)), "--baseline", str(baseline)]) == 0
    assert baseline.read_text(encoding="utf-8") != before
    assert compare(primary=worse)[0] == 0


def test_an_incomplete_release_cannot_become_the_baseline(baseline, summary):
    before = baseline.read_text(encoding="utf-8")
    path = edited(summary(), lambda summary: summary["runs"].pop())

    assert main(["accept", str(path), "--baseline", str(baseline)]) == 1
    assert baseline.read_text(encoding="utf-8") == before


# --- release: the adapter in the image of the deployment ---


def adapter_that_writes(run, commands):
    """Stands in for Docker: takes the command, and writes the run files that the worker would write."""

    def start(command, directory):
        commands.append((command, directory))
        mounted = next(part for part in command if part.endswith(":/out"))
        label = command[command.index("--label") + 1]
        for layer in ("primary", "overlay"):
            target = f"{mounted.removesuffix(':/out')}/{label}-{layer}.run.json"
            with open(target, "w", encoding="utf-8") as file:
                json.dump(run | {"engine": f"{label}-{layer}"}, file)

    return start


def test_a_release_run_uses_the_deployments_worker_and_writes_the_report(
    tmp_path, monkeypatch, baseline
):
    commands = []
    no_gpu_in_the_container = {"peak_mib": None, "gpu_name": None}
    start = adapter_that_writes(perfect_run(vram=no_gpu_in_the_container), commands)
    monkeypatch.setattr(release, "start", start)
    monkeypatch.setattr("ocrd_eval.vram.query_used_mib", lambda: 21000)
    monkeypatch.setattr(
        "ocrd_eval.vram.query_gpu_info", lambda: {"gpu": {"name": "GPU", "total_mib": 32607, "used_mib": 9000}}
    )

    out = tmp_path / "out"
    assert main(["release", "--out-dir", str(out), "--label", "cpu", "--baseline", str(baseline)]) == 0

    [(command, directory)] = commands
    assert command[:3] == ["docker", "compose", "run"] and "gpu-worker" in command
    assert directory.name == "deploy" and (directory / "compose.yaml").exists()
    text = (out / "report.md").read_text(encoding="utf-8")
    assert "cpu-primary" in text and "cpu-overlay" in text
    # The container has no GPU of its own, so the memory is what the host saw while it ran.
    assert "21000 / 32607 MiB" in text


def test_a_release_can_be_evaluated_again_into_the_same_directory(tmp_path, monkeypatch, baseline):
    """On Linux the container's user cannot overwrite the run files that the host has written."""
    write = adapter_that_writes(perfect_run(vram={"peak_mib": None}), [])
    raw = tmp_path / "out" / "raw"

    def start(command, directory):
        if left := [path.name for path in raw.glob("*.run.json")]:
            raise PermissionError(left)
        write(command, directory)

    monkeypatch.setattr(release, "start", start)
    monkeypatch.setattr("ocrd_eval.vram.query_used_mib", lambda: 21000)
    command = ["release", "--out-dir", str(raw.parent), "--label", "cpu", "--baseline", str(baseline)]

    assert [main(command), main(command)] == [0, 0]


def test_a_worse_release_run_fails_by_default(tmp_path, monkeypatch, baseline):
    worse = with_page(perfect_run(), "01-french-article", lambda text: "")
    monkeypatch.setattr(release, "start", adapter_that_writes(worse, []))
    out = tmp_path / "out"

    assert main(["release", "--out-dir", str(out), "--label", "cpu", "--baseline", str(baseline)]) == 1
    assert (out / "report.md").exists()


# --- check-pdfs ---


@pytest.fixture(scope="module")
def exported(tmp_path_factory):
    """The artifacts of a job that read the corpus as it is, from the product's own exporters."""
    ocrd_v2 = pytest.importorskip("ocrd_v2")
    from PIL import Image

    pages, images = [], []
    for index, page in enumerate(load_ground_truth()["pages"]):
        tables, formulas = iter(page["tables"]), iter(page["formulas"])
        blocks = []
        for block in page["blocks"]:
            read = {"type": "paragraph", "text": block["text"]}
            if block["type"] == "table":
                rows = next(tables)["rows"]
                cells = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in rows)
                text = "\n".join("\t".join(row) for row in rows)
                read = {"type": "table", "text": text, "html": f"<table>{cells}</table>"}
            elif block["type"] == "formula":
                latex = next(formulas)["latex"]
                read = {"type": "formula", "text": latex, "latex": latex}
            kept = {name: block[name] for name in ("id", "reading_order", "bbox")}
            blocks.append(kept | read)
        lines = [
            {"text": " ".join(b["text"].split()), "bbox": b["bbox"], "reading_order": b["reading_order"]}
            for b in blocks
        ]
        pages.append(
            {
                "index": index,
                "width": page["width"],
                "height": page["height"],
                "blocks": blocks,
                "text_lines": lines,
            }
        )
        buffer = io.BytesIO()
        shade = 255 if page["blank"] else 120
        Image.new("L", (page["width"], page["height"]), shade).save(buffer, format="PNG")
        images.append(
            ocrd_v2.NormalizedPage(
                index=index, width=page["width"], height=page["height"], image_bytes=buffer.getvalue()
            )
        )
    engine = {"name": "perfect", "model": "m", "pipeline_version": "1"}
    document = ocrd_v2.validate_canonical_document(
        {
            "schema_version": ocrd_v2.SCHEMA_VERSION,
            "document_id": "doc_corpus",
            "source": {"sha256": "c" * 64, "mime": "application/pdf", "name": "c.pdf", "size_bytes": 1},
            "page_count": len(pages),
            "languages": ["fra", "ara", "eng"],
            "engine": engine,
            "overlay_engine": engine,
            "pages": pages,
        }
    )
    return {
        "json": ocrd_v2.canonical_to_json(document).encode(),
        "pdf_searchable": ocrd_v2.canonical_to_searchable_pdf(document, page_images=images, pdfa=True),
        "pdf_reflowed": ocrd_v2.canonical_to_reflowed_pdf(document),
    }


@pytest.fixture
def check(tmp_path, exported):
    """Checks the job's artifacts, with some of them replaced; returns the exit code and the results."""

    def run(*arguments, **replaced):
        for kind, content in (exported | replaced).items():
            (tmp_path / pdf_checks.FILES[kind]).write_bytes(content)
        code = main(["check-pdfs", "--dir", str(tmp_path), *(arguments or ["--without-verapdf"])])
        return code, json.loads((tmp_path / "pdf-checks.json").read_text(encoding="utf-8"))

    return run


def test_the_pdfs_of_the_exporters_pass(check):
    code, results = check()

    assert (code, results["problems"]) == (0, [])
    assert results["searchable_scores"]["arabic_reversed_word_fraction"] == 0
    assert results["pages"] == 10


def test_a_searchable_pdf_with_reversed_text_does_not_pass(check, exported):
    canonical = json.loads(exported["json"])
    for page in canonical["pages"]:
        for line in page["text_lines"]:
            line["text"] = line["text"][::-1]

    code, results = check(json=json.dumps(canonical).encode())

    assert code == 1
    assert any("03-arabic-article" in problem for problem in results["problems"])


def test_a_searchable_pdf_with_its_pages_out_of_order_does_not_pass(check, exported):
    writer = PdfWriter()
    for page in reversed(PdfReader(io.BytesIO(exported["pdf_searchable"])).pages):
        writer.add_page(page)
    shuffled = io.BytesIO()
    writer.write(shuffled)

    assert check(pdf_searchable=shuffled.getvalue())[0] == 1


def test_a_reflowed_pdf_that_lost_text_does_not_pass(check, exported):
    writer = PdfWriter()
    for page in PdfReader(io.BytesIO(exported["pdf_reflowed"])).pages[1:]:
        writer.add_page(page)
    shorter = io.BytesIO()
    writer.write(shorter)

    code, results = check(pdf_reflowed=shorter.getvalue())

    assert code == 1
    assert any("reflowed" in problem for problem in results["problems"])


def reflowed_from(exported, change):
    """The reflowed PDF of the document after ``change`` to its blocks; False leaves a block out."""
    ocrd_v2 = pytest.importorskip("ocrd_v2")
    document = json.loads(exported["json"])
    for page in document["pages"]:
        page["blocks"] = [block for block in page["blocks"] if change(block) is not False]
    return ocrd_v2.canonical_to_reflowed_pdf(document)


def empty_cells(block):
    if block["type"] == "table":
        block["html"] = re.sub("<td>.*?</td>", "<td></td>", block["html"])


def lose_a_row(block):
    if block["type"] == "table":
        block["html"] = re.sub("<tr><td>Sud.*?</tr>", "", block["html"])


def lose_a_formula(block):
    return "frac{-b" not in block["text"]


def reverse_letters(block):
    if "الترجمة" in block["text"]:  # the Arabic paragraph of 04-mixed-languages
        block["text"] = " ".join(word[::-1] for word in block["text"].split())


def reverse_words(block):
    if "الترجمة" in block["text"]:
        block["text"] = " ".join(reversed(block["text"].split()))


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        (empty_cells, "06-table.*table"),
        (lose_a_row, "06-table.*table"),
        (lose_a_formula, "07-formulas.*formula"),
        (reverse_letters, "Arabic words are reversed"),
        (reverse_words, "04-mixed-languages.*order"),
    ],
)
def test_a_reflowed_pdf_that_lost_or_reversed_a_part_does_not_pass(check, exported, change, problem):
    code, results = check(pdf_reflowed=reflowed_from(exported, change))

    assert code == 1
    assert any(re.search(f"^reflowed.*{problem}", found) for found in results["problems"])


def test_a_damaged_pdf_does_not_pass(check, exported):
    code, results = check(pdf_reflowed=exported["pdf_reflowed"][:-600])

    assert code == 1
    assert any("reflowed" in problem for problem in results["problems"])


def test_verapdf_is_only_left_out_on_request(check, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)

    code, results = check("--tolerance=0.02")

    assert code == 1
    assert any("veraPDF" in problem for problem in results["problems"])
