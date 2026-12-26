# Phase 0 OCR Engine and Overlay Evaluation Report

Corpus: `OCRd-V2 Phase 0 printed French/Arabic/English golden corpus` (v1.0.0, 10 pages).

## Engine comparison

| Engine | Version | CER | WER | Reading order | Table cell acc | Formula exact | Formula sim. | Arabic logical CER | Arabic presentation chars | Arabic reversed glyphs | Arabic token order | BBox granularity | Blank false positive | Pages/s @ concurrency | VRAM peak |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|---|---|
| paddleocr_vl | PaddleOCR 3.8.0 / PaddleX 3.8.0 / PaddlePaddle 3.3.1 / PaddleOCR-VL-1.8 + PP-DocLayoutV4 / vLLM 0.19.0 | 0.060 | 0.074 | 0.989 (1.00) | 1.000 | 1.000 | 1.000 | 0.000 | 0 | 0.000 | 1.000 | block:10 | 0 (0 chars) | 0.20@1 | 7012 / 8192 MiB |
| ovisocr2 | OvisOCR2-0.8B-vLLM-0.22.1 | 0.056 | 0.115 | 0.993 (0.85) | 1.000 | 1.000 | 1.000 | 0.157 | 0 | 0.000 | 0.996 | none:10 | 1 (67030 chars) | 0.09@1, 0.10@2, 0.10@4 | 6379 / 8192 MiB |
| ocrmypdf_tesseract | OCRmyPDF 15.2.0+dfsg1 / Tesseract tesseract 5.3.4 | 0.125 | 0.182 | 1.000 (0.81) | 0.000 | 0.000 | 0.000 | 0.279 | 0 | 0.000 | 0.866 | word:8, char:1, none:1 | 0 (0 chars) | 0.73@1, 1.93@4 | CPU (no GPU) |
| ppocrv6_overlay | PaddleOCR 3.8.0 / PaddleX 3.8.0 / PaddlePaddle 3.3.1 (PP-OCRv6 medium + PP-OCRv5 Arabic rec) | 0.080 | 0.189 | 1.000 (0.76) | 0.000 | 0.000 | 0.000 | 0.191 | 0 | 0.000 | 0.976 | line:9, none:1 | 0 (0 chars) | 0.03@1 | CPU (no GPU) |

Notes: CER/WER are micro-averaged over non-blank pages. For overlay runs, text is extracted from the searchable PDF; table/formula structure is not expected from a text layer (structure is scored on the primary engine) and formula pages are excluded from overlay text CER/WER. BBox granularity is the engine-reported or PDF-observed text box level. Blank pages are reported separately so a hallucinated blank does not inflate CER. VRAM peak is total GPU usage sampled via nvidia-smi and includes the host baseline; CPU-only candidates report no GPU use.

## Overlay candidates

Overlay candidates are compared on searchable text fidelity and PDF text-layer bounding-box granularity; table and formula structure comes from the primary engine.

| Overlay candidate | Version | Text CER (excl. formula) | Text WER | Arabic logical CER | Presentation-form chars | Reversed glyph frac. | Token order | PDF bbox granularity | Show ops/word | Median char height pt | Char box coverage | Pages/s @ workers | VRAM peak |
|---|---|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|---|---|
| ocrmypdf_tesseract | OCRmyPDF 15.2.0+dfsg1 / Tesseract tesseract 5.3.4 | 0.116 | 0.155 | 0.279 | 0 | 0.000 | 0.866 | word:8, char:1, none:1 | 1.05 | 13.0 | 0.90 | 0.73@1, 1.93@4 | CPU (no GPU) |
| ppocrv6_overlay | PaddleOCR 3.8.0 / PaddleX 3.8.0 / PaddlePaddle 3.3.1 (PP-OCRv6 medium + PP-OCRv5 Arabic rec) | 0.068 | 0.159 | 0.191 | 0 | 0.000 | 0.976 | line:9, none:1 | 0.18 | 10.6 | 0.90 | 0.03@1 | CPU (no GPU) |

## Accuracy by language

