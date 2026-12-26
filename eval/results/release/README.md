# Evaluations of releases

One directory for each version, with one evaluation for each choice of devices. [The guide](../../README.md#release-evaluation) says how they are made. Every score is compared with [`release-baseline.json`](../../release-baseline.json), and a loss blocks the release.

## 0.1.0

Measured on 2026-12-25 with the images of commit `dbe703d`, on an RTX 5090 that other GPU programs also used. **Nothing is worse than in the baseline**, on either image.

| | Default image, layout and overlay on the CPU ([report](0.1.0/cpu/report.md)) | CUDA image, both on the GPU ([report](0.1.0/cuda/report.md)) |
|---|---|---|
| Primary text: CER / WER | 0.060 / 0.074 | 0.060 / 0.074 |
| CER for Arabic / English / French | 0.000 / 0.113 / 0.101 | 0.000 / 0.113 / 0.101 |
| Reading order | 0.989 | 0.989 |
| Table cells, formulas | All right | All right |
| Overlay: CER / WER | 0.080 / 0.189 | 0.081 / 0.189 |
| Time for a page, after the first pass | 13.2 s | 1.04 s |
| Peak of the GPU's memory, all programs together | 21,450 MiB; vLLM's share was 0.3 | 20,745 MiB; vLLM's share was 0.135 |
| PDFs of this deployment (`pdf-checks.json`) | No problem, valid PDF/A-2b | No problem, valid PDF/A-2b |
| `tests_gpu/`, in the same image | 11 passed | 11 passed |

- The errors of the primary text are all on page 05, where two columns are mixed up (CER 0.372, reading order 0.90). [ADR 0002](../../../docs/adr/0002-phase-0-engine-overlay-choice.md) knows this limit. English and French share that page.
- The GPU changes one letter of the overlay, as [before](../layout-device/rtx-5090.md).
- The overlay is weak on Arabic: CER 0.191. It is the text layer of searchable PDFs; the primary text of the same pages has no error.
- The times are by the containers' clock, which ran about 6 % slower than that of Windows on this machine.
- `pdf-checks.json` scores the searchable PDF of the whole corpus as one document, whose pages are read at 150 dpi, so its scores differ a little from those of the overlay above.

**Not shown:** other documents than these ten printed pages, handwriting, and a card with 8 GB.
