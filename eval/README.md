# OCRd evaluation harness

The [release evaluation](#release-evaluation), and the reproducible evidence of Phase 0 for choosing the primary OCR engine, optional fast path,
overlay engine, and VRAM/throughput budget. The decision record is
[`docs/adr/0002-phase-0-engine-overlay-choice.md`](../docs/adr/0002-phase-0-engine-overlay-choice.md).

## What is measured

- **Golden corpus**: 10 rendered/scan-degraded A4 pages (`corpus/`): printed
  French, English, and Arabic articles; a mixed French/Arabic/English page; a
  two-column reading-order trap; a bordered table; four LaTeX formulas; skewed
  French and Arabic scans; and a blank scanned page. Every page has logical
  Unicode ground truth, block reading order, anchors, table rows, and formula
  LaTeX in `corpus/ground_truth.json`; `corpus/manifest.json` pins SHA-256s.
- **Text**: CER and WER (micro-averaged; diacritics and Arabic logical Unicode
  are preserved; whitespace collapsed; tables/formulas excluded from body CER).
- **Reading order**: pairwise order accuracy over ground-truth block anchors.
- **Tables**: HTML/pipe table extraction, cell accuracy and exact-match rate.
- **Formulas**: LaTeX extraction, normalised exact match and similarity.
- **Arabic logical-Unicode fidelity**: presentation-form character count,
  reversed-word fraction, Arabic-only CER, token-order accuracy.
- **Bounding-box granularity**: engine-reported boxes plus PDF text-layer
  content-stream show-operator counts and PDFium char-box coverage/heights.
- **Throughput/concurrency**: wall time, pages/sec, mean/p95 per-page latency
  at configured concurrency levels, plus GPU VRAM samples from `nvidia-smi`.

## Release evaluation

**A loss of OCR quality blocks a release.** Before each one, evaluate the images that will be released, on a
machine with a GPU, with the deployment of `deploy/` running and its workers idle. CI cannot do this; it
only tests the comparison itself.

```bash
python -m venv ~/ocrd-eval-venv && ~/ocrd-eval-venv/bin/pip install -e eval
H=~/ocrd-eval-venv/bin
$H/ocrd-eval release --out-dir eval/results/release/0.1.0 --label cpu
$H/ocrd-eval check-pdfs --api http://127.0.0.1:8000 --key-file deploy/secrets/bootstrap_admin_key \
  --dir eval/.runs/pdfs
```

`release` runs the production adapter over the corpus, in a container of the `gpu-worker` service with
that service's settings, and beside its vLLM server. `COMPOSE_FILE` and `COMPOSE_PROJECT_NAME` apply. The
label names the devices of the layout and overlay models. It writes `report.md` and `summary.json`, and
samples the GPU's memory on the host, which includes that of other programs. It then compares the scores
of the primary engine and of the overlay with [`release-baseline.json`](release-baseline.json), in total and
for each language, and **exits with 1 if any is worse**:

- CER, WER, reading order and its coverage, table cells, formulas, and the CER, reversed words and token
  order of Arabic may be worse by 0.002 at most. `NOISE` in [`ocrd_eval/baseline.py`](ocrd_eval/baseline.py)
  has the differences between saved runs that this comes from.
- Text on a blank page and Arabic presentation forms may not increase at all.
- A missing page, score, run or baseline is a failure too.

`ocrd-eval compare SUMMARY` repeats the comparison without a GPU.

The present baseline comes from the runs of the adapter with both models on the CPU, the default, in
[`results/layout-device/raw/`](results/layout-device/raw/) (`adapter-cpu-cpu-*`). The runs with one or both
models on the GPU pass against it, so it serves for every choice of devices.

To accept a worse score, change the baseline: `ocrd-eval accept SUMMARY` writes the scores of that release
to `release-baseline.json`. Commit it by itself and say in the message which scores are worse and why, so
that a reviewer sees the decision. Nothing else changes the file, and there is no option to skip the
comparison. Do the same after an improvement; otherwise a later release could lose it unnoticed.

`check-pdfs` lets the deployment parse the corpus as one PDF, and checks the PDFs it makes: they open and
render, their syntax is valid (qpdf), the searchable one is PDF/A-2b (needs the `verapdf` command), Arabic is
neither reversed nor made of presentation forms, and the text is that of the canonical document in its
order. A mistake of the OCR therefore does not count against the PDFs. Of the reflowed PDF, 95% of the words
of each page have to be there in order, because a line that mixes Arabic and Latin can come out of a viewer in
another order. Every word of its tables has to be there, in any order, and every formula as LaTeX. It exits with 1 on any problem, and leaves the PDFs and `pdf-checks.json` in `--dir`.

## Pinned stack

See `pins.json`. The evaluation ran on an RTX 3060 Ti 8 GB (WSL2), which is
smaller than the 32 GB deployment target; the ADR extrapolates the vLLM
settings and records the measured numbers.

## Environment setup (Linux / WSL2 Ubuntu 24.04)

```bash
bash eval/scripts/setup_phase0_env.sh
```

This installs System Tesseract/OCRmyPDF/fonts, creates four virtualenvs
(`~/ocrd-eval-venv`, `~/ocrd-paddle-venv`, `~/ocrd-vllm19-venv`,
`~/ocrd-ovis-venv`), and downloads the pinned model checkpoints.

## Commands

Run from the repository root. Work directories can be on a local Linux
filesystem (`/tmp/...`) when benchmarking so Windows-mount I/O is not measured.

```bash
H=~/ocrd-eval-venv/bin

# 0. Verify the golden corpus hashes/anchors and the downloaded model weight pins.
$H/ocrd-eval verify-corpus --corpus eval/corpus
# After the first PaddleX model download (or after setup), check pins.json SHA-256s:
$H/ocrd-eval verify-pins --pins eval/pins.json

# 1. Overlay candidate A: OCRmyPDF + Tesseract fra+ara+eng.
$H/ocrd-eval run-ocrmypdf \
  --corpus eval/corpus \
  --out eval/results/phase0/raw/ocrmypdf_tesseract.run.json \
  --work-dir /tmp/ocrd-phase0/ocrmypdf_tesseract \
  --jobs 1,4

# 2. Overlay candidate B: PP-OCRv6 medium (+ PP-OCRv5 Arabic rec fallback).
$H/ocrd-eval run-ppocrv6-overlay \
  --corpus eval/corpus \
  --out eval/results/phase0/raw/ppocrv6_overlay.run.json \
  --work-dir /tmp/ocrd-phase0/ppocrv6_overlay \
  --paddle-python ~/ocrd-paddle-venv/bin/python \
  --device cpu

# 3. Primary engine: PaddleOCR-VL-1.8 + PP-DocLayoutV4 through vLLM 0.19.0.
#    Start the server in another terminal (or background it):
bash eval/scripts/serve_paddleocr_vl.sh
#    Then run the pipeline client (layout on CPU, VLM on the warm server):
$H/ocrd-eval run-paddleocr-vl \
  --corpus eval/corpus \
  --out eval/results/phase0/raw/paddleocr_vl.run.json \
  --work-dir /tmp/ocrd-phase0/paddleocr_vl \
  --paddle-python ~/ocrd-paddle-venv/bin/python \
  --server-url http://127.0.0.1:8118/v1 \
  --device cpu \
  --use-layout-deform
#    Stop the server, then start OvisOCR2 (separate vLLM pin) on port 8119:
bash eval/scripts/serve_ovisocr2.sh
#    Fast-path challenger: OvisOCR2 end-to-end Markdown via vLLM 0.22.1.
$H/ocrd-eval run-openai-vlm \
  --corpus eval/corpus \
  --out eval/results/phase0/raw/ovisocr2.run.json \
  --work-dir /tmp/ocrd-phase0/ovisocr2 \
  --server-url http://127.0.0.1:8119/v1 \
  --model-name OvisOCR2 \
  --engine ovisocr2 \
  --engine-version "OvisOCR2-0.8B-vLLM-0.22.1" \
  --concurrency 1,2,4

# 4. Evaluate raw runs and render the summary/report.
$H/ocrd-eval report \
  --corpus eval/corpus \
  --runs \
    eval/results/phase0/raw/paddleocr_vl.run.json \
    eval/results/phase0/raw/ovisocr2.run.json \
    eval/results/phase0/raw/ocrmypdf_tesseract.run.json \
    eval/results/phase0/raw/ppocrv6_overlay.run.json \
  --out-dir eval/results/phase0
```

Outputs: `eval/results/phase0/summary.json`, `eval/results/phase0/report.md`,
per-run evaluated JSON in `eval/results/phase0/evaluated/`, and raw page
outputs in the work directories.

## Follow-up experiments

See the [OCR experiment workflow](agents/engineering-workflow.md#run-an-ocr-experiment)
and the [two-column layout deformation trial](results/reading-order/layout-deformation.md).

### Layout and overlay on the CPU or the GPU

`run-paddleocr-vl` and `run-ppocrv6-overlay` take `--device gpu:0`, if `--paddle-python` has the CUDA
build of Paddle. `workers/adapter_devices_worker.py` instead runs the production adapter over the corpus,
on the devices that `OCRD_LAYOUT_DEVICE` and `OCRD_OVERLAY_DEVICE` name, and writes one run for the
primary text and one for the overlay. It needs `ocrd-v2[paddle]`, `eval/` on `PYTHONPATH`, and the vLLM
server at `OCRD_VLLM_URL`:

```bash
OCRD_LAYOUT_DEVICE=gpu:0 OCRD_OVERLAY_DEVICE=gpu:0 PYTHONPATH=eval \
  python eval/workers/adapter_devices_worker.py --corpus-dir eval/corpus --out-dir OUT --label gpu-gpu
$H/ocrd-eval report --corpus eval/corpus --runs OUT/gpu-gpu-*.run.json --out-dir OUT/report
```

`--passes 0` stops after the first pass, which is enough for the slow overlay on the CPU. The
[comparison of 2026-12-25](results/layout-device/rtx-5090.md) used all of this.

### Test subjects: Moroccan Official Bulletin scans

| Subject | Source | Pages | What to inspect |
|---|---|---:|---|
| `ar-01`–`ar-07` | [Arabic issue 1 (1913)](https://www.sgg.gov.ma/BO/bo_ar/1913/BO_1_ar.PDF) | 7 | Right-to-left column order, masthead, and dense text |
| `fr-01`–`fr-08` | [French issue 1 (1912)](https://www.sgg.gov.ma/BO/bo_fr/1912/bo_1_fr.pdf) | 8 | Left-to-right column order, mixed headings, and dense text |

Prepare all 15 pages with the eval environment. The script checks each PDF's
size, SHA-256, and page count before publishing 150 DPI page images:

```bash
H=~/ocrd-eval-venv/bin
subjects=eval/.runs/official-bulletins
"$H/python" eval/subjects/prepare_official_bulletins.py "$subjects"
```

With the [primary server](#server-flags) running, pass the prepared directory
to the existing runner. Use a separate output name and work directory for each
configuration under comparison:

```bash
"$H/ocrd-eval" run-paddleocr-vl --corpus "$subjects" \
  --out "$subjects/enabled.run.json" --work-dir "$subjects/enabled" \
  --paddle-python "$HOME/ocrd-paddle-venv/bin/python" \
  --server-url http://127.0.0.1:8118/v1 --device cpu --use-layout-deform
```

These image-only scans have no verified transcripts. Their `ground_truth.json`
is a page index for the runner. Compare OCR output and block order directly
against the scans; `ocrd-eval report` requires annotated ground truth to
produce meaningful accuracy scores. See the [bulletin experiment record](results/reading-order/official-bulletins.md)
for two manually checked column transitions.

## Server flags

`serve_paddleocr_vl.sh` defaults to `--gpu-memory-utilization 0.55
--max-num-seqs 8` on an 8 GB GPU and accepts `GPU_MEM_UTIL`, `MAX_NUM_SEQS`,
`MAX_NUM_BATCHED_TOKENS`, and `MAX_MODEL_LEN` overrides. For 32 GB, set
`GPU_MEM_UTIL=0.85`, `MAX_NUM_SEQS=32`, `MAX_MODEL_LEN=16384` (see ADR).
`serve_ovisocr2.sh` uses `--gdn-prefill-backend triton` per the OvisOCR2 model
card and also accepts `GPU_MEM_UTIL`, `MAX_NUM_SEQS`, `MAX_MODEL_LEN`.

## Notes from the Phase 0 run

- The PP overlay worker passes `enable_mkldnn=False` to PaddleOCR because
  PaddlePaddle 3.3.1's oneDNN path fails on this WSL host. That makes the CPU
  overlay slow (0.030 pages/s, about 34 s/page); re-benchmark on GPU / ONNX
  Runtime before production use, as recorded in ADR 0002.
- OvisOCR2 repeats until `max_tokens` on the blank page; the report scores
  blank false positives separately from corpus CER. The blank-page latency is
  visible per page in `report.md`.
- `serve_ovisocr2.sh` sets `VLLM_USE_FLASHINFER_SAMPLER=0` because the host has
  no `nvcc`/CUDA toolkit for FlashInfer sampling JIT.

## Harness tests

```bash
cd eval
~/ocrd-eval-venv/bin/python -m pytest
```

## Regenerating the corpus

```bash
~/ocrd-eval-venv/bin/python eval/corpus/build_corpus.py
```

Requires `weasyprint` and `matplotlib` (the `[corpus]` extra) plus the Amiri
and Liberation fonts from the setup script.
