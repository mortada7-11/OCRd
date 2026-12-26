"""Quality metrics for the OCRd Phase 0 evaluation.

All text handling keeps logical Unicode. Arabic is never reshaped or
BiDi-reordered: presentation forms in predictions are treated as errors.
"""

from __future__ import annotations

import html
import re
import unicodedata
from html.parser import HTMLParser
from typing import Any, Iterable

PRESENTATION_FORMS = re.compile(r"[\uFB50-\uFDFF\uFE70-\uFEFF]")
_ARABIC_TOKEN = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]+")
_COMBINING = re.compile(r"[\u0300-\u036f]")
_PIPE_SEPARATOR_RE = re.compile(r"^\s*\|?(\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")


# ---------------------------------------------------------------------------
# Normalisation and edit distance
# ---------------------------------------------------------------------------


def normalize_text(text: str) -> str:
    """NFC-normalise, map Unicode spaces to ASCII space, collapse whitespace."""
    text = unicodedata.normalize("NFC", text or "")
    text = text.replace("\u00a0", " ").replace("\u202f", " ").replace("\u2007", " ")
    return re.sub(r"\s+", " ", text).strip()


def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text)
    return "".join(ch for ch in decomposed if not _COMBINING.match(ch))


def levenshtein(a: str, b: str) -> int:
    """Unicode-aware Levenshtein edit distance."""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    if len(a) < len(b):
        a, b = b, a
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            current.append(
                min(
                    previous[j] + 1,  # deletion
                    current[j - 1] + 1,  # insertion
                    previous[j - 1] + cost,  # substitution
                )
            )
        previous = current
    return previous[-1]


def _rate(ref: str, hyp: str, *, unit: str) -> dict[str, float | int]:
    if unit == "char":
        ref_units = len(re.sub(r"\s+", "", ref))
        hyp_units = len(re.sub(r"\s+", "", hyp))
        distance = levenshtein(re.sub(r"\s+", "", ref), re.sub(r"\s+", "", hyp))
    else:
        ref_tokens = ref.split()
        hyp_tokens = hyp.split()
        ref_units = len(ref_tokens)
        hyp_units = len(hyp_tokens)
        distance = levenshtein(ref_tokens, hyp_tokens)
    if ref_units == 0:
        rate = 0.0 if hyp_units == 0 else 1.0
    else:
        rate = distance / ref_units
    return {
        "rate": rate,
        "distance": distance,
        "ref_units": ref_units,
        "hyp_units": hyp_units,
    }


def text_accuracy(ref_text: str, hyp_text: str) -> dict[str, float | int]:
    """Character and word error rates against normalised logical text."""
    ref = normalize_text(ref_text)
    hyp = normalize_text(hyp_text)
    char = _rate(ref, hyp, unit="char")
    word = _rate(ref, hyp, unit="word")
    return {
        "cer": float(char["rate"]),
        "wer": float(word["rate"]),
        "ref_chars": int(char["ref_units"]),
        "hyp_chars": int(char["hyp_units"]),
        "char_edits": int(char["distance"]),
        "ref_words": int(word["ref_units"]),
        "hyp_words": int(word["hyp_units"]),
        "word_edits": int(word["distance"]),
    }


# ---------------------------------------------------------------------------
# Markdown cleanup
# ---------------------------------------------------------------------------

_FORMULA_RE = re.compile(
    r"\$\$(.+?)\$\$"
    r"|\\\[(.+?)\\\]"
    r"|\\\((.+?)\\\)"
    r"|\\begin\{(equation\*?|align\*?)\}(.+?)\\end\{\4\}"
    r"|(?<![\\$])\$(?!\$)([^$\n]+?)\$(?!\$)",
    re.DOTALL,
)
_HTML_TABLE_RE = re.compile(r"<table\b.*?</table>", re.IGNORECASE | re.DOTALL)
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b.*?</\1>", re.IGNORECASE | re.DOTALL)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_PIPE_TABLE_LINE_RE = re.compile(r"^\s*\|.*\|\s*$")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+", re.MULTILINE)
_BLOCKQUOTE_RE = re.compile(r"^\s{0,3}>\s?", re.MULTILINE)
_LIST_RE = re.compile(r"^\s{0,3}(?:[-*+]|\d+[.)])\s+", re.MULTILINE)
_EMPHASIS_RE = re.compile(r"(\*\*|__|`|~~)")


