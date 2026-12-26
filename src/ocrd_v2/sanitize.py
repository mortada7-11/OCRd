"""Sanitization of engine/OCR-provided Markdown, HTML, LaTeX, and plain text.

Safety does not depend on how a renderer parses the result:

* every ``<`` in sanitized Markdown either opens a rebuilt allowlisted tag
  (allowlisted attributes only), a ``http``/``https``/``mailto`` autolink, or an
  exporter ``<!-- page N -->`` marker, or it is escaped as ``&lt;``;
* code spans/fences containing ``<`` are re-emitted as ``<code>``/``<pre>``
  with entity-encoded content (readable, still no raw ``<``);
* link destinations (inline and every ``]:`` reference definition, wherever it
  appears) are decoded like a renderer would (entities, backslash escapes,
  stripped whitespace) and replaced by ``#`` unless http/https/mailto/relative;
* inside ``$…$``/``$$…$$`` math, ``<``/``>`` become ``\\lt``/``\\gt``.

``sanitize_markdown`` is idempotent, so downstream renderers can re-sanitize
exported Markdown without altering it.
"""

from __future__ import annotations

import html
import re

_ALLOWED_TAGS = frozenset(
    {
        "table", "thead", "tbody", "tfoot", "tr", "th", "td", "caption", "colgroup", "col",
        "br", "sup", "sub", "b", "strong", "i", "em", "u", "s", "code", "pre", "div",
    }
)
_VOID_TAGS = frozenset({"br", "col"})
_SPAN_VALUE = re.compile(r"^[1-9][0-9]{0,2}$")
_ALLOWED_ATTRS: dict[str, dict[str, re.Pattern[str]]] = {
    "th": {"colspan": _SPAN_VALUE, "rowspan": _SPAN_VALUE},
    "td": {"colspan": _SPAN_VALUE, "rowspan": _SPAN_VALUE},
    "col": {"span": _SPAN_VALUE},
    "colgroup": {"span": _SPAN_VALUE},
    "div": {"class": re.compile(r"^page-break$")},
}
_TAG = re.compile(r"<(/?)([A-Za-z][A-Za-z0-9]*)\b([^<>]*)>")
_ATTR = re.compile(r"""([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""")
_AUTOLINK = re.compile(r"<(?:https?|mailto):[^\s<>]*>", re.IGNORECASE)
_PAGE_MARKER = re.compile(r"<!-- page [1-9][0-9]* -->")

_INLINE_LINK = re.compile(r"\]\(\s*")
_REFERENCE_DEF = re.compile(r"(\]:[ \t]*(?:\n[ \t>]*)?)(\S+)")
_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*):")
_SAFE_SCHEMES = frozenset({"http", "https", "mailto"})
_CONTROL_OR_SPACE = re.compile(r"[\x00-\x20\x7f]+")

_MATH = re.compile(
    r"(?<!\\)\$\$.+?(?<!\\)\$\$|(?<![\\$])\$[^\s$](?:[^$\n]*?[^\s$\\])?\$(?!\$)",
    re.DOTALL,
)
_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")

_CODE_ENTITIES = {
    "<": "&lt;", ">": "&gt;", "&": "&amp;",
    **{char: f"&#{ord(char)};" for char in "\\`*_[]()|$~!#"},
}
_TEXT_INLINE_ESCAPES = {
    "<": "&lt;", "&": "&amp;",
    **{char: "\\" + char for char in "\\`*_[]$|~"},
}
_TEXT_LINE_START = re.compile(r"^([#>+=-])")
_TEXT_ORDERED_START = re.compile(r"^([0-9]{1,9})([.)])")


# --- raw HTML --------------------------------------------------------------


def _rebuild_open_tag(name: str, attrs: str) -> str:
    allowed = _ALLOWED_ATTRS.get(name, {})
    kept: list[str] = []
    for match in _ATTR.finditer(attrs):
        attr = match.group(1).lower()
        value = next(group for group in match.groups()[1:] if group is not None).strip()
        rule = allowed.get(attr)
        if rule is not None and rule.match(value):
            kept.append(f'{attr}="{value}"')
    return "<" + " ".join([name, *kept]) + ">"


def _sanitize_tags(text: str, open_tags: list[str]) -> str:
    out: list[str] = []
    pos = 0
    while (start := text.find("<", pos)) != -1:
        out.append(text[pos:start])
        if keep := _AUTOLINK.match(text, start) or _PAGE_MARKER.match(text, start):
            out.append(keep.group(0))
            pos = keep.end()
            continue
        tag = _TAG.match(text, start)
        name = tag.group(2).lower() if tag else ""
        if tag is None or name not in _ALLOWED_TAGS:
            out.append("&lt;")
            pos = start + 1
            continue
        if not tag.group(1):
            out.append(_rebuild_open_tag(name, tag.group(3)))
            if name not in _VOID_TAGS:
                open_tags.append(name)
        elif name in open_tags:
            while open_tags:
                closing = open_tags.pop()
                out.append(f"</{closing}>")
                if closing == name:
                    break
        pos = tag.end()
    out.append(text[pos:])
    return "".join(out)


# --- links -------------------------------------------------------------------


def _is_safe_destination(destination: str) -> bool:
    # Decode like a renderer: entities and backslash escapes; drop the "<...>"
    # wrapper (possibly already escaped to "&lt;") and any whitespace/controls.
    decoded = html.unescape(destination).replace("\\", "")
    decoded = _CONTROL_OR_SPACE.sub("", decoded).lstrip("<")
    scheme = _SCHEME.match(decoded)
    return scheme is None or scheme.group(1).lower() in _SAFE_SCHEMES


