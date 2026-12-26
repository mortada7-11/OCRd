# Moroccan Official Bulletin scans: layout deformation

This is a real-scan follow-up to the [two-column trial](layout-deformation.md).
The [Arabic issue 1 (1913)](https://www.sgg.gov.ma/BO/bo_ar/1913/BO_1_ar.PDF)
has seven pages; the [French issue 1 (1912)](https://www.sgg.gov.ma/BO/bo_fr/1912/bo_1_fr.pdf)
has eight. PDFium detected no embedded text on any page.

Prepare the pinned inputs and run both arms as described in the
[test subject instructions](../../README.md#test-subjects-moroccan-official-bulletin-scans).
Both arms use the same 150 DPI RGB page images and pinned primary engine;
only the crop-rectification flag changes. With no reference transcripts,
changes between OCR outputs measure disagreement rather than accuracy.

For a manual reading-order spot check, keep each page's running header outside the comparison:

- **`ar-04`:** The right column is read first; its lower heading `الفصل الثاني`
  precedes `الباب الثاني` in the left column.
- **`fr-06`:** The left column is read first; item `4° Les terres où le Maghzen…`
  at its foot precedes item `5° Les terres désertes et incultes…` at the top of the right column.

These checks cover two clear column transitions, not every block on either page.

## Result — 2026-12-21

**Keep layout deformation enabled.** Both settings processed all 15 pages.
The labeled bounding boxes and their sequence were identical on every page.
The OCR Markdown was identical on nine pages and differed on six.

| Subject | Identical Markdown | Changed Markdown |
|---|---:|---|
| Arabic | 4/7 | `ar-01`, `ar-03`, `ar-07` |
| French | 5/8 | `fr-01`, `fr-02`, `fr-08` |

- **`ar-03`:** With deformation disabled, one block ran into a long repetition
  of `وكل ما`. Whitespace-normalized page output grew from 2,112 to 11,252
  characters; page inference took 5.23 s enabled versus 16.35 s disabled.
  This was a single run per setting.
- **`ar-04`:** Both settings emitted the entire left body column before the
  right one. The OCR rendering of the left `الباب الثاني` heading appears
  before the rendering of the right `الفصل الثاني` heading. This reverses
  the source's column order.
- **`fr-06`:** Both settings emitted item 4 before item 5, matching the
  source's left-to-right column order.

Runs used an RTX 3060 Ti under Ubuntu 24.04/WSL2, with PaddleOCR and PaddleX
3.8.0, PaddlePaddle 3.3.1 and CPU layout, and vLLM 0.19.0. Pages were rendered
with pypdfium2 5.15.2. The arms ran sequentially, enabled first. These
observations support testing direction-aware reading order separately from
crop rectification; they do not establish corpus-wide accuracy or a speedup.
