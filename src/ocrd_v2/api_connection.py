"""Requests to the HTTP API from the services that are its clients: the web UI and the MCP server.

It uses only packages that the extras of both services have: ``httpx2`` and those of telemetry.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import urlsplit

import anyio
import httpx2
from opentelemetry.trace import SpanKind

from .errors import ConfigurationError
from .telemetry.names import REQUEST_ID_HEADER, Attribute, Span
from .telemetry.tracing import current_traceparent, mark_failed, span

_log = logging.getLogger(__name__)

_TIMEOUT = httpx2.Timeout(connect=5, read=120, write=60, pool=30)
"""Reading is slow when the API checks a large upload before it answers."""
_READY_SECONDS = 5.0
"""How long an answer about readiness is reused."""
_ID = re.compile(r"[A-Za-z0-9_-]+")
_ERROR_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
"""Codes are logged, and shown to agents as the service's own words, so nothing else may pass."""


class ApiError(Exception):
    """The API refused a request, failed, or did not answer."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        details: tuple[str, ...] = (),
        retry_after: str | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        """The HTTP status of the answer, or one that describes why there is none."""
        self.code = code
        self.message = message
        self.details = details
        """What is wrong with each field of an invalid request."""
        self.retry_after = retry_after
        """Seconds to wait, if the client sent too many requests."""
        self.request_id = request_id
        """The ID that the API gave the request, if it answered."""


class MalformedIdError(ApiError):
    """No request was sent, because a part of its path cannot be an ID."""


def check_api_url(url: str, setting: str) -> None:
    """Raise :class:`ConfigurationError` if ``url``, the value of ``setting``, cannot be the API's."""
    try:
        parts = urlsplit(url)
        # A password with a `/`, `?` or `#` ends the host too early, so look for the `@` everywhere.
        valid = parts.scheme in ("http", "https") and parts.hostname and "@" not in url
        parts.port  # raises ValueError if it is not a number
    except ValueError:
        valid = False
    if not valid:
        raise ConfigurationError(
            f"{setting} must be the API's http or https URL, such as http://localhost:8000,"
            " without a user name or password."
        )


class ApiConnection:
    """A connection to the HTTP API at ``base_url``, which the operator set in ``setting``.

    Its methods take the path below ``/v1`` in parts and raise :class:`ApiError`. ``headers``
    go with every request, and ``transport`` replaces the network connection.
    """

    def __init__(
        self,
        base_url: str,
        setting: str,
        *,
        headers: Mapping[str, str] | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        self._setting = setting
        self._http = httpx2.AsyncClient(
            base_url=base_url,
            headers={"Accept-Encoding": "identity", **(headers or {})},
            timeout=_TIMEOUT,
            transport=transport,
            trust_env=False,  # no proxy may see the keys
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def request(self, method: str, *path: str, **options: Any) -> Any:
        """The JSON answer, or None if the answer has no content."""
        response = await self._send(self._http.build_request(method, _url(path), **options))
        if not response.is_success:
            raise self.refusal_of(response)
        if response.status_code == 204:
            return None
        try:
            return response.json()
        except ValueError:
            raise self._not_the_api(response) from None

    async def open(self, *path: str, **options: Any) -> httpx2.Response:
        """The answer of a ``GET`` request with its body unread, for the caller to close."""
        request = self._http.build_request("GET", _url(path), **options)
        response = await self._send(request, stream=True)
        if response.status_code != 200:
            try:
                await response.aread()
            except httpx2.TransportError as exc:
                raise no_answer(exc) from exc
            finally:
                await response.aclose()
            raise self.refusal_of(response)
        return response

    async def _send(self, request: httpx2.Request, *, stream: bool = False) -> httpx2.Response:
        try:
            return await self._exchange(request, stream=stream)
        except httpx2.TransportError as exc:
            raise no_answer(exc) from exc

    async def _exchange(self, request: httpx2.Request, *, stream: bool) -> httpx2.Response:
        """Send the request in a span, which the API continues."""
        with span(
            Span.API_REQUEST, {Attribute.HTTP_METHOD: request.method}, kind=SpanKind.CLIENT
        ) as current:
            if traceparent := current_traceparent():
                request.headers["traceparent"] = traceparent
            response = await self._http.send(request, stream=stream)
            current.set_attribute(Attribute.HTTP_STATUS, response.status_code)
            if response.is_error:
                mark_failed(current, str(response.status_code))
            return response

    def refusal_of(self, response: httpx2.Response) -> ApiError:
        """The error that an unsuccessful answer describes. Logs it if the API itself failed.

        A client can override this to raise another error, but must call it for the log.
        """
        status = response.status_code
        try:
            error = response.json()["error"]
            code, message = str(error["code"]), str(error["message"])
            details = tuple(
                f"{detail['loc'][-1]}: {detail['message']}" for detail in error.get("details") or ()
            )
        except (ValueError, LookupError, TypeError, AttributeError):
            return self._not_the_api(response)
        if _ERROR_CODE.fullmatch(code) is None:
            return self._not_the_api(response)
        if status >= 500:
            _log.warning("The API answered with status %d", status)
        return ApiError(
            status,
            code,
            message,
            details=details,
            retry_after=response.headers.get("Retry-After"),
            request_id=response.headers.get(REQUEST_ID_HEADER),
        )

    def _not_the_api(self, response: httpx2.Response) -> ApiError:
        _log.warning("Not an answer of the OCRd API: status %d", response.status_code)
        return ApiError(
            502,
            "api_failed",
            f"The server at {self._setting} does not answer like the OCRd API. The operator"
            " must check that setting.",
        )


class SharedReadiness:
    """What ``check`` found out about the API, for all who ask at about the same time.

    Anyone can ask, so many questions must not become many requests. ``check`` returns why the
    API cannot be used, or None if it can.
    """

    def __init__(self, check: Callable[[], Awaitable[str | None]]) -> None:
        self._check = check
        self._lock = anyio.Lock()
        self._answer: tuple[float, str | None] | None = None

    async def unavailable_reason(self) -> str | None:
        async with self._lock:
            if self._answer is None or time.monotonic() - self._answer[0] > _READY_SECONDS:
                reason = await self._check()
                self._answer = (time.monotonic(), reason)
            return self._answer[1]


def _url(path: tuple[str, ...]) -> str:
    """The URL of ``/v1/<path>``. IDs come from clients, so none may lead to another route."""
    if not all(_ID.fullmatch(part) for part in path):
        raise MalformedIdError(
            404, "invalid_request", "An ID has only letters, digits, `_` and `-`."
        )
    return "/v1/" + "/".join(path)


def no_answer(exc: httpx2.TransportError) -> ApiError:
    """The error for a request that the API did not answer, or not to the end."""
    _log.warning("The API did not answer: %s: %s", type(exc).__name__, exc)
    if isinstance(exc, httpx2.TimeoutException) and not isinstance(exc, httpx2.ConnectTimeout):
        return ApiError(
            504, "api_timeout", "The OCRd API did not answer in time. Try again later."
        )
    return ApiError(
        503, "api_unreachable", "The OCRd API cannot be reached. Try again later."
    )