def strip_markdown_markup(markdown: str) -> str:
    """Remove markup while preserving text order (including tables/math text)."""
    text = _SCRIPT_STYLE_RE.sub(" ", markdown or "")
    text = _HTML_COMMENT_RE.sub(" ", text)
    text = _IMAGE_RE.sub(" ", text)
    text = _LINK_RE.sub(r"\1", text)
    text = _HTML_TAG_RE.sub(" ", text)
    text = html.unescape(text)
    text = _HEADING_RE.sub("", text)
    text = _BLOCKQUOTE_RE.sub("", text)
    text = _LIST_RE.sub("", text)
    text = _EMPHASIS_RE.sub("", text)
    # Collapse markdown table rules but keep cell text.
    text = re.sub(r"^\s*\|?(\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$", " ", text, flags=re.MULTILINE)
    text = text.replace("|", " ")
    return normalize_text(text)


def plain_text_from_markdown(markdown: str) -> str:
    """Plain body text used for CER/WER.

    HTML tables, Markdown pipe tables, and formulas are removed because they
    are scored by the dedicated table and formula metrics.
    """
    text = _SCRIPT_STYLE_RE.sub(" ", markdown or "")
    text = _HTML_COMMENT_RE.sub(" ", text)
    text = _HTML_TABLE_RE.sub(" ", text)
    text = _FORMULA_RE.sub(" ", text)
    # Remove pipe-table blocks.
    kept_lines = []
    for line in text.splitlines():
        if _PIPE_TABLE_LINE_RE.match(line) or _PIPE_SEPARATOR_RE.match(line):
            continue
        kept_lines.append(line)
    return strip_markdown_markup("\n".join(kept_lines))


# ---------------------------------------------------------------------------
# Reading order
# ---------------------------------------------------------------------------

def _pairwise_order(positions: list[int]) -> tuple[int, int, int]:
    """Return (pairs, in_order_pairs, inverted_pairs) for a position sequence."""
    pairs = 0
    correct = 0
    for i in range(len(positions)):
        for j in range(i + 1, len(positions)):
            pairs += 1
            if positions[i] < positions[j]:
                correct += 1
    return pairs, correct, pairs - correct


def _anchor_match_text(text: str) -> str:
    return normalize_text(unicodedata.normalize("NFC", text or "")).casefold()


def _find_anchor(haystack: str, haystack_no_accents: str, anchor: str) -> int:
    needle = _anchor_match_text(anchor)
    if not needle:
        return -1
    pos = haystack.find(needle)
    if pos >= 0:
        return pos
    needle_plain = _strip_accents(needle)
    pos = haystack_no_accents.find(needle_plain)
    if pos >= 0:
        # Position in the accent-stripped string is close enough for ordering.
        return pos
    return -1


def reading_order_metrics(blocks: list[dict[str, Any]], text: str) -> dict[str, Any]:
    """Pairwise ordering accuracy over ground-truth blocks with anchors."""
    ordered = sorted(
        (b for b in blocks if b.get("anchor")),
        key=lambda b: b.get("reading_order", 0),
    )
    haystack = _anchor_match_text(text)
    haystack_plain = _strip_accents(haystack)
    positions: list[int] = []
    found_ids: list[str] = []
    missing_ids: list[str] = []
    for block in ordered:
        pos = _find_anchor(haystack, haystack_plain, str(block["anchor"]))
        if pos >= 0:
            positions.append(pos)
            found_ids.append(str(block.get("id", block["anchor"])))
        else:
            missing_ids.append(str(block.get("id", block["anchor"])))
    pairs, correct, _ = _pairwise_order(positions)
    score = 1.0 if pairs == 0 else correct / pairs
    coverage = 1.0 if not ordered else len(positions) / len(ordered)
    return {
        "score": score,
        "coverage": coverage,
        "pairs": pairs,
        "correct_pairs": correct,
        "found": found_ids,
        "missing": missing_ids,
    }


