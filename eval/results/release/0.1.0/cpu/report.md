# OCR engine and overlay evaluation report

Corpus: `OCRd-V2 Phase 0 printed French/Arabic/English golden corpus` (v1.0.0, 10 pages).

## Engine comparison

| Engine | Version | CER | WER | Reading order | Table cell acc | Formula exact | Formula sim. | Arabic logical CER | Arabic presentation chars | Arabic reversed glyphs | Arabic token order | BBox granularity | Blank false positive | Pages/s @ concurrency | VRAM peak |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|---|---|
| cpu-primary | paddleocr-vl v1.8-b419badba62ce4aa | 0.060 | 0.074 | 0.989 (1.00) | 1.000 | 1.000 | 1.000 | 0.000 | 0 | 0.000 | 1.000 | block:10 | 0 (0 chars) | 0.08@1 | 21450 / 32607 MiB |
| cpu-overlay | paddleocr-vl v1.8-b419badba62ce4aa | 0.080 | 0.189 | 1.000 (0.76) | 0.000 | 0.000 | 0.000 | 0.191 | 0 | 0.000 | 0.976 | line:10 | 0 (0 chars) | 0.08@1 | 21450 / 32607 MiB |

Notes: CER/WER are micro-averaged over non-blank pages. For overlay runs, text is extracted from the searchable PDF; table/formula structure is not expected from a text layer (structure is scored on the primary engine) and formula pages are excluded from overlay text CER/WER. BBox granularity is the engine-reported or PDF-observed text box level. Blank pages are reported separately so a hallucinated blank does not inflate CER. VRAM peak is total GPU usage sampled via nvidia-smi and includes the host baseline; CPU-only candidates report no GPU use.

## Overlay candidates

Overlay candidates are compared on searchable text fidelity and PDF text-layer bounding-box granularity; table and formula structure comes from the primary engine.

| Overlay candidate | Version | Text CER (excl. formula) | Text WER | Arabic logical CER | Presentation-form chars | Reversed glyph frac. | Token order | PDF bbox granularity | Show ops/word | Median char height pt | Char box coverage | Pages/s @ workers | VRAM peak |
|---|---|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|---|---|

## Accuracy by language

| Engine | Lang | Pages | CER | WER | Reading order | Table cell acc | Formula sim. | Arabic logical CER |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| cpu-primary | ara | 3 | 0.000 | 0.000 | 1.000 | — | — | 0.000 |
| cpu-primary | eng | 4 | 0.113 | 0.143 | 0.976 | — | 1.000 | 0.000 |
| cpu-primary | fra | 5 | 0.101 | 0.122 | 0.981 | 1.000 | — | 0.000 |
| cpu-primary | und | 1 | — | — | — | — | — | — |
| cpu-overlay | ara | 3 | 0.136 | 0.356 | 1.000 | — | — | 0.191 |
| cpu-overlay | eng | 4 | 0.035 | 0.094 | 1.000 | — | 0.000 | 0.033 |
| cpu-overlay | fra | 5 | 0.036 | 0.067 | 1.000 | 0.000 | — | 0.033 |
| cpu-overlay | und | 1 | — | — | — | — | — | — |

## Throughput and VRAM

| Engine | Concurrency | Label | Wall s | Pages/s | Mean latency s | P95 latency s | VRAM peak MiB |
|---|---:|---|---:|---:|---:|---:|---:|
| cpu-primary | 1 | adapter, 1 warm passes | 131.61 | 0.076 | 13.161 | — | 21450 |
| cpu-overlay | 1 | adapter, 1 warm passes | 131.61 | 0.076 | 13.161 | — | 21450 |

## Per-page detail

### cpu-primary

| Page | CER | WER | Reading order | Table cell | Formula sim. | Arabic logical CER | Arabic forms | Reversed glyphs | Arabic token order | BBox granularity | BBox count | Latency s |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|
| 01-french-article | 0.000 | 0.000 | 1.00 | — | — | — | 0 | — | — | block | 0 | 14.80 |
| 02-english-article | 0.000 | 0.000 | 1.00 | — | — | — | 0 | — | — | block | 0 | 15.71 |
| 03-arabic-article | 0.000 | 0.000 | 1.00 | — | — | 0.000 | 0 | 0.000 | 1.000 | block | 0 | 13.16 |
| 04-mixed-languages | 0.000 | 0.000 | 1.00 | — | — | 0.000 | 0 | 0.000 | 1.000 | block | 0 | 16.13 |
| 05-two-column | 0.372 | 0.444 | 0.90 | — | — | — | 0 | — | — | block | 0 | 14.64 |
| 06-table | 0.000 | 0.000 | 1.00 | 1.00 | — | — | 0 | — | — | block | 0 | 16.47 |
| 07-formulas | 0.000 | 0.000 | 1.00 | — | 1.00 | — | 0 | — | — | block | 0 | 15.81 |
| 08-skewed-french | 0.000 | 0.000 | 1.00 | — | — | — | 0 | — | — | block | 0 | 13.34 |
| 09-skewed-arabic | 0.000 | 0.000 | 1.00 | — | — | 0.000 | 0 | 0.000 | 1.000 | block | 0 | 11.28 |
| 10-blank | 0.000 | 0.000 | 1.00 | — | — | — | 0 | — | — | block | 0 | 0.26 |

### cpu-overlay

| Page | CER | WER | Reading order | Table cell | Formula sim. | Arabic logical CER | Arabic forms | Reversed glyphs | Arabic token order | BBox granularity | BBox count | Latency s |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|
| 01-french-article | 0.000 | 0.000 | 1.00 | — | — | — | 0 | — | — | line | 0 | 14.80 |
| 02-english-article | 0.000 | 0.000 | 1.00 | — | — | — | 0 | — | — | line | 0 | 15.71 |
| 03-arabic-article | 0.175 | 0.491 | 1.00 | — | — | 0.167 | 0 | 0.000 | 0.929 | line | 0 | 13.16 |
| 04-mixed-languages | 0.008 | 0.047 | 1.00 | — | — | 0.033 | 0 | 0.000 | 1.000 | line | 0 | 16.13 |
| 05-two-column | 0.000 | 0.000 | 1.00 | — | — | — | 0 | — | — | line | 0 | 14.64 |
| 06-table | 0.225 | 0.348 | 1.00 | 0.00 | — | — | 0 | — | — | line | 0 | 16.47 |
| 07-formulas | 0.247 | 0.643 | 1.00 | — | 0.00 | — | 0 | — | — | line | 0 | 15.81 |
| 08-skewed-french | 0.000 | 0.000 | 1.00 | — | — | — | 0 | — | — | line | 0 | 13.34 |
| 09-skewed-arabic | 0.382 | 0.815 | 1.00 | — | — | 0.373 | 0 | 0.000 | 1.000 | line | 0 | 11.28 |
| 10-blank | 0.000 | 0.000 | 1.00 | — | — | — | 0 | — | — | line | 0 | 0.26 |

