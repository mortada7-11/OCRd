# Two-column reading order: layout deformation

## Hypothesis and acceptance

[ADR 0002](../../../docs/adr/0002-phase-0-engine-overlay-choice.md) records partial interleaving of the French and English columns on `05-two-column`. PaddleOCR-VL can rectify block crops before text recognition. Turning that off tests whether rectification contributes to the observed failure or the problem persists with the default crop path.

Use the pinned primary engine with CPU layout on the ten-page v1.0.0 golden corpus. Compare the ADR baseline (`--use-layout-deform`) with the same run without that flag. A candidate is worth further study if `05-two-column` improves in both character error rate and pairwise reading-order accuracy, with no loss of anchor coverage and no regressions in Arabic logical text, table or formula fidelity, or blank-page handling. Record latency for both runs. Any improvement needs validation on separate, annotated multi-column pages and repeated latency measurements before a default changes.

## Result — 2026-12-21

**Keep layout deformation enabled.** The baseline reproduced the archived Phase 0 Markdown on all ten pages. Disabling deformation produced identical Markdown on all ten pages and identical ordered bounding boxes on `05-two-column`. Both arms put the right-column heading and first paragraph before the last left-column paragraph.

The corpus and model weights passed pin verification. Both arms ran sequentially on the same RTX 3060 Ti (8 GB) under Ubuntu 24.04/WSL2 with PaddleOCR and PaddleX 3.8.0, PaddlePaddle 3.3.1, and vLLM 0.19.0.

| Metric | Enabled (baseline) | Disabled (candidate) |
|---|---:|---:|
| Two-column character error rate | 37.20% | 37.20% |
| Two-column reading-order accuracy | 19/21 pairs | 19/21 pairs |
| Two-column anchor coverage | 7/7 | 7/7 |
| Corpus character error rate | 6.05% | 6.05% |
| Arabic logical character error rate | 0% | 0% |
| Table cell accuracy / formula exact match | 100% / 100% | 100% / 100% |
| Blank pages with false positives | 0 | 0 |
| Two-column page latency | 3.39 s | 3.35 s |
| Mean / p95 page latency | 3.72 s / 7.08 s | 3.41 s / 3.85 s |

The quality gate failed, so the candidate did not advance to held-out pages. Each arm ran once, in baseline-then-candidate order; the latency difference is descriptive and does not establish a speedup. This experiment used the Phase 0 worker, not the production adapter. The observed block geometry supports testing a column-aware ordering rule next, with separate multi-column pages to check that it generalizes.

## Reproduction

Use the [pinned evaluation environments](../../README.md#environment-setup-linux--wsl2-ubuntu-2404). From the repository root, verify the inputs and start the server in one terminal:

```bash
H=~/ocrd-eval-venv/bin
$H/ocrd-eval verify-corpus --corpus eval/corpus
$H/ocrd-eval verify-pins --pins eval/pins.json
GPU_MEM_UTIL=0.55 MAX_NUM_SEQS=8 MAX_NUM_BATCHED_TOKENS=16384 MAX_MODEL_LEN=16384 \
  bash eval/scripts/serve_paddleocr_vl.sh
```

After the server is ready, run both arms from another terminal against the same server. Write separate reports because both runs identify themselves as `paddleocr_vl`.

```bash
H=~/ocrd-eval-venv/bin
mkdir -p "$HOME/.cache"
work=$(mktemp -d "$HOME/.cache/ocrd-reading-order-XXXXXX")
run() {
  local arm=$1
  shift
  "$H/ocrd-eval" run-paddleocr-vl --corpus eval/corpus \
    --out "$work/$arm.run.json" --work-dir "$work/$arm" \
    --paddle-python "$HOME/ocrd-paddle-venv/bin/python" \
    --server-url http://127.0.0.1:8118/v1 --device cpu "$@"
  "$H/ocrd-eval" report --corpus eval/corpus \
    --runs "$work/$arm.run.json" --out-dir "$work/$arm-report"
}
run baseline --use-layout-deform
run candidate
```
