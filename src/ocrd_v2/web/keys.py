"""The web UI's API key pages: list, create, change, rotate and revoke."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from starlette.datastructures import FormData
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from ..api_connection import ApiError
from .api_client import ApiClient, api_of
from .forms import read_form, text, texts
from .pages import UiError, render, render_problem

SCOPES = (
    ("parse", "parse: upload documents and submit jobs"),
    ("read", "read: follow its own jobs and download their files"),
    ("delete", "delete: cancel and delete its own jobs"),
    ("admin", "admin: everything, for every key"),
)
LIMITS = (
    ("requests_per_minute", "Requests per minute"),
    ("upload_bytes", "File size"),
    ("pages_per_document", "Pages per document"),
    ("concurrent_jobs", "Concurrent jobs"),
    ("storage_bytes", "Storage"),
)
MIN_OWN_RATE = 60
"""The fewest requests per minute that the web UI's own key can be limited to."""
_SIZES = frozenset({"upload_bytes", "storage_bytes"})
_UNITS = {"": 1, "b": 1, "kib": 1 << 10, "mib": 1 << 20, "gib": 1 << 30, "tib": 1 << 40}
_SIZE = re.compile(r"([0-9]{1,18}(?:\.[0-9]{1,6})?)\s*([a-z]*)", re.ASCII | re.IGNORECASE)
_NUMBER = re.compile(r"[0-9]{1,18}")


@dataclass(frozen=True, slots=True)
class _KeyForm:
    """What the form for a key holds, as it was typed."""

    name: str = ""
    scopes: tuple[str, ...] = ("parse", "read")
    limits: Mapping[str, str] = field(default_factory=lambda: {name: "" for name, _ in LIMITS})

    @classmethod
    def of_key(cls, key: Mapping[str, Any]) -> _KeyForm:
        overrides = key["limit_overrides"]
        return cls(
            name=key["name"],
            scopes=tuple(key["scopes"]),
            limits={name: _typed(name, overrides[name]) for name, _ in LIMITS},
        )

    @classmethod
    def submitted(cls, form: FormData) -> _KeyForm:
        return cls(
            name=text(form, "name"),
            scopes=tuple(texts(form, "scopes")),
            limits={name: text(form, name).strip() for name, _ in LIMITS},
        )

    def as_json(self) -> dict[str, Any]:
        """The API's request body. Raises :class:`UiError` for what the API could not explain."""
        if not self.scopes:
            raise UiError(422, "Choose at least one scope.")
        overrides = {name: _parsed(name, label, self.limits[name]) for name, label in LIMITS}
        return {"name": self.name, "scopes": self.scopes, "limit_overrides": overrides}


def _typed(name: str, value: int | None) -> str:
    """A limit as :func:`_parsed` reads it back, in the largest unit that keeps it exact."""
    if value is None:
        return ""
    if name in _SIZES:
        for unit in ("TiB", "GiB", "MiB", "KiB"):
            if value % _UNITS[unit.lower()] == 0:
                return f"{value // _UNITS[unit.lower()]} {unit}"
    return str(value)


def _shown(name: str, value: int) -> str:
    """A limit for people to read. It is exact, so that a maximum can be typed as it is shown."""
    typed = _typed(name, value)
    return f"{typed} B" if name in _SIZES and typed.isdecimal() else typed


def _parsed(name: str, label: str, typed: str) -> int | None:
    if not typed:
        return None
    if name not in _SIZES:
        if _NUMBER.fullmatch(typed) is None:
            raise UiError(422, f"{label} must be a whole number.")
        return int(typed)
    match = _SIZE.fullmatch(typed)
    if match is None or match[2].lower() not in _UNITS:
        raise UiError(422, f"{label} must be a size such as 500 MiB or 10 GiB.")
    return int(Decimal(match[1]) * _UNITS[match[2].lower()])


def _check_not_own(api: ApiClient, key: Mapping[str, Any]) -> None:
    """Refuse what would cut the web UI off from the API."""
    if key["prefix"] == api.key_prefix:
        raise UiError(
            409,
            "This web UI uses this key, so it must stay an active admin key. To replace it, give"
            " the web UI another admin key in OCRD_WEB_API_KEY first.",
        )