| Engine | Lang | Pages | CER | WER | Reading order | Table cell acc | Formula sim. | Arabic logical CER |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| paddleocr_vl | ara | 3 | 0.000 | 0.000 | 1.000 | — | — | 0.000 |
| paddleocr_vl | eng | 4 | 0.113 | 0.143 | 0.976 | — | 1.000 | 0.000 |
| paddleocr_vl | fra | 5 | 0.101 | 0.122 | 0.981 | 1.000 | — | 0.000 |
| paddleocr_vl | und | 1 | — | — | — | — | — | — |
| ovisocr2 | ara | 3 | 0.113 | 0.274 | 1.000 | — | — | 0.157 |
| ovisocr2 | eng | 4 | 0.040 | 0.058 | 0.988 | — | 1.000 | 0.083 |
| ovisocr2 | fra | 5 | 0.036 | 0.049 | 0.990 | 1.000 | — | 0.083 |
| ovisocr2 | und | 1 | — | — | — | — | — | — |
| ocrmypdf_tesseract | ara | 3 | 0.185 | 0.260 | 1.000 | — | — | 0.279 |
| ocrmypdf_tesseract | eng | 4 | 0.033 | 0.080 | 1.000 | — | 0.000 | 0.017 |
| ocrmypdf_tesseract | fra | 5 | 0.083 | 0.102 | 1.000 | 0.000 | — | 0.017 |
| ocrmypdf_tesseract | und | 1 | — | — | — | — | — | — |
| ppocrv6_overlay | ara | 3 | 0.136 | 0.356 | 1.000 | — | — | 0.191 |
| ppocrv6_overlay | eng | 4 | 0.035 | 0.094 | 1.000 | — | 0.000 | 0.033 |
| ppocrv6_overlay | fra | 5 | 0.036 | 0.067 | 1.000 | 0.000 | — | 0.033 |
| ppocrv6_overlay | und | 1 | — | — | — | — | — | — |

## Throughput and VRAM

| Engine | Concurrency | Label | Wall s | Pages/s | Mean latency s | P95 latency s | VRAM peak MiB |
|---|---:|---|---:|---:|---:|---:|---:|
| paddleocr_vl | 1 | sequential page pipeline | 48.95 | 0.204 | 4.271 | 7.346 | 7012 |
| ovisocr2 | 1 | http requests in flight | 115.42 | 0.087 | 11.542 | 106.072 | 6379 |
| ovisocr2 | 2 | http requests in flight | 102.60 | 0.097 | 10.858 | 96.887 | 6379 |
| ovisocr2 | 4 | http requests in flight | 97.01 | 0.103 | 11.037 | 93.174 | 6379 |
| ocrmypdf_tesseract | 1 | ocrmypdf -j workers | 13.74 | 0.728 | 1.374 | — | — |
| ocrmypdf_tesseract | 4 | ocrmypdf -j workers | 5.19 | 1.926 | 0.519 | — | — |
| ppocrv6_overlay | 1 | sequential pages (pipeline) | 336.72 | 0.030 | 33.672 | — | — |

## Per-page detail

### paddleocr_vl

| Page | CER | WER | Reading order | Table cell | Formula sim. | Arabic logical CER | Arabic forms | Reversed glyphs | Arabic token order | BBox granularity | BBox count | Latency s |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|
| 01-french-article | 0.000 | 0.000 | 1.00 | — | — | — | 0 | — | — | block | 3 | 7.35 |
| 02-english-article | 0.000 | 0.000 | 1.00 | — | — | — | 0 | — | — | block | 3 | 3.81 |
| 03-arabic-article | 0.000 | 0.000 | 1.00 | — | — | 0.000 | 0 | 0.000 | 1.000 | block | 3 | 4.04 |
| 04-mixed-languages | 0.000 | 0.000 | 1.00 | — | — | 0.000 | 0 | 0.000 | 1.000 | block | 5 | 3.12 |
| 05-two-column | 0.372 | 0.444 | 0.90 | — | — | — | 0 | — | — | block | 7 | 4.57 |
| 06-table | 0.000 | 0.000 | 1.00 | 1.00 | — | — | 0 | — | — | block | 4 | 6.55 |
| 07-formulas | 0.000 | 0.000 | 1.00 | — | 1.00 | — | 0 | — | — | block | 8 | 3.63 |
| 08-skewed-french | 0.000 | 0.000 | 1.00 | — | — | — | 0 | — | — | block | 3 | 3.09 |
| 09-skewed-arabic | 0.000 | 0.000 | 1.00 | — | — | 0.000 | 0 | 0.000 | 1.000 | block | 3 | 3.17 |
| 10-blank | 0.000 | 0.000 | 1.00 | — | — | — | 0 | — | — | block | 1 | 3.37 |

### ovisocr2