def _destination_end(text: str, start: int) -> int:
    """End index of an inline link destination (CommonMark balanced parens)."""
    depth = 0
    pos = start
    while pos < len(text):
        char = text[pos]
        if char == "\\" and pos + 1 < len(text):
            pos += 2
            continue
        if char.isspace():
            break
        if char == "(":
            depth += 1
        elif char == ")":
            if depth == 0:
                break
            depth -= 1
        pos += 1
    return pos


def _neutralize_links(text: str) -> str:
    out: list[str] = []
    pos = 0
    for match in _INLINE_LINK.finditer(text):
        if match.start() < pos:
            continue
        start = match.end()
        end = _destination_end(text, start)
        destination = text[start:end]
        out.append(text[pos:start])
        out.append(destination if _is_safe_destination(destination) else "#")
        pos = end
    out.append(text[pos:])

    def replace_reference(match: re.Match[str]) -> str:
        prefix, destination = match.group(1), match.group(2)
        return prefix + (destination if _is_safe_destination(destination) else "#")

    return _REFERENCE_DEF.sub(replace_reference, "".join(out))


# --- code and math -----------------------------------------------------------


def _encode_code(content: str) -> str:
    return "".join(_CODE_ENTITIES.get(char, char) for char in content)


def _render_code_span(span: str) -> str:
    if "<" not in span:
        return span
    ticks = len(span) - len(span.lstrip("`"))
    content = span[ticks:-ticks]
    if len(content) > 1 and content[0] == " " and content[-1] == " " and content.strip():
        content = content[1:-1]
    return f"<code>{_encode_code(content)}</code>"


def _split_code_spans(text: str) -> list[tuple[bool, str]]:
    """Split into (is_code, segment) using single-line backtick code spans."""
    segments: list[tuple[bool, str]] = []
    pos = index = 0
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char != "`":
            index += 1
            continue
        run_end = index
        while run_end < len(text) and text[run_end] == "`":
            run_end += 1
        width = run_end - index
        scan = run_end
        close: int | None = None
        while scan < len(text) and text[scan] != "\n":
            if text[scan] != "`":
                scan += 1
                continue
            tick_end = scan
            while tick_end < len(text) and text[tick_end] == "`":
                tick_end += 1
            if tick_end - scan == width:
                close = tick_end
                break
            scan = tick_end
        if close is None:
            index = run_end
            continue
        segments.append((False, text[pos:index]))
        segments.append((True, text[index:close]))
        pos = index = close
    segments.append((False, text[pos:]))
    return segments


def _rewrite_math(text: str) -> str:
    return _MATH.sub(lambda match: _latex_angles(match.group(0)), text)


def _latex_angles(latex: str) -> str:
    return latex.replace("<", "\\lt ").replace(">", "\\gt ")


def _sanitize_inline(text: str, open_tags: list[str]) -> str:
    return "".join(
        _render_code_span(segment) if is_code else _sanitize_tags(_rewrite_math(segment), open_tags)
        for is_code, segment in _split_code_spans(text)
    )


def _render_fence(opening: str, fence: str, body: list[str], closing: str | None) -> str:
    if "<" in opening or any("<" in line for line in body):
        return f"<pre><code>{html.escape(chr(10).join(body), quote=False)}</code></pre>"
    return "\n".join([opening, *body, closing if closing is not None else fence])


def _sanitize_blocks(text: str, open_tags: list[str]) -> str:
    lines = text.split("\n")
    pieces: list[str] = []
    prose: list[str] = []
    index = 0
    while index < len(lines):
        opening = _FENCE_OPEN.match(lines[index])
        if opening is None or (opening.group(1)[0] == "`" and "`" in opening.group(2)):
            prose.append(lines[index])
            index += 1
            continue
        if prose:
            pieces.append(_sanitize_inline("\n".join(prose), open_tags))
            prose = []
        fence = opening.group(1)
        closing_fence = re.compile(rf"^ {{0,3}}{re.escape(fence[0])}{{{len(fence)},}}[ \t]*$")
        body_end = index + 1
        while body_end < len(lines) and not closing_fence.match(lines[body_end]):
            body_end += 1
        closing = lines[body_end] if body_end < len(lines) else None
        pieces.append(_render_fence(lines[index], fence, lines[index + 1 : body_end], closing))
        index = body_end + 1
    if prose:
        pieces.append(_sanitize_inline("\n".join(prose), open_tags))
    return "\n".join(pieces)


# --- public API --------------------------------------------------------------


def sanitize_markdown(text: str) -> str:
    """Return Markdown whose raw HTML and link destinations are inert."""
    open_tags: list[str] = []
    sanitized = _sanitize_blocks(text, open_tags)
    sanitized += "".join(f"</{name}>" for name in reversed(open_tags))
    return _neutralize_links(sanitized)


def sanitize_latex(latex: str) -> str:
    """Return LaTeX safe to place inside a ``$$`` display-math fence.

    Blank lines are collapsed and unescaped ``$`` escaped so the fence cannot be
    closed early; ``<``/``>`` become ``\\lt``/``\\gt`` and unsafe link
    destinations are neutralized for renderers without math support.
    """
    latex = re.sub(r"\n[ \t]*(?:\n[ \t]*)+", "\n", latex.strip())
    latex = re.sub(r"(?<!\\)\$", r"\\$", latex)
    return _neutralize_links(_latex_angles(latex)).strip()


def escape_markdown_text(text: str) -> str:
    """Escape plain OCR text so it renders literally instead of as Markdown/HTML."""
    lines: list[str] = []
    for line in text.split("\n"):
        escaped = "".join(_TEXT_INLINE_ESCAPES.get(char, char) for char in line.strip())
        escaped = _TEXT_ORDERED_START.sub(r"\1\\\2", _TEXT_LINE_START.sub(r"\\\1", escaped))
        lines.append(escaped)
    return "\n".join(lines)