# ---------------------------------------------------------------------------
# Tables
# ---------------------------------------------------------------------------


class _TableHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        self._depth = 0
        self._rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None
        self._colspan: list[int] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr = dict(attrs)
        if tag == "table":
            self._depth += 1
            if self._depth == 1:
                self._rows = []
        elif self._depth == 1 and tag == "tr":
            self._row = []
        elif self._depth == 1 and tag in ("td", "th") and self._row is not None:
            self._cell = []
            try:
                span = max(1, int(attr.get("colspan") or 1))
            except (TypeError, ValueError):
                span = 1
            self._colspan.append(span)
        elif self._cell is not None and tag in ("br", "p", "div", "li"):
            self._cell.append(" ")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "table":
            if self._depth == 1 and self._rows:
                self.tables.append(self._rows)
                self._rows = []
            self._depth = max(0, self._depth - 1)
        elif self._depth == 1 and tag in ("td", "th") and self._cell is not None and self._row is not None:
            cell = normalize_text("".join(self._cell))
            span = self._colspan.pop() if self._colspan else 1
            self._row.append(cell)
            for _ in range(span - 1):
                self._row.append("")
            self._cell = None
        elif self._depth == 1 and tag == "tr" and self._row is not None:
            self._rows.append(self._row)
            self._row = None

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)

    def close(self) -> None:
        super().close()
        if self._cell is not None and self._row is not None:
            self._row.append(normalize_text("".join(self._cell)))
            self._cell = None
        if self._row is not None:
            self._rows.append(self._row)
            self._row = None
        if self._rows:
            self.tables.append(self._rows)
            self._rows = []


def parse_markdown_tables(markdown: str) -> list[list[list[str]]]:
    tables: list[list[list[str]]] = []
    html_tables = _HTML_TABLE_RE.findall(markdown or "")
    if html_tables:
        parser = _TableHTMLParser()
        parser.feed("\n".join(html_tables))
        parser.close()
        tables.extend(parser.tables)
    # Also parse pipe tables that are not inside HTML tables.
    without_html = _HTML_TABLE_RE.sub("\n", markdown or "")
    lines = without_html.splitlines()
    block: list[str] = []

    def flush() -> None:
        nonlocal block
        if len(block) >= 2:
            rows: list[list[str]] = []
            for line in block:
                stripped = line.strip()
                if _PIPE_SEPARATOR_RE.match(stripped):
                    continue
                cells = [normalize_text(c) for c in stripped.strip("|").split("|")]
                if len(cells) >= 2:
                    rows.append(cells)
            if len(rows) >= 2:
                tables.append(rows)
        block = []

    for line in lines:
        if "|" in line and line.strip():
            block.append(line)
        else:
            flush()
    flush()
    return tables


def _cell_norm(cell: str) -> str:
    return normalize_text(unicodedata.normalize("NFC", cell or "")).casefold()


def _table_accuracy(gt_rows: list[list[str]], pred_rows: list[list[str]]) -> tuple[float, bool]:
    if not isinstance(gt_rows, list) or not isinstance(pred_rows, list):
        return 0.0, False
    gt_cells = [_cell_norm(c) for row in gt_rows for c in row]
    pred_cells = [_cell_norm(c) for row in pred_rows for c in row]
    width = max((len(r) for r in gt_rows), default=0)
    pwidth = max((len(r) for r in pred_rows), default=0)
    # Align by row-major cell index.
    matches = 0
    for i, cell in enumerate(gt_cells):
        if i < len(pred_cells) and cell == pred_cells[i]:
            matches += 1
    denom = max(1, len(gt_cells), len(pred_cells))
    accuracy = matches / denom
    exact = (
        len(gt_rows) == len(pred_rows)
        and width == pwidth
        and all(len(g) == len(p) for g, p in zip(gt_rows, pred_rows))
        and matches == len(gt_cells)
        and len(gt_cells) == len(pred_cells)
    )
    return accuracy, exact