def _check_own_rate(api: ApiClient, key: Mapping[str, Any], form: _KeyForm) -> None:
    """Refuse a rate that would keep the web UI from working, and so from undoing the change."""
    rate = _parsed("requests_per_minute", "Requests per minute", form.limits["requests_per_minute"])
    if key["prefix"] == api.key_prefix and rate is not None and rate < MIN_OWN_RATE:
        raise UiError(
            409,
            f"This web UI uses this key and needs at least {MIN_OWN_RATE} requests per minute."
            " With fewer, you could not even come back to this page to change the limit.",
        )


def _changes(form: _KeyForm, key: Mapping[str, Any]) -> dict[str, Any]:
    """The API's request body, with only the limits that differ from those of ``key``.

    The API would refuse one that is above a maximum lowered since, although nobody changed it.
    """
    body = form.as_json()
    current = key["limit_overrides"]
    changed = {
        name: value for name, value in body["limit_overrides"].items() if value != current[name]
    }
    return body | {"limit_overrides": changed}


async def _list_keys(request: Request) -> Response:
    api = api_of(request)
    return render(request, "keys.html", keys=await api.keys(), own_prefix=api.key_prefix)


async def _form_page(
    request: Request,
    form: _KeyForm,
    key: Mapping[str, Any] | None = None,
    problem: ApiError | UiError | None = None,
) -> Response:
    """The form for ``key``, or for a new key."""
    api = api_of(request)
    try:
        bounds = await api.get("admin", "key-limits")
    except ApiError:
        if problem is None:
            raise
        bounds = None  # what was typed and its problem matter more
    return render_problem(
        request,
        "key.html",
        problem,
        form=form,
        key=key,
        own=key is not None and key["prefix"] == api.key_prefix,
        scopes=SCOPES,
        limits=LIMITS,
        sizes=_SIZES,
        bounds=bounds,
        shown=_shown,
        min_own_rate=MIN_OWN_RATE,
    )


async def _new_key_page(request: Request) -> Response:
    return await _form_page(request, _KeyForm())


async def _create_key(request: Request) -> Response:
    async with read_form(request) as data:
        form = _KeyForm.submitted(data)
    try:
        issued = await api_of(request).post("admin", "keys", json=form.as_json())
    except (ApiError, UiError) as exc:
        return await _form_page(request, form, problem=exc)
    return render(request, "token.html", 201, key=issued["key"], token=issued["token"])


async def _key_page(request: Request) -> Response:
    key = await api_of(request).get("admin", "keys", request.path_params["key_id"])
    return await _form_page(request, _KeyForm.of_key(key), key)


async def _update_key(request: Request) -> Response:
    api, key_id = api_of(request), request.path_params["key_id"]
    async with read_form(request) as data:
        form = _KeyForm.submitted(data)
    key = await api.get("admin", "keys", key_id)
    try:
        if "admin" not in form.scopes:
            _check_not_own(api, key)
        _check_own_rate(api, key, form)
        await api.patch("admin", "keys", key_id, json=_changes(form, key))
    except (ApiError, UiError) as exc:
        return await _form_page(request, form, key, exc)
    return RedirectResponse(f"/keys/{key['id']}", status_code=303)


async def _rotate_key(request: Request) -> Response:
    api, key_id = api_of(request), request.path_params["key_id"]
    _check_not_own(api, await api.get("admin", "keys", key_id))
    issued = await api.post("admin", "keys", key_id, "rotate")
    return render(request, "token.html", key=issued["key"], token=issued["token"])


async def _revoke_key(request: Request) -> Response:
    api, key_id = api_of(request), request.path_params["key_id"]
    _check_not_own(api, await api.get("admin", "keys", key_id))
    key = await api.post("admin", "keys", key_id, "revoke")
    return RedirectResponse(f"/keys/{key['id']}", status_code=303)


routes = [
    Route("/keys", _list_keys),
    Route("/keys", _create_key, methods=["POST"]),
    Route("/keys/new", _new_key_page),
    Route("/keys/{key_id}", _key_page),
    Route("/keys/{key_id}", _update_key, methods=["POST"]),
    Route("/keys/{key_id}/rotate", _rotate_key, methods=["POST"]),
    Route("/keys/{key_id}/revoke", _revoke_key, methods=["POST"]),
]