| Page | CER | WER | Reading order | Table cell | Formula sim. | Arabic logical CER | Arabic forms | Reversed glyphs | Arabic token order | BBox granularity | BBox count | Latency s |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|
| 01-french-article | 0.000 | 0.000 | 1.00 | — | — | — | 0 | — | — | none | 0 | 1.02 |
| 02-english-article | 0.000 | 0.000 | 1.00 | — | — | — | 0 | — | — | none | 0 | 0.65 |
| 03-arabic-article | 0.199 | 0.491 | 1.00 | — | — | 0.197 | 0 | 0.000 | 0.989 | none | 0 | 1.60 |
| 04-mixed-languages | 0.014 | 0.047 | 1.00 | — | — | 0.083 | 0 | 0.000 | 1.000 | none | 0 | 0.99 |
| 05-two-column | 0.121 | 0.139 | 0.95 | — | — | — | 0 | — | — | none | 0 | 0.68 |
| 06-table | 0.000 | 0.000 | 1.00 | 1.00 | — | — | 0 | — | — | none | 0 | 1.82 |
| 07-formulas | 0.000 | 0.000 | 1.00 | — | 1.00 | — | 0 | — | — | none | 0 | 1.56 |
| 08-skewed-french | 0.000 | 0.000 | 1.00 | — | — | — | 0 | — | — | none | 0 | 0.49 |
| 09-skewed-arabic | 0.188 | 0.370 | 1.00 | — | — | 0.190 | 0 | 0.000 | 1.000 | none | 0 | 0.53 |
| 10-blank | 1.000 | 1.000 | 1.00 | — | — | — | 0 | — | — | none | 0 | 106.07 |

### ocrmypdf_tesseract

| Page | CER | WER | Reading order | Table cell | Formula sim. | Arabic logical CER | Arabic forms | Reversed glyphs | Arabic token order | BBox granularity | BBox count | Latency s |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|
| 01-french-article | 0.000 | 0.000 | 1.00 | — | — | — | 0 | — | — | word | 61 | — |
| 02-english-article | 0.000 | 0.000 | 1.00 | — | — | — | 0 | — | — | word | 60 | — |
| 03-arabic-article | 0.159 | 0.273 | 1.00 | — | — | 0.157 | 0 | 0.000 | 0.999 | word | 56 | — |
| 04-mixed-languages | 0.003 | 0.016 | 1.00 | — | — | 0.017 | 0 | 0.000 | 1.000 | word | 64 | — |
| 05-two-column | 0.000 | 0.000 | 1.00 | — | — | — | 0 | — | — | word | 72 | — |
| 06-table | 0.000 | 0.043 | 1.00 | 0.00 | — | — | 0 | — | — | word | 45 | — |
| 07-formulas | 0.242 | 0.607 | 1.00 | — | 0.00 | — | 0 | — | — | char | 45 | — |
| 08-skewed-french | 0.624 | 0.619 | 1.00 | — | — | — | 0 | — | — | word | 43 | — |
| 09-skewed-arabic | 0.708 | 0.815 | 1.00 | — | — | 0.662 | 0 | 0.000 | 0.600 | word | 23 | — |
| 10-blank | 0.000 | 0.000 | 1.00 | — | — | — | 0 | — | — | none | 0 | — |

### ppocrv6_overlay

| Page | CER | WER | Reading order | Table cell | Formula sim. | Arabic logical CER | Arabic forms | Reversed glyphs | Arabic token order | BBox granularity | BBox count | Latency s |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|
| 01-french-article | 0.000 | 0.000 | 1.00 | — | — | — | 0 | — | — | line | 5 | 34.77 |
| 02-english-article | 0.000 | 0.000 | 1.00 | — | — | — | 0 | — | — | line | 6 | 35.34 |
| 03-arabic-article | 0.175 | 0.491 | 1.00 | — | — | 0.167 | 0 | 0.000 | 0.929 | line | 6 | 30.57 |
| 04-mixed-languages | 0.008 | 0.047 | 1.00 | — | — | 0.033 | 0 | 0.000 | 1.000 | line | 6 | 34.98 |
| 05-two-column | 0.000 | 0.000 | 1.00 | — | — | — | 0 | — | — | line | 13 | 36.68 |
| 06-table | 0.225 | 0.348 | 1.00 | 0.00 | — | — | 0 | — | — | line | 18 | 37.54 |
| 07-formulas | 0.247 | 0.643 | 1.00 | — | 0.00 | — | 0 | — | — | line | 12 | 36.12 |
| 08-skewed-french | 0.000 | 0.000 | 1.00 | — | — | — | 0 | — | — | line | 4 | 30.47 |
| 09-skewed-arabic | 0.382 | 0.815 | 1.00 | — | — | 0.373 | 0 | 0.000 | 1.000 | line | 3 | 28.20 |
| 10-blank | 0.000 | 0.000 | 1.00 | — | — | — | 0 | — | — | none | 0 | 24.70 |