def table_metrics(gt_page: dict[str, Any], markdown: str) -> dict[str, Any]:
    gt_tables = gt_page.get("tables") or []
    pred_tables = parse_markdown_tables(markdown)
    if not gt_tables:
        return {
            "gt_count": 0,
            "tables_found": len(pred_tables),
            "cell_accuracy": None,
            "exact_match_rate": None,
        }
    used: set[int] = set()
    accuracies: list[float] = []
    exacts: list[bool] = []
    for gt_table in gt_tables:
        gt_rows = gt_table["rows"] if isinstance(gt_table, dict) else gt_table
        best_idx = -1
        best_acc = -1.0
        best_exact = False
        for idx, pred_rows in enumerate(pred_tables):
            if idx in used:
                continue
            acc, exact = _table_accuracy(gt_rows, pred_rows)
            if acc > best_acc:
                best_idx, best_acc, best_exact = idx, acc, exact
        if best_idx >= 0:
            used.add(best_idx)
            accuracies.append(best_acc)
            exacts.append(best_exact)
        else:
            accuracies.append(0.0)
            exacts.append(False)
    return {
        "gt_count": len(gt_tables),
        "tables_found": len(pred_tables),
        "cell_accuracy": sum(accuracies) / len(accuracies),
        "exact_match_rate": sum(1 for e in exacts if e) / len(exacts),
    }


# ---------------------------------------------------------------------------
# Formulas
# ---------------------------------------------------------------------------


def extract_formulas(markdown: str) -> list[str]:
    formulas: list[str] = []
    for match in _FORMULA_RE.finditer(markdown or ""):
        groups = match.groups()
        if groups[0] is not None:
            formula = groups[0]
        elif groups[1] is not None:
            formula = groups[1]
        elif groups[2] is not None:
            formula = groups[2]
        elif groups[4] is not None:
            formula = groups[4]
        elif groups[5] is not None:
            formula = groups[5]
        else:
            continue
        formula = formula.strip()
        if formula:
            formulas.append(formula)
    return formulas


def canonicalize_latex(latex: str) -> str:
    s = unicodedata.normalize("NFC", latex or "").strip()
    s = s.strip("$").strip()
    s = re.sub(r"^\\(?:\[|\()", "", s)
    s = re.sub(r"\\(?:\]|\))$", "", s)
    s = re.sub(r"\\(?:left|right|bigl|bigr|Bigl|Bigr|biggl|biggr|big|Big)(?![A-Za-z])", "", s)
    s = re.sub(r"\\(?:dfrac|tfrac|cfrac)(?![A-Za-z])", r"\\frac", s)
    s = re.sub(r"\\(?:text|mathrm|mathbf|mathit|operatorname)\s*\{([^{}]*)\}", r"\1", s)
    s = re.sub(r"\\(?:quad|qquad|,|;|!|:|\s)", "", s)
    s = s.replace("\\,", "").replace("\\;", "").replace("\\!", "")
    s = re.sub(r"\s+", "", s)
    # Unwrap single-token braces: mc^{2} -> mc^2, x_{i} -> x_i, ^{\infty} -> ^\infty
    previous = None
    token = r"(\\(?:[A-Za-z]+)|[A-Za-z0-9])"
    while previous != s:
        previous = s
        s = re.sub(r"([_^])\{" + token + r"\}", r"\1\2", s)
        s = re.sub(r"\{" + token + r"\}", r"\1", s)
    return s


