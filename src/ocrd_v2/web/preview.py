"""Turns a job's Markdown into HTML that is safe to show in the web UI."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from typing import Any
from urllib.parse import unquote

import anyio
from lxml import etree  # type: ignore[import-untyped]
from lxml import html as lxml_html
from markdown_it import MarkdownIt
from markdown_it.rules_block import StateBlock
from markdown_it.rules_inline import StateInline
from markupsafe import Markup
from nh3 import Cleaner
from starlette.concurrency import run_in_threadpool

from ..bidi import base_direction
from ..limits import MIB

_log = logging.getLogger(__name__)

RENDER_SECONDS = 10.0
"""How long a preview may take, including about half a second for starting its process."""
RENDERS_AT_ONCE = 2
"""How many previews are rendered at the same time."""
WAIT_SECONDS = 5.0
"""How long a preview waits for others to end before it is given up."""
MAX_MEMORY_BYTES = 512 * MIB
"""Address space of the process that renders a preview, on Linux. A table of 256 KiB with two
columns needs between 384 and 448 MiB."""

_PR_SET_DUMPABLE = 4
"""From ``linux/prctl.h``."""

# The timer is not Python code, so it also ends a process that a parser keeps busy.
_CHILD = """\
import faulthandler, sys
faulthandler.dump_traceback_later(float(sys.argv[1]), exit=True)
from ocrd_v2.web import preview
preview.render_stdin(max_memory_bytes=int(sys.argv[2]))
"""
_CHILD_ENVIRON = ("PYTHONPATH", "SYSTEMROOT")
"""What the process needs of the environment: where the code is, and what Windows needs."""
_MATH = re.compile(r"\$\$.+?\$\$|\$[^\s$](?:[^$\n]*?[^\s$\\])?\$(?!\$)", re.DOTALL)
_SPAN = re.compile(r"[1-9][0-9]{0,2}")
_DIRECTION = re.compile(r"rtl|ltr")
_LIST_START = re.compile(r"[0-9]{1,9}")
_FIGURE_URL = re.compile(r"/jobs/[A-Za-z0-9_-]+/artifacts/[A-Za-z0-9_-]+/content")
_BLOCKS = (
    "p", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "table", "th", "td", "caption",
    "blockquote",
)


def _display_math(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    """A formula between two ``$$`` lines, as the Markdown exporter writes it."""

    def line(number: int) -> str:
        return state.src[state.bMarks[number] + state.tShift[number] : state.eMarks[number]].strip()

    if line(start) != "$$":
        return False
    for close in range(start + 1, end):
        if state.sCount[close] < state.blkIndent and not state.isEmpty(close):
            return False  # the list item or quote that holds the formula ends here
        if line(close) == "$$":
            break
    else:
        return False
    if not silent:
        token = state.push("code_block", "code", 0)
        token.content = state.getLines(start + 1, close, state.blkIndent, False)
        token.map = [start, close + 1]
        state.line = close + 1
    return True


def _inline_math(state: StateInline, silent: bool) -> bool:
    match = _MATH.match(state.src, state.pos, state.posMax)
    if match is None:
        return False
    if not silent:
        state.push("code_inline", "code", 0).content = match[0]
    state.pos = match.end()
    return True


# Formulas are shown as LaTeX, so Markdown must not take their backslashes and asterisks.
_MARKDOWN = MarkdownIt("commonmark", {"html": True}).enable("table")
_MARKDOWN.block.ruler.before(
    "fence", "display_math", _display_math, {"alt": ["paragraph", "blockquote", "list"]}
)
_MARKDOWN.inline.ruler.before("escape", "inline_math", _inline_math)


def _clean_attribute(_tag: str, name: str, value: str) -> str | None:
    allowed = {"src": _FIGURE_URL, "start": _LIST_START, "dir": _DIRECTION}
    if name in ("rowspan", "colspan", "span", *allowed):
        return value if allowed.get(name, _SPAN).fullmatch(value) else None
    return value


# No links: a page behind the admin login should not send its reader where a scan says.
_CLEANER = Cleaner(
    tags={
        *_BLOCKS, "div", "thead", "tbody", "tfoot", "tr", "colgroup", "col", "br", "hr", "sup",
        "sub", "b", "strong", "i", "em", "u", "s", "code", "pre", "img",
    },
    attributes={
        **{tag: {"dir"} for tag in _BLOCKS},
        "ol": {"dir", "start"}, "th": {"dir", "rowspan", "colspan"},
        "td": {"dir", "rowspan", "colspan"},
        "col": {"span"}, "colgroup": {"span"}, "img": {"src", "alt"},
    },
    attribute_filter=_clean_attribute,
    allowed_classes={"div": {"page-break"}},
    set_tag_attribute_values={
        "code": {"dir": "ltr"},
        "img": {"loading": "lazy"},  # each figure is a request that counts against the key's rate
    },
)


class NotRenderedError(Exception):
    """The Markdown can only be shown as text. The message tells the user why."""


class MarkdownPreviews:
    """Renders previews of Markdown, a few at a time.

    A hostile document can make the parsers take minutes and much memory. They cannot be
    interrupted, so they run in a process of their own, which can be stopped.
    """

    def __init__(self) -> None:
        self._places = anyio.Semaphore(RENDERS_AT_ONCE)

    async def render(self, markdown: str, figures: Mapping[str, str]) -> Markup:
        """What :func:`render_markdown` returns, or raise :class:`NotRenderedError`."""
        with anyio.move_on_after(WAIT_SECONDS) as wait:
            await self._places.acquire()
        if wait.cancelled_caught:
            raise NotRenderedError(
                "Other previews are being laid out, so this Markdown is shown as text. Reload the"
                " page to try again."
            )
        try:
            return await run_in_threadpool(_render_in_process, markdown, figures)
        finally:
            self._places.release()


def _render_in_process(markdown: str, figures: Mapping[str, str]) -> Markup:
    try:
        done = subprocess.run(
            render_command(RENDER_SECONDS),
            input=json.dumps([markdown, dict(figures)]).encode(),
            capture_output=True,  # an error message could quote the document
            env={name: os.environ[name] for name in _CHILD_ENVIRON if name in os.environ},
            timeout=RENDER_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise NotRenderedError(
            "This Markdown takes too long to lay out, so it is shown as text."
        ) from None
    if done.returncode != 0:
        _log.warning("The process that renders a preview ended with status %d", done.returncode)
        raise NotRenderedError("This Markdown could not be laid out, so it is shown as text.")
    return Markup(done.stdout.decode())


def render_command(seconds: float) -> list[str]:
    """The command that renders what :func:`render_stdin` reads.

    It ends by itself after ``seconds``, in case nobody is left to stop it.
    """
    # -P: import nothing from the current directory
    return [sys.executable, "-P", "-c", _CHILD, str(seconds), str(MAX_MEMORY_BYTES)]


def shield_this_process() -> None:
    """Keep other processes of the same user out of this one's memory and environment, on Linux.

    Both hold the web UI's API key, and the processes that render previews have the same user.
    """
    if sys.platform != "linux":
        return
    import ctypes

    if ctypes.CDLL(None).prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        _log.warning("Other processes of this user can read the web UI's memory: prctl failed")


def render_stdin(*, max_memory_bytes: int) -> None:
    """What the process of a preview does."""
    if sys.platform == "linux":
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (max_memory_bytes, max_memory_bytes))
        # Running out of memory can abort the process, and a core dump would hold the document.
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        # Everything is imported, and the parsers open nothing. If a document takes one over, it
        # must not read the file of the web UI's API key, which belongs to the same user.
        resource.setrlimit(resource.RLIMIT_NOFILE, (0, 0))
    markdown, figures = json.load(sys.stdin.buffer)
    sys.stdout.buffer.write(render_markdown(markdown, figures).encode())


def render_markdown(markdown: str, figures: Mapping[str, str]) -> Markup:
    """``markdown`` as HTML that holds no scripts, links or outside resources.

    ``figures`` maps the image paths in the Markdown to the URLs of the job's figures. Any
    other image is replaced by its description.
    """
    env: dict[str, object] = {}
    tokens = _MARKDOWN.parse(markdown, env)
    for token in tokens:
        for child in token.children or ():
            if child.type != "image":
                continue
            url = figures.get(unquote(str(child.attrs.get("src", ""))))
            if url is not None:
                child.attrs["src"] = url
            else:
                child.type, child.tag, child.children = "text", "", None
    html = _CLEANER.clean(_MARKDOWN.renderer.render(tokens, _MARKDOWN.options, env))
    return Markup(_CLEANER.clean(_with_directions(html)))  # last, so that nothing follows it


def _with_directions(html: str) -> str:
    """Set the direction of every block that has letters; the others follow what surrounds them.

    ``dir="auto"`` cannot do this for a table or list: a browser ignores the text of cells and
    items that have a ``dir`` of their own.
    """
    parser = lxml_html.HTMLParser(huge_tree=True)
    root = lxml_html.fragment_fromstring(html, create_parent="div", parser=parser)
    directions: dict[Any, str] = {}

    def note(element: Any, text: str | None) -> None:
        """The first letter in an element is also the first in what holds it, unless that has one."""
        direction = base_direction(text or "")
        while direction and element is not None and element not in directions:
            directions[element] = direction
            element = element.getparent()

    codes = 0  # formulas and code are always left to right, whatever they are part of
    # One pass, because hostile documents nest thousands of blocks.
    for event, element in etree.iterwalk(root, events=("start", "end")):
        if element.tag == "code":
            codes += 1 if event == "start" else -1
        if event == "end" and element.tag in _BLOCKS:
            element.attrib.pop("dir", None)
            if element in directions:
                element.set("dir", directions[element])
        if codes == 0:
            if event == "start":
                note(element, element.text)
            else:
                note(element.getparent(), element.tail)
    rendered: str = lxml_html.tostring(root, encoding="unicode")
    return rendered
