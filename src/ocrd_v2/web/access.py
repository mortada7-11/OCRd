"""Who may use the web UI: the admin login, its sessions, and the checks on every request."""

from __future__ import annotations

import hashlib
import hmac
import logging
import math
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from urllib.parse import urlencode

from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..client_address import client_network
from ..telemetry.health import PROBE_PATHS
from .forms import read_form, text
from .pages import UiError, error_page, render

_log = logging.getLogger(__name__)

SESSION_IDLE = timedelta(hours=1)
"""A session ends when it was not used for this long."""
SESSION_LIFETIME = timedelta(hours=12)
"""A session ends this long after the login, even if it is in use."""
MAX_FAILED_LOGINS = 10
FAILED_LOGIN_WINDOW = timedelta(minutes=5)
"""An address may fail to log in ``MAX_FAILED_LOGINS`` times in this period."""

_PUBLIC_PATHS = PROBE_PATHS | {"/login"}
_STATIC = "/static/"
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_OWN_PAGE = re.compile(r"/(?![/\\])[!-\[\]-~]*")
_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self';"
        " connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",  # with no-referrer, browsers send forms with `Origin: null`
}


@dataclass(frozen=True, slots=True)
class _Session:
    started: datetime
    used: datetime

    def is_active(self, now: datetime) -> bool:
        return now - self.started < SESSION_LIFETIME and now - self.used < SESSION_IDLE


class AdminLogin:
    """Checks the single admin login and keeps its sessions, in this process's memory.

    A restart therefore signs everyone out, and the web UI runs as one process.
    """

    def __init__(
        self, username: str, password: str, *, cookie_secure: bool, clock: Callable[[], datetime]
    ) -> None:
        self._credentials = _digest(username), _digest(password)
        self._clock = clock
        self._sessions: dict[bytes, _Session] = {}  # by the digest of their token
        self._failures: dict[str, list[datetime]] = {}  # the network that failed last is last
        self.cookie_secure = cookie_secure
        # Browsers accept a `__Host-` cookie only from this very host, over HTTPS.
        self.cookie_name = "__Host-ocrd_session" if cookie_secure else "ocrd_session"

    def retry_after(self, address: str) -> int:
        """How many seconds ``address`` must wait before it may try to log in; 0 if it may now."""
        failures = self._recent_failures(client_network(address), self._clock())
        if len(failures) < MAX_FAILED_LOGINS:
            return 0
        wait = failures[-MAX_FAILED_LOGINS] + FAILED_LOGIN_WINDOW - self._clock()
        return math.ceil(wait.total_seconds())

    def start_session(self, username: str, password: str, address: str) -> str | None:
        """The token of a new session, or None if the credentials are wrong."""
        right_username = hmac.compare_digest(_digest(username), self._credentials[0])
        right_password = hmac.compare_digest(_digest(password), self._credentials[1])
        network, now = client_network(address), self._clock()
        if not (right_username and right_password):
            self._forget_old_failures(now)
            failures = self._recent_failures(network, now)
            self._failures.pop(network, None)
            self._failures[network] = [*failures, now]
            return None
        self._failures.pop(network, None)
        self._sessions = {
            key: session for key, session in self._sessions.items() if session.is_active(now)
        }
        token = secrets.token_urlsafe(32)
        self._sessions[_digest(token)] = _Session(started=now, used=now)
        return token

    def check_session(self, token: str | None, *, use: bool) -> bool:
        """Whether ``token`` belongs to an active session. ``use`` starts its idle time again."""
        key, now = _digest(token or ""), self._clock()
        session = self._sessions.get(key)
        if session is None:
            return False
        if not session.is_active(now):
            del self._sessions[key]
            return False
        if use:
            self._sessions[key] = replace(session, used=now)
        return True

    def end_session(self, token: str | None) -> None:
        self._sessions.pop(_digest(token or ""), None)

    def _recent_failures(self, network: str, now: datetime) -> list[datetime]:
        since = now - FAILED_LOGIN_WINDOW
        return [at for at in self._failures.get(network, ()) if at > since]

    def _forget_old_failures(self, now: datetime) -> None:
        """Drop the networks that stopped trying. They come first, so the others cost nothing."""
        while self._failures:
            network = next(iter(self._failures))
            if self._recent_failures(network, now):
                return
            del self._failures[network]


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).digest()