def formula_metrics(gt_page: dict[str, Any], markdown: str) -> dict[str, Any]:
    gt_formulas = []
    for item in gt_page.get("formulas") or []:
        latex = item.get("latex", "") if isinstance(item, dict) else str(item)
        if latex.strip():
            gt_formulas.append(latex)
    pred_formulas = extract_formulas(markdown)
    if not gt_formulas:
        return {
            "gt_count": 0,
            "predicted_count": len(pred_formulas),
            "exact_match_rate": None,
            "mean_similarity": None,
            "matched_count": None,
        }
    cand_pairs: list[tuple[float, bool, int, int]] = []
    for gi, gt_latex in enumerate(gt_formulas):
        gt_c = canonicalize_latex(gt_latex)
        for pi, pred_latex in enumerate(pred_formulas):
            pred_c = canonicalize_latex(pred_latex)
            distance = levenshtein(gt_c, pred_c)
            similarity = 1.0 - distance / max(1, len(gt_c), len(pred_c))
            cand_pairs.append((similarity, gt_c == pred_c, gi, pi))
    cand_pairs.sort(key=lambda item: item[0], reverse=True)
    used_gt: set[int] = set()
    used_pred: set[int] = set()
    similarities: list[float] = []
    exacts: list[bool] = []
    for similarity, exact, gi, pi in cand_pairs:
        if gi in used_gt or pi in used_pred:
            continue
        used_gt.add(gi)
        used_pred.add(pi)
        similarities.append(similarity)
        exacts.append(exact)
    # Unmatched GT formulas contribute zero.
    total = len(gt_formulas)
    mean_similarity = sum(similarities) / total
    exact_rate = sum(1 for e in exacts if e) / total
    matched = sum(1 for s in similarities if s >= 0.8)
    return {
        "gt_count": total,
        "predicted_count": len(pred_formulas),
        "exact_match_rate": exact_rate,
        "mean_similarity": mean_similarity,
        "matched_count": matched,
    }


# ---------------------------------------------------------------------------
# Arabic logical-Unicode fidelity
# ---------------------------------------------------------------------------


def _arabic_tokens(text: str) -> list[str]:
    return [unicodedata.normalize("NFC", t) for t in _ARABIC_TOKEN.findall(text or "")]


def _matched_positions(gt_tokens: list[str], pred_tokens: list[str]) -> list[int]:
    """Map each GT token occurrence to the same-numbered prediction occurrence."""
    pred_occurrences: dict[str, list[int]] = {}
    for idx, token in enumerate(pred_tokens):
        pred_occurrences.setdefault(token, []).append(idx)
    seen: dict[str, int] = {}
    positions: list[int] = []
    for token in gt_tokens:
        occurrence = seen.get(token, 0)
        seen[token] = occurrence + 1
        candidates = pred_occurrences.get(token, [])
        if occurrence < len(candidates):
            positions.append(candidates[occurrence])
    return positions


def arabic_fidelity(gt_text: str, pred_text: str) -> dict[str, Any]:
    gt_tokens = _arabic_tokens(gt_text)
    pred_tokens = _arabic_tokens(pred_text)
    if not gt_tokens:
        return {
            "gt_arabic_tokens": 0,
            "pred_arabic_tokens": len(pred_tokens),
            "presentation_form_chars": len(PRESENTATION_FORMS.findall(pred_text or "")),
            "logical_cer": None,
            "glyph_reversed_word_fraction": None,
            "reversed_word_fraction": None,
            "reversed_words": 0,
            "checked_words": 0,
            "token_order_accuracy": None,
        }
    pred_set = set(pred_tokens)
    checked = 0
    reversed_count = 0
    for token in gt_tokens:
        if token in pred_set:
            checked += 1
        elif token[::-1] in pred_set:
            checked += 1
            reversed_count += 1
    gt_join = " ".join(gt_tokens)
    pred_join = " ".join(pred_tokens)
    logical_cer = _rate(gt_join, pred_join, unit="char")["rate"]
    # Glyph-reversed fraction is independent of word order. Token order uses
    # occurrence-matched positions so repeated Arabic words are not false inversions.
    matched_positions = _matched_positions(gt_tokens, pred_tokens)
    pairs, correct, _ = _pairwise_order(matched_positions)
    if pairs:
        token_order = correct / pairs
    else:
        token_order = 1.0 if matched_positions else 0.0
    glyph_reversed_fraction = (reversed_count / checked) if checked else 0.0
    return {
        "gt_arabic_tokens": len(gt_tokens),
        "pred_arabic_tokens": len(pred_tokens),
        "presentation_form_chars": len(PRESENTATION_FORMS.findall(pred_text or "")),
        "logical_cer": float(logical_cer),
        # Glyph-level reversal (e.g. "ةغللا" instead of "اللغة") is kept
        # separate from reading-order/token inversion.
        "glyph_reversed_word_fraction": glyph_reversed_fraction,
        "reversed_word_fraction": glyph_reversed_fraction,
        "reversed_words": reversed_count,
        "checked_words": checked,
        "token_order_accuracy": token_order,
    }


