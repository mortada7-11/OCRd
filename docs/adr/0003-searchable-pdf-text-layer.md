# 0003: Searchable PDF text layer: canonical overlay lines and PDFium-ordered glyphs

- Status: Accepted
- Date: 2026-12-20
- Refines: ADR 0002 decision 3 (glyph order only)
- Related: ADR 0002 (overlay engine choice), ticket `04-searchable-pdf-exporter.md`

The searchable PDF reads only the canonical document and page images, so the overlay engine's line boxes (PP-OCRv6, ADR 0002) are part of the canonical document: optional `Page.text_lines` (text, `bbox`, `reading_order`, language, confidence, `block_id`) plus document `overlay_engine` metadata, which is required exactly when some page has text lines so every line has recorded provenance; schema 1.1.0 (1.0.0 is still accepted). They arrive through the existing engine port (`EnginePageResult.text_lines`), not a second port, so the production adapter composes PaddleOCR-VL and PP-OCRv6. Pages without lines fall back to block text stacked in block boxes.

A PDF text layer stores glyphs, and each extractor uses its own heuristic to recover logical order from them. They disagree on mixed Arabic/Latin lines, so no single glyph order works everywhere. We chose PDFium (Chrome/Edge, pypdfium2, the Phase 0 harness) as the reference extractor. `bidi.text_layer_order` is the exact inverse of PDFium's per-line rule (`CPDF_TextPage::CloseTempLine`), applied per visual row because PDFium joins same-baseline text objects before applying it. For single-direction lines this is Unicode-bidi visual order, so pdf.js (Firefox) also extracts plain French, English and Arabic lines correctly, provided it keeps each line as one text item. On the 15-line mixed fixture pdf.js gets 7 exact (manual check with pdfjs-dist, not CI). Mixed Arabic/Latin lines, brackets in Arabic text and a line-final haraka fail there, and pypdf additionally reverses digit runs inside Arabic lines. OCRmyPDF's Arabic text layer is unreadable in pdf.js altogether.

The spec's rule "never apply Arabic reshaping/BiDi to stored or rendered logical text" still holds for everything a reader sees: the canonical document, TXT, Markdown, and the page raster. The reordering applies only to the invisible glyphs, whose ToUnicode values remain logical, unshaped characters, and it exists solely so extraction returns the logical text. That is what ADR 0002 already allowed with visual order.

## Considered options

- **Unicode-bidi visual order (ADR 0002 decision 3: "places RTL glyphs in visual order (as Tesseract does)"):** pdf.js-friendly, but PDFium reverses the word order of a multi-word Arabic run inside a French line (`OBJ : <Arabic phrase>`), which is common in our transmit messages.
- **`/ActualText` spans:** PDFium re-reverses the actual text and pdf.js ignores it.
- **One text object per word:** PDFium reorders objects by x-position anyway, so this changes nothing.

## Consequences

- Tests assert extraction through pypdfium2. A PDFium change to its line rule shows up as test failures, not silent regressions.
- Rows are decided by the exporter, never left to PDFium's heuristics. Lines join a row only if they overlap vertically by half the smaller height and PDFium's order for the row (by x, reversed for a right-to-left row) is their `reading_order`. Every other pair of consecutive rows gets vertically disjoint glyph bands (allowing for PDFium's text-object box reaching about 1.5% past the em box) with baselines more than half the larger font size apart, so PDFium ends the line between them and keeps content order. Glyph bands start as the central 80% of each line box and shrink only where neighbours require it.
- Horizontal stretch fills each line box up to 200%. The space glyph is half width (250 units) so that a stretched space stays under 0.6 em: pdf.js splits a line into word items at wider spaces and then leaves Arabic words in visual order.
- PDFium takes the writing direction of a single-glyph text object from its page-level guess. On a page with no ordinary text lines that guess can be wrong, and single-character lines may then be misplaced.
- In a row mixing directions, glyphs are split across the row's boxes in PDFium's order, so a box can show glyphs belonging to its neighbour. Extraction is exact, but selection highlights in such rows can be offset between the row's boxes.
