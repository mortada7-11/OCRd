"""The MCP server's client of the HTTP API. It works with the API key of whoever calls a tool."""

from __future__ import annotations

import codecs
from collections.abc import Mapping
from typing import Any

import httpx2

from ..api_connection import ApiConnection, SharedReadiness, no_answer

_READY_TIMEOUT = httpx2.Timeout(10)
"""The API gives each of its own checks 5 seconds."""


class ApiClient(ApiConnection):
    """The connection to the HTTP API that all callers share. It holds no key."""

    def __init__(
        self, base_url: str, *, transport: httpx2.AsyncBaseTransport | None = None
    ) -> None:
        super().__init__(base_url, "OCRD_MCP_API_URL", transport=transport)
        self.readiness = SharedReadiness(self._check)

    def called_by(self, token: str) -> Caller:
        """The API as the holder of ``token`` sees it."""
        return Caller(self, token)

    async def _check(self) -> str | None:
        """Why the API cannot be used, or None if it can. Like the probes that ask, it has no trace."""
        try:
            response = await self._http.get("/readyz", timeout=_READY_TIMEOUT)
        except httpx2.TransportError as exc:
            return no_answer(exc).code
        return None if response.status_code == 200 else "api_not_ready"


class Caller:
    """Requests to the HTTP API with one caller's key. The API decides what the key may do.

    Every method takes the path below ``/v1`` in parts and raises
    :class:`~ocrd_v2.api_connection.ApiError`.
    """

    def __init__(self, api: ApiConnection, token: str) -> None:
        self._api = api
        self._headers = {"Authorization": f"Bearer {token}"}

    async def get(self, *path: str) -> Any:
        return await self._api.request("GET", *path, headers=self._headers)

    async def post(
        self,
        *path: str,
        json: Any = None,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        return await self._api.request(
            "POST", *path, json=json, params=params, headers={**self._headers, **(headers or {})}
        )

    async def put(self, *path: str, content: bytes) -> None:
        await self._api.request("PUT", *path, content=content, headers=self._headers)

    async def delete(self, *path: str) -> None:
        await self._api.request("DELETE", *path, headers=self._headers)

    async def text(self, *path: str, offset: int, max_chars: int) -> tuple[str, bool]:
        """``max_chars`` characters of a UTF-8 file from ``offset`` on, and whether there are more."""
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        to_skip, wanted = offset, ""
        response = await self._api.open(*path, headers=self._headers)
        try:
            async for chunk in response.aiter_bytes():
                text = decoder.decode(chunk)
                wanted += text[to_skip:]
                to_skip = max(0, to_skip - len(text))
                if len(wanted) > max_chars:
                    break
        except httpx2.TransportError as exc:
            raise no_answer(exc) from exc
        finally:
            await response.aclose()
        return wanted[:max_chars], len(wanted) > max_chars