# ---------------------------------------------------------------------------
# Page and run evaluation
# ---------------------------------------------------------------------------


def evaluate_page(gt_page: dict[str, Any], prediction: dict[str, Any]) -> dict[str, Any]:
    markdown = prediction.get("markdown")
    if markdown is None:
        markdown = prediction.get("text", "")
    markdown = markdown or ""
    plain = plain_text_from_markdown(markdown)
    accuracy = text_accuracy(gt_page.get("text", ""), plain)
    reading = reading_order_metrics(gt_page.get("blocks") or [], strip_markdown_markup(markdown))
    table = table_metrics(gt_page, markdown)
    formula = formula_metrics(gt_page, markdown)
    arabic = arabic_fidelity(gt_page.get("text", ""), strip_markdown_markup(markdown))
    blank = bool(gt_page.get("blank", False))
    return {
        "page_id": gt_page.get("page_id"),
        "languages": gt_page.get("languages", []),
        "tags": gt_page.get("tags", []),
        "blank": blank,
        "is_blank": blank,
        "blank_output_chars": len(plain) if blank else None,
        "cer": accuracy["cer"],
        "wer": accuracy["wer"],
        "ref_chars": accuracy["ref_chars"],
        "hyp_chars": accuracy["hyp_chars"],
        "char_edits": accuracy["char_edits"],
        "ref_words": accuracy["ref_words"],
        "hyp_words": accuracy["hyp_words"],
        "word_edits": accuracy["word_edits"],
        "reading_order": reading,
        "table": table,
        "formula": formula,
        "arabic": arabic,
        "bbox_granularity": prediction.get("bbox_granularity", "none"),
        "bbox_count": int(prediction.get("bbox_count") or 0),
        "latency_s": prediction.get("latency_s"),
        "predicted_chars": len(plain),
    }


def _mean(values: Iterable[float | None]) -> float | None:
    vals = [float(v) for v in values if v is not None]
    return sum(vals) / len(vals) if vals else None


