"""The web UI's client of the HTTP API. It holds the API key, which never reaches the browser."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterable, Mapping
from typing import Any

import httpx2
from starlette.requests import Request

from ..api_connection import ApiConnection, ApiError, SharedReadiness, no_answer
from ..telemetry.names import REQUEST_ID_HEADER
from ..telemetry.tracing import untraced

_log = logging.getLogger(__name__)


def api_of(request: Request) -> ApiClient:
    """The client that every request to the web UI shares."""
    api: ApiClient = request.app.state.api
    return api


class ApiClient(ApiConnection):
    """Requests to the HTTP API at ``base_url`` with the web UI's API key.

    The status of an :class:`ApiError` is what the web UI answers its own client with.
    """

    def __init__(
        self, base_url: str, api_key: str, *, transport: httpx2.AsyncBaseTransport | None = None
    ) -> None:
        super().__init__(
            base_url,
            "OCRD_WEB_API_URL",
            headers={"Authorization": f"Bearer {api_key}"},
            transport=transport,
        )
        self.key_prefix = api_key.split("_")[1]
        """The part of the token that identifies the UI's own key; it is not secret."""
        self.readiness = SharedReadiness(self._check)

    async def get(self, *path: str, params: Mapping[str, str] | None = None) -> Any:
        """The JSON answer of ``GET /v1/<path>``. Raises :class:`ApiError`, like every method."""
        return await self.request("GET", *path, params=params)

    async def post(self, *path: str, json: Any = None) -> Any:
        return await self.request("POST", *path, json=json)

    async def patch(self, *path: str, json: Any) -> Any:
        return await self.request("PATCH", *path, json=json)

    async def delete(self, *path: str) -> None:
        await self.request("DELETE", *path)

    async def put_file(self, *path: str, content: AsyncIterable[bytes], size: int) -> None:
        await self.request("PUT", *path, content=content, headers={"Content-Length": str(size)})

    async def beginning(self, *path: str, max_bytes: int) -> tuple[bytes, bool]:
        """At most ``max_bytes`` of the file at ``GET /v1/<path>``, and whether there is more."""
        response = await self.open(*path)
        content = bytearray()
        try:
            async for chunk in response.aiter_bytes():
                content += chunk
                if len(content) > max_bytes:
                    return bytes(content[:max_bytes]), True
        except httpx2.TransportError as exc:
            raise no_answer(exc) from exc
        finally:
            await response.aclose()
        return bytes(content), False

    async def keys(self) -> list[dict[str, Any]]:
        """Every API key, oldest first."""
        keys: list[dict[str, Any]] = (await self.get("admin", "keys"))["keys"]
        return keys

    async def own_key(self) -> dict[str, Any]:
        """The key that the UI itself works with."""
        return next(key for key in await self.keys() if key["prefix"] == self.key_prefix)

    async def _check(self) -> str | None:
        """Why the API cannot be used with the UI's key, or None if it can."""
        try:
            with untraced():  # like the probes that ask for this
                await self.get("admin", "keys")
        except ApiError as exc:
            if exc.code != "rate_limited":  # the API works, but the UI is busy
                return exc.code
        return None

    def refusal_of(self, response: httpx2.Response) -> ApiError:
        """As the user of the web UI should see it, who did not make the request to the API."""
        error = super().refusal_of(response)
        if response.status_code >= 500:
            return ApiError(
                502,
                "api_failed",
                "The API failed to answer this request. Its log has the details.",
                request_id=response.headers.get(REQUEST_ID_HEADER),
            )
        if error.status in (401, 403):
            _log.warning("The API refused OCRD_WEB_API_KEY: %s", error.code)
            return ApiError(
                502,
                "api_key_refused",
                f"The API refused the web UI's own API key. {error.message} The operator must set"
                " OCRD_WEB_API_KEY to the token of an active admin key.",
                request_id=error.request_id,
            )
        return error
