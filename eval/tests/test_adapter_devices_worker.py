import importlib.util
import itertools
import json
import sys
from pathlib import Path

import pytest

ocrd_v2 = pytest.importorskip("ocrd_v2")
from ocrd_v2.canonical import EngineMetadata, TextLine  # noqa: E402
from ocrd_v2.engine_port import EnginePageResult, EngineResult  # noqa: E402

from ocrd_eval.corpus import DEFAULT_CORPUS_DIR, load_ground_truth  # noqa: E402
from ocrd_eval.metrics import evaluate_run  # noqa: E402

WORKER = Path(__file__).resolve().parents[1] / "workers" / "adapter_devices_worker.py"


class PerfectOverlay:
    """Reads the pages of the corpus in turn, and finds every printed word, also those in tables."""

    def __init__(self, pages):
        self._pages = itertools.cycle(pages)

    def parse(self, request):
        text = next(self._pages)["overlay_text"]
        line = TextLine(text=text, bbox=[1.0, 1.0, 100.0, 20.0], reading_order=0) if text else None
        engine = EngineMetadata(name="perfect", model="perfect", pipeline_version="1")
        return EngineResult(
            engine=engine,
            overlay_engine=engine,
            pages=[EnginePageResult(index=0, text_lines=[line] if line else [])],
        )


@pytest.fixture
def run_worker(tmp_path, monkeypatch):
    """Runs the worker over the corpus with an engine that finds every word; returns the overlay's run."""
    spec = importlib.util.spec_from_file_location("adapter_devices_worker", WORKER)
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    engine = PerfectOverlay(load_ground_truth()["pages"])
    monkeypatch.setattr(ocrd_v2.PaddleOCREngine, "from_env", lambda: engine)

    def run(passes):
        monkeypatch.setattr(sys, "argv", [
            str(WORKER), "--corpus-dir", str(DEFAULT_CORPUS_DIR), "--out-dir", str(tmp_path),
            "--label", "test", "--passes", str(passes),
        ])
        worker.main()
        return json.loads((tmp_path / "test-overlay.run.json").read_text(encoding="utf-8"))

    return run


def test_an_overlay_that_reads_every_word_has_no_errors(run_worker):
    assert evaluate_run(load_ground_truth(), run_worker(passes=1))["aggregate"]["cer"] == 0.0


def test_one_pass_is_enough_and_says_that_it_loaded_the_models(run_worker):
    run = run_worker(passes=0)

    assert len(run["pages"]) == 10
    assert run["throughput"][0]["label"] == "adapter, first pass with loading"