def aggregate_pages(page_results: list[dict[str, Any]]) -> dict[str, Any]:
    nonblank = [p for p in page_results if not p["blank"]]
    # Blank pages are scored through blank_false_positive_pages; a hallucinated
    # blank page must not contribute tens of thousands of insertions to corpus CER.
    char_edits = sum(p["char_edits"] for p in nonblank)
    ref_chars = sum(p["ref_chars"] for p in nonblank)
    word_edits = sum(p["word_edits"] for p in nonblank)
    ref_words = sum(p["ref_words"] for p in nonblank)
    arabic_pages = [p for p in page_results if p["arabic"]["gt_arabic_tokens"] > 0]
    table_pages = [p for p in page_results if p["table"]["gt_count"] > 0]
    formula_pages = [p for p in page_results if p["formula"]["gt_count"] > 0]
    granularity_counts: dict[str, int] = {}
    for p in page_results:
        g = p.get("bbox_granularity") or "none"
        granularity_counts[g] = granularity_counts.get(g, 0) + 1
    by_language: dict[str, dict[str, Any]] = {}
    languages = sorted({lang for p in page_results for lang in (p.get("languages") or [])})
    for lang in languages:
        subset = [p for p in page_results if lang in (p.get("languages") or [])]
        sub_edits = sum(p["char_edits"] for p in subset)
        sub_ref = sum(p["ref_chars"] for p in subset)
        sub_w_edits = sum(p["word_edits"] for p in subset)
        sub_w_ref = sum(p["ref_words"] for p in subset)
        by_language[lang] = {
            "pages": len(subset),
            "cer": (sub_edits / sub_ref) if sub_ref else None,
            "wer": (sub_w_edits / sub_w_ref) if sub_w_ref else None,
            "reading_order": _mean(
                p["reading_order"]["score"] for p in subset if p["reading_order"]["pairs"] > 0
            ),
            "table_cell_accuracy": _mean(
                p["table"]["cell_accuracy"] for p in subset if p["table"]["gt_count"] > 0
            ),
            "formula_similarity": _mean(
                p["formula"]["mean_similarity"] for p in subset if p["formula"]["gt_count"] > 0
            ),
            "arabic_logical_cer": _mean(
                p["arabic"]["logical_cer"]
                for p in subset
                if p["arabic"]["gt_arabic_tokens"] > 0
            ),
        }
    return {
        "pages": len(page_results),
        "nonblank_pages": len(nonblank),
        "cer": (char_edits / ref_chars) if ref_chars else None,
        "wer": (word_edits / ref_words) if ref_words else None,
        "macro_cer_nonblank": _mean(p["cer"] for p in nonblank),
        "macro_wer_nonblank": _mean(p["wer"] for p in nonblank),
        "reading_order": _mean(
            p["reading_order"]["score"] for p in page_results if p["reading_order"]["pairs"] > 0
        ),
        "reading_order_coverage": _mean(p["reading_order"]["coverage"] for p in page_results),
        "table_cell_accuracy": _mean(p["table"]["cell_accuracy"] for p in table_pages),
        "table_exact_match_rate": _mean(p["table"]["exact_match_rate"] for p in table_pages),
        "formula_exact_match_rate": _mean(p["formula"]["exact_match_rate"] for p in formula_pages),
        "formula_similarity": _mean(p["formula"]["mean_similarity"] for p in formula_pages),
        "arabic_pages": len(arabic_pages),
        "arabic_presentation_form_chars": sum(
            p["arabic"]["presentation_form_chars"] for p in page_results
        ),
        "arabic_logical_cer": _mean(p["arabic"]["logical_cer"] for p in arabic_pages),
        "arabic_reversed_word_fraction": _mean(
            p["arabic"]["glyph_reversed_word_fraction"] for p in arabic_pages
        ),
        "arabic_token_order_accuracy": _mean(
            p["arabic"]["token_order_accuracy"] for p in arabic_pages
        ),
        "blank_false_positive_pages": sum(
            1 for p in page_results if p["blank"] and (p["blank_output_chars"] or 0) > 0
        ),
        "blank_output_chars_total": sum(
            (p["blank_output_chars"] or 0) for p in page_results if p["blank"]
        ),
        "bbox_granularity_counts": granularity_counts,
        "bbox_total": sum(p.get("bbox_count") or 0 for p in page_results),
        "by_language": by_language,
    }


def evaluate_run(ground_truth: dict[str, Any], run: dict[str, Any]) -> dict[str, Any]:
    predictions = {p["page_id"]: p for p in run.get("pages", []) if p.get("page_id")}
    page_results: list[dict[str, Any]] = []
    missing: list[str] = []
    use_overlay_text = bool(run.get("use_overlay_text"))
    for gt_page in ground_truth.get("pages", []):
        pred = predictions.get(gt_page["page_id"])
        if pred is None:
            missing.append(gt_page["page_id"])
            pred = {"markdown": "", "page_id": gt_page["page_id"]}
        gt_eval = dict(gt_page)
        if use_overlay_text:
            gt_eval["text"] = gt_page.get("overlay_text", gt_page.get("text", ""))
        result = evaluate_page(gt_eval, pred)
        if pred.get("overlay") is not None:
            result["overlay"] = pred["overlay"]
        page_results.append(result)
    aggregate = aggregate_pages(page_results)
    aggregate["missing_pages"] = missing
    return {
        "engine": run.get("engine", "unknown"),
        "engine_version": run.get("engine_version"),
        "pinned": run.get("pinned"),
        "config": run.get("config"),
        "aggregate": aggregate,
        "pages": page_results,
        "throughput": run.get("throughput", []),
        "vram": run.get("vram"),
        "overlay": run.get("overlay"),
    }
