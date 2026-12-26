"""Reading submitted forms without letting their size get out of hand."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import python_multipart  # noqa: F401  # Starlette imports it only when a form is submitted
from starlette.datastructures import FormData
from starlette.requests import Request
from starlette.types import Message

MAX_FORM_BYTES = 1 << 16
"""Size of a form without a file."""


class FormTooLargeError(Exception):
    """The request body is larger than the form can be."""


@asynccontextmanager
async def read_form(
    request: Request, *, max_bytes: int = MAX_FORM_BYTES
) -> AsyncIterator[FormData]:
    """The submitted form, whose files last as long as the context.

    Raises :class:`FormTooLargeError` as soon as the body is known to exceed ``max_bytes``.
    """
    declared = request.headers.get("Content-Length", "")
    if declared.isascii() and declared.isdigit() and int(declared) > max_bytes:
        raise FormTooLargeError
    size = 0

    async def receive() -> Message:
        nonlocal size
        message = await request.receive()
        size += len(message.get("body", b""))
        if size > max_bytes:
            raise FormTooLargeError
        return message

    async with Request(request.scope, receive).form(max_files=1, max_fields=100) as form:
        yield form


def text(form: FormData, name: str) -> str:
    """The value of a text field, or "" if the form has none."""
    value = form.get(name)
    return value if isinstance(value, str) else ""


def texts(form: FormData, name: str) -> list[str]:
    """Every value of a field that can be repeated, such as a group of checkboxes."""
    return [value for value in form.getlist(name) if isinstance(value, str)]
