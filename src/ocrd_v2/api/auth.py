"""Bearer API-key authentication, request rates and scope checks for API routes."""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import Depends, Request, Security
from fastapi.concurrency import run_in_threadpool
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer, SecurityScopes
from fastapi.security.utils import get_authorization_scheme_param
from starlette.types import ASGIApp, Receive, Send
from starlette.types import Scope as AsgiScope

from ..api_keys import ApiKey, ApiKeyStore, Scope
from ..errors import InsufficientScopeError, InvalidApiKeyError, RateLimitedError
from ..key_limits import AnonymousLimits
from ..rate_limiter import RateLimiter
from ..telemetry import metrics
from ..telemetry.health import PROBE_PATHS
from ..telemetry.logs import bind
from .errors import rate_limited_response

_log = logging.getLogger(__name__)

bearer_scheme = HTTPBearer(
    auto_error=False,
    scheme_name="ApiKey",
    bearerFormat="ocrd_<prefix>_<secret>",
    description=(
        "An API key token sent as `Authorization: Bearer <token>`. Each operation lists the"
        " scope it requires; `admin` implies every scope."
    ),
)


def key_store(request: Request) -> ApiKeyStore:
    store: ApiKeyStore = request.app.state.key_store
    return store


class IdentifyCaller:
    """Middleware that authenticates every request and applies its rate limit.

    It runs before routing, so it also covers requests that never reach a route's
    :func:`require_scope`: public pages, unknown paths and malformed bodies. A request
    without a valid key counts against its client's address, and a route that needs a key
    then refuses it. Health probes and scrapes are let through: a refusal would look like an
    outage.
    """

    def __init__(self, app: ASGIApp, *, anonymous_limits: AnonymousLimits) -> None:
        self._app = app
        self._anonymous_limits = anonymous_limits

    async def __call__(self, scope: AsgiScope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] not in PROBE_PATHS:
            request = Request(scope)
            caller = await run_in_threadpool(self._identify, request)
            request.state.caller = caller
            anonymous = isinstance(caller, InvalidApiKeyError)
            if isinstance(caller, ApiKey):
                bind(key_prefix=caller.prefix)  # here, because a thread's binding is its own
            try:
                await run_in_threadpool(self._check_rate, request, caller)
            except RateLimitedError as exc:
                metrics.limit_rejection(exc.code, anonymous=anonymous)
                await rate_limited_response(exc)(scope, receive, send)
                return
        await self._app(scope, receive, send)

    def _identify(self, request: Request) -> ApiKey | InvalidApiKeyError:
        """The caller's key, or why there is none."""
        scheme, token = get_authorization_scheme_param(request.headers.get("Authorization"))
        try:
            if scheme.lower() != "bearer" or not token:
                raise InvalidApiKeyError(
                    "Send an API key token as `Authorization: Bearer <token>`."
                )
            return key_store(request).authenticate(token)
        except InvalidApiKeyError as exc:
            return exc

    def _check_rate(self, request: Request, caller: ApiKey | InvalidApiKeyError) -> None:
        """Count the request; raises :class:`RateLimitedError` if it is one too many."""
        limiter: RateLimiter = request.app.state.rate_limiter
        if isinstance(caller, ApiKey):
            limiter.check_key(caller.id, caller.limits.requests_per_minute)
        else:
            address = request.client.host if request.client else "unknown"
            limiter.check_address(address, self._anonymous_limits.requests_per_minute)


def authenticated_key(
    request: Request,
    security_scopes: SecurityScopes,
    _: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],  # for OpenAPI
) -> ApiKey:
    """The caller's API key, checked against every scope the route requires."""
    caller: ApiKey | InvalidApiKeyError = request.state.caller
    if isinstance(caller, InvalidApiKeyError):
        # Not as `key_prefix`: whoever sent the token did not prove to hold that key.
        claimed = {"target_key_prefix": caller.prefix, "target_key_id": caller.key_id}
        _log.warning("Authentication failed", extra={"error_code": caller.code, **claimed})
        raise caller
    for name in security_scopes.scopes:
        if not caller.has_scope(Scope(name)):
            refused = {"error_code": InsufficientScopeError.code, "scope": name}
            _log.warning("The API key lacks the scope that the request needs", extra=refused)
            raise InsufficientScopeError(f"This operation requires the `{name}` scope.")
    return caller


def require_scope(scope: Scope) -> Any:
    """A dependency that authenticates the caller and requires ``scope``.

    Use as ``key: Annotated[ApiKey, require_scope(Scope.READ)]``. Declare
    ``errors.AUTH_RESPONSES`` on the route or router to document its 401, 403 and 429 responses.
    """
    return Security(authenticated_key, scopes=[scope.value])
