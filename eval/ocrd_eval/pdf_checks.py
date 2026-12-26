"""Checks of the PDFs that a deployment makes of the corpus.

The text of a PDF is compared with the canonical document of the same job, so that a mistake of the
OCR does not count against the exporters. The scores against the ground truth are there to read.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import time
import urllib.request
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import pikepdf
import pypdfium2 as pdfium

from .metrics import PRESENTATION_FORMS, arabic_fidelity, evaluate_run, normalize_text, text_accuracy
from .pdf_overlay import extract_overlay_pdf

FILES = {
    "json": "canonical.json",
    "pdf_searchable": "searchable.pdf",
    "pdf_reflowed": "reflowed.pdf",
}
"""The outputs of the job, and where their artifacts are kept."""

_REFLOWED_WORDS = 0.95
"""How much of the text must be in the reflowed PDF in its order. Not all of it: a viewer can
return the words of a line that mixes Arabic and Latin in another order (README, "Reflowed PDF")."""
_JOB_SECONDS = 1800.0


def check_pdfs(
    directory: Path, ground_truth: dict[str, Any], *, verapdf: bool, tolerance: float
) -> dict[str, Any]:
    """What is wrong with the PDFs in ``directory``, under ``problems``, and their scores."""
    canonical = json.loads((directory / FILES["json"]).read_text(encoding="utf-8"))
    searchable, reflowed = directory / FILES["pdf_searchable"], directory / FILES["pdf_reflowed"]
    names = [page["page_id"] for page in ground_truth["pages"]]
    problems = []
    results: dict[str, Any] = {"pages": len(canonical["pages"]), "problems": problems}

    texts = _open(searchable, "searchable", problems)
    if texts is not None:
        if len(texts) != len(names) or len(canonical["pages"]) != len(names):
            problems.append(f"searchable: {len(texts)} pages, but the corpus has {len(names)}")
        else:
            for name, page, text in zip(names, canonical["pages"], texts):
                problems += [f"searchable, {name}: {p}" for p in _same_text(page, text, tolerance)]
            run = {"use_overlay_text": True, **extract_overlay_pdf(searchable, ground_truth)}
            scores = evaluate_run(ground_truth, run)["aggregate"]
            names_of_scores = ("cer", "wer", "reading_order", "arabic_logical_cer",
                               "arabic_reversed_word_fraction", "arabic_token_order_accuracy")
            results["searchable_scores"] = {name: scores[name] for name in names_of_scores}
    if verapdf:
        problems += _pdfa_problems(searchable)
    results["verapdf"] = verapdf

    texts = _open(reflowed, "reflowed", problems)
    if texts is not None:
        text = " ".join(texts)
        prose = [_prose(page) for page in canonical["pages"]]
        share = _words_in_order(" ".join(prose), text)
        results["reflowed_words_in_order"] = round(share, 4)
        if share < _REFLOWED_WORDS:
            problems.append(f"reflowed: only {share:.1%} of the words are there in their order")
        if reversed_words := arabic_fidelity(" ".join(prose), text)["reversed_words"]:
            problems.append(f"reflowed: {reversed_words} Arabic words are reversed")
        for number, (page, expected) in enumerate(zip(canonical["pages"], prose), start=1):
            name = names[number - 1] if number <= len(names) else f"page {number}"
            problems += [f"reflowed, {name}: {problem}" for problem in _lost(page, expected, text)]
    return results


def _prose(page: dict[str, Any]) -> str:
    blocks = _in_order(page["blocks"])
    return " ".join(b["text"] for b in blocks if b["type"] not in ("table", "formula", "figure"))


def _lost(page: dict[str, Any], prose: str, text: str) -> list[str]:
    """What of a page is not in the text of the reflowed PDF, which can put it on several pages."""
    problems = []
    if prose.strip() and (share := _words_in_order(prose, text)) < _REFLOWED_WORDS:
        problems.append(f"only {share:.1%} of the words are there in their order")
    found = Counter(normalize_text(text).split())
    for block in page["blocks"]:
        if block["type"] == "table":
            # In any order: a viewer returns the lines of cells that wrap in an order of its own.
            words = Counter(normalize_text(block["text"]).split())
            if missing := words - found:
                problems.append(f"{missing.total()} of {words.total()} words of a table are missing")
        elif block["type"] == "formula":
            if "".join(block["text"].split()) not in "".join(text.split()):
                problems.append(f"a formula is missing: {block['text']}")
    return problems


def _in_order(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(items, key=lambda item: item["reading_order"])


def _open(path: Path, name: str, problems: list[str]) -> list[str] | None:
    """The text of each page, or None if the file cannot be read. Renders every page too."""
    try:
        with pikepdf.open(path) as pdf:
            problems += [f"{name}: {problem}" for problem in pdf.check_pdf_syntax()]
        texts = []
        with pdfium.PdfDocument(path) as document:
            for number, page in enumerate(document, start=1):
                text = page.get_textpage().get_text_range()
                darkest, _ = page.render().to_pil().convert("L").getextrema()
                if text.strip() and darkest > 160:
                    problems.append(f"{name}, page {number}: nothing is visible where there is text")
                if found := len(PRESENTATION_FORMS.findall(text)):
                    problems.append(f"{name}, page {number}: {found} Arabic presentation forms")
                texts.append(text)
        return texts
    except (pikepdf.PdfError, pdfium.PdfiumError) as error:
        problems.append(f"{name}: cannot be read: {error}")
        return None


def _same_text(page: dict[str, Any], text: str, tolerance: float) -> list[str]:
    """How the text of a searchable page differs from the lines that it was made of."""
    lines = _in_order(page.get("text_lines") or page["blocks"])
    expected = " ".join(line["text"] for line in lines)
    if not expected.strip():
        return ["there is text on a page that has none"] if text.strip() else []
    problems = []
    if (cer := text_accuracy(expected, text)["cer"]) > tolerance:
        problems.append(f"{cer:.1%} of the text differs from the canonical document")
    if reversed_words := arabic_fidelity(expected, text)["reversed_words"]:
        problems.append(f"{reversed_words} Arabic words are reversed")
    return problems


def _words_in_order(expected: str, text: str) -> float:
    words = normalize_text(expected).split()
    matcher = SequenceMatcher(None, words, normalize_text(text).split(), autojunk=False)
    return sum(match.size for match in matcher.get_matching_blocks()) / max(1, len(words))


def _pdfa_problems(path: Path) -> list[str]:
    command = shutil.which("verapdf")
    if command is None:
        return ["veraPDF is not installed, so PDF/A-2b was not checked (see --without-verapdf)"]
    result = subprocess.run(
        [command, "--flavour", "2b", "--format", "text", str(path)],
        capture_output=True, text=True, check=False,
    )
    if result.returncode == 0 and result.stdout.startswith("PASS"):
        return []
    return [f"searchable: not PDF/A-2b: {(result.stdout + result.stderr).strip()[:500]}"]


def fetch_artifacts(api: str, key: str, document: Path, directory: Path) -> None:
    """Runs a job on ``document`` that asks for PDF/A, and stores its artifacts in ``directory``."""

    def call(method: str, path: str, body: bytes | dict[str, Any] | None = None) -> bytes:
        headers = {"Authorization": f"Bearer {key}"}
        if isinstance(body, dict):
            headers["Content-Type"] = "application/json"
            body = json.dumps(body).encode()
        request = urllib.request.Request(api.rstrip("/") + path, data=body, headers=headers, method=method)
        with urllib.request.urlopen(request, timeout=120) as reply:
            return reply.read()

    content = document.read_bytes()
    declared = {
        # A new name each time: otherwise the service may answer with the files of an earlier job.
        "filename": f"release-{time.time_ns()}.pdf",
        "size_bytes": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
    }
    upload = json.loads(call("POST", "/v1/uploads", declared))["id"]
    call("PUT", f"/v1/uploads/{upload}/content", content)
    source = json.loads(call("POST", f"/v1/uploads/{upload}/finalize"))["id"]
    request = {"source_id": source, "outputs": list(FILES), "pdfa": True}
    job = json.loads(call("POST", "/v1/jobs", request))
    deadline = time.monotonic() + _JOB_SECONDS
    while job["finished_at"] is None:
        if time.monotonic() > deadline:
            raise TimeoutError(f"job {job['id']} is still {job['status']}")
        time.sleep(1)
        job = json.loads(call("GET", f"/v1/jobs/{job['id']}"))
    if job["status"] != "completed":
        raise RuntimeError(f"job {job['id']} is {job['status']}: {job['error']}")
    directory.mkdir(parents=True, exist_ok=True)
    for item in json.loads(call("GET", f"/v1/jobs/{job['id']}/artifacts"))["artifacts"]:
        content = call("GET", f"/v1/jobs/{job['id']}/artifacts/{item['id']}/content")
        if hashlib.sha256(content).hexdigest() != item["sha256"]:
            raise RuntimeError(f"the {item['kind']} artifact does not match its SHA-256")
        if item["kind"] in FILES:
            (directory / FILES[item["kind"]]).write_bytes(content)
    call("DELETE", f"/v1/jobs/{job['id']}")