class SecurityHeaders:
    """Middleware that tells browsers what every answer may do, and not to keep pages."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        caching = "no-cache" if scope["path"].startswith(_STATIC) else "no-store"

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.update(_HEADERS)
                headers["Cache-Control"] = caching
            await send(message)

        await self._app(scope, receive, send_with_headers)


class AccessControl:
    """Middleware that lets only the signed-in admin past the login page.

    It also refuses forms that other sites submit.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        response = self._refusal(Request(scope))
        await (response or self._app)(scope, receive, send)

    def _refusal(self, request: Request) -> Response | None:
        login: AdminLogin = request.app.state.login
        path: str = request.scope["path"]
        # static/app.js asks for progress by itself, also while nobody is at the computer.
        from_script = request.headers.get("X-Requested-With") == "fetch"
        request.state.signed_in = login.check_session(
            request.cookies.get(login.cookie_name), use=not from_script
        )
        if request.method not in _SAFE_METHODS and _from_another_site(request):
            return error_page(request, UiError(403, "This form was not sent from the web UI."))
        if request.state.signed_in or path in _PUBLIC_PATHS or path.startswith(_STATIC):
            return None
        if request.method != "GET":
            return RedirectResponse("/login", status_code=303)
        if from_script:  # it cannot use a login page
            return error_page(request, UiError(401, "Your session has ended. Sign in again."))
        target = path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(f"/login?{urlencode({'next': target})}", status_code=303)


def _from_another_site(request: Request) -> bool:
    """Whether another site made the browser send this request.

    Browsers say so in ``Sec-Fetch-Site``. Without HTTPS they leave it out, but still name the
    page's origin. Clients other than browsers send neither, and hold no one else's cookies.
    """
    site = request.headers.get("Sec-Fetch-Site")
    if site is not None:
        return site not in ("same-origin", "none")
    origin = request.headers.get("Origin")
    return origin is not None and origin.partition("://")[2] != request.headers.get("Host")


def _address(request: Request) -> str:
    return request.client.host if request.client else "unknown"


async def _login_page(request: Request) -> Response:
    return _login_form(request, next=request.query_params.get("next", "/"))


def _login_form(
    request: Request, *, next: str, error: str | None = None, status: int = 200
) -> Response:
    login: AdminLogin = request.app.state.login
    return render(
        request, "login.html", status, next=next, error=error, cookie_secure=login.cookie_secure
    )


async def _log_in(request: Request) -> Response:
    login: AdminLogin = request.app.state.login
    address = _address(request)
    async with read_form(request) as form:
        username, password, target = (text(form, name) for name in ("username", "password", "next"))
    if wait := login.retry_after(address):
        response = _login_form(
            request,
            next=target,
            error=f"Too many failed sign-ins from your address. Try again in {wait} s.",
            status=429,
        )
        response.headers["Retry-After"] = str(wait)
        return response
    login.end_session(request.cookies.get(login.cookie_name))
    token = login.start_session(username, password, address)
    if token is None:
        # Without the user name, because people type passwords into the wrong field, and without
        # the address, which is personal data (ADR 0004).
        _log.warning("A sign-in failed")
        return _login_form(
            request, next=target, error="Wrong user name or password.", status=401
        )
    _log.info("The admin signed in")
    response = RedirectResponse(target if _OWN_PAGE.fullmatch(target) else "/", status_code=303)
    response.set_cookie(
        login.cookie_name, token, secure=login.cookie_secure, httponly=True, samesite="lax"
    )
    return response


async def _log_out(request: Request) -> Response:
    login: AdminLogin = request.app.state.login
    login.end_session(request.cookies.get(login.cookie_name))
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(
        login.cookie_name, secure=login.cookie_secure, httponly=True, samesite="lax"
    )
    return response


routes = [
    Route("/login", _login_page),
    Route("/login", _log_in, methods=["POST"]),
    Route("/logout", _log_out, methods=["POST"]),
]
