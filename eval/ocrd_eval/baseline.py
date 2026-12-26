"""The scores that a release must not fall below, kept in ``eval/release-baseline.json``.

Whatever is missing counts as a loss: nothing shows that it is as good as before.
"""

from __future__ import annotations

from typing import Any

LAYERS = ("primary", "overlay")
"""The two runs of a release: what the primary engine read, and the lines of the overlay."""

NOISE = 0.002
"""By how much a rate may be worse. The runs saved in ``eval/results/`` that differ only in the device or
the machine gave the same scores to the last digit, but for the overlay alone: 0.0004 in its CER
(0.0802 on the CPU, 0.0806 on the GPU), 0.0011 in its Arabic logical CER and 0.0012 in its CER on the
Arabic pages. One wrong table cell or formula costs far more than this."""

_LOWER_IS_BETTER = {
    "cer": NOISE,
    "wer": NOISE,
    "arabic_logical_cer": NOISE,
    "arabic_reversed_word_fraction": NOISE,
    "arabic_presentation_form_chars": 0,
    "blank_false_positive_pages": 0,
    "blank_output_chars_total": 0,
}
_HIGHER_IS_BETTER = {
    "reading_order": NOISE,
    "reading_order_coverage": NOISE,
    "table_cell_accuracy": NOISE,
    "formula_similarity": NOISE,
    "formula_exact_match_rate": NOISE,
    "arabic_token_order_accuracy": NOISE,
}
_BY_LANGUAGE = {
    "cer", "wer", "reading_order", "table_cell_accuracy", "formula_similarity", "arabic_logical_cer"
}  # fmt: skip


def as_baseline(summary: dict[str, Any]) -> dict[str, Any]:
    """The scores of a release's ``summary.json`` that later ones are compared with."""
    layers = {}
    for layer, run in _by_layer(summary).items():
        aggregate = run["aggregate"]
        layers[layer] = {
            "engine_version": run.get("engine_version"),
            "scores": {name: aggregate.get(name) for name in (*_LOWER_IS_BETTER, *_HIGHER_IS_BETTER)},
            "by_language": {
                language: {name: scores.get(name) for name in sorted(_BY_LANGUAGE)}
                for language, scores in aggregate["by_language"].items()
            },
        }
    return {"corpus_version": summary.get("corpus_version"), "layers": layers}


def losses(summary: dict[str, Any], baseline: dict[str, Any]) -> list[str]:
    """Why a release is worse than the baseline, or cannot be compared with it; empty if it is neither."""
    if summary.get("corpus_version") != baseline["corpus_version"]:
        return [f"the corpus is {summary.get('corpus_version')}, not {baseline['corpus_version']}"]
    runs = _by_layer(summary)
    found = []
    for layer in LAYERS:
        if layer not in runs or layer not in baseline["layers"]:
            missing = "release" if layer not in runs else "baseline"
            found.append(f"{layer}: the {missing} has no such run")
            continue
        now, before = runs[layer]["aggregate"], baseline["layers"][layer]
        found += [f"{layer}: no result for {page}" for page in now["missing_pages"]]
        found += [f"{layer}: {loss}" for loss in _worse(now, before["scores"])]
        for language in sorted(set(now["by_language"]) | set(before["by_language"])):
            scores = now["by_language"].get(language, {})
            known = before["by_language"].get(language, dict.fromkeys(_BY_LANGUAGE))
            found += [f"{layer}: {language}: {loss}" for loss in _worse(scores, known)]
    return found


def _by_layer(summary: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Runs are named for the devices that they used and for their layer, for example cpu-primary."""
    runs = {}
    for run in summary["runs"]:
        layer = str(run["engine"]).rpartition("-")[2]
        if layer in LAYERS:
            if layer in runs:
                raise ValueError(f"The summary has two runs of the {layer}; compare one release at a time.")
            runs[layer] = run
    return runs


def _worse(now: dict[str, Any], before: dict[str, Any]) -> list[str]:
    found = []
    for name, old in before.items():
        new = now.get(name)
        if name in now and old is None and new is None:
            continue  # for example the Arabic CER of the English pages
        if old is None or new is None:
            found.append(f"{name} is {_shown(new)}, was {_shown(old)}")
            continue
        lower = name in _LOWER_IS_BETTER
        loss = new - old if lower else old - new
        allowed = _LOWER_IS_BETTER[name] if lower else _HIGHER_IS_BETTER[name]
        if not loss <= allowed + 1e-9:  # so that NaN is a loss
            found.append(f"{name} is {_shown(new)}, was {_shown(old)}")
    return found


def _shown(score: float | None) -> str:
    return "missing" if score is None else f"{score:.4f}".rstrip("0").rstrip(".") or "0"
