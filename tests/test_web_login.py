"""Who gets into the web UI: the admin login, its session and the health routes."""

import time

import httpx2
import pytest
from api_helpers import write_env_file
from fastapi.testclient import TestClient
from web_helpers import ORIGIN, PASSWORD, page, sign_in

from ocrd_v2.cli import main
from ocrd_v2.errors import ConfigurationError
from ocrd_v2.web import WebSettings
from ocrd_v2.web.access import AdminLogin

SETTINGS = {
    "OCRD_WEB_API_URL": "http://api:8000",
    "OCRD_WEB_API_KEY": "ocrd_0123456789ab_" + "B" * 43,
    "OCRD_WEB_ADMIN_PASSWORD": PASSWORD,
}
JOB = "/jobs/job_" + "0" * 32


def test_the_admin_signs_in_and_out(web):
    assert web.get("/jobs").headers["location"] == "/login?next=%2Fjobs"

    signed_in = sign_in(web, next="/jobs")

    assert (signed_in.status_code, signed_in.headers["location"]) == (303, "/jobs")
    assert web.get("/jobs").status_code == 200
    cookie = signed_in.headers["set-cookie"]
    signed_out = web.post("/logout")
    assert (signed_out.status_code, signed_out.headers["location"]) == (303, "/login")
    web.headers["Cookie"] = cookie.partition(";")[0]  # a stolen cookie is useless from now on
    assert web.get("/jobs").status_code == 303


@pytest.mark.parametrize(
    "path", ["/", "/jobs", "/upload", "/keys", "/keys/new", JOB, f"{JOB}/progress", "/nowhere"]
)
def test_every_page_needs_the_login(web, path):
    assert web.get(path).headers["location"].startswith("/login?next=")


@pytest.mark.parametrize(
    "path",
    ["/upload", "/keys", "/keys/key_1/rotate", "/keys/key_1/revoke", f"{JOB}/cancel", f"{JOB}/delete"],
)
def test_nothing_can_be_changed_without_the_login(web, path):
    response = web.post(path, data={"name": "intruder", "scopes": "admin"})

    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


def test_a_script_without_a_session_gets_401_instead_of_the_login_page(web):
    assert web.get(f"{JOB}/progress", headers={"X-Requested-With": "fetch"}).status_code == 401


@pytest.mark.parametrize(
    ("username", "password"),
    [("admin", "wrong"), ("root", PASSWORD), ("admin", ""), ("admin", "pässword"), ("", "")],
)
def test_wrong_credentials_are_refused(web, username, password):
    response = sign_in(web, username=username, password=password)

    assert response.status_code == 401
    assert "set-cookie" not in response.headers
    assert "Wrong user name or password" in page(response).text_content()
    assert web.get("/jobs").status_code == 303


def test_the_session_cookie_is_out_of_reach_of_scripts_and_other_sites(web):
    name, _, attributes = sign_in(web).headers["set-cookie"].partition("=")

    assert name == "__Host-ocrd_session"
    options = {part.strip().lower() for part in attributes.split(";")[1:]}
    assert {"httponly", "secure", "samesite=lax", "path=/"} <= options


def test_the_cookie_works_over_plain_http_only_if_the_operator_says_so(new_web):
    web = new_web(cookie_secure=False, base_url="http://ui.test")

    sign_in(web)

    assert web.get("/jobs").status_code == 200


def test_signing_in_again_replaces_the_session(web):
    first = sign_in(web).headers["set-cookie"].partition(";")[0]
    sign_in(web)

    web.cookies.clear()
    web.headers["Cookie"] = first

    assert web.get("/jobs").status_code == 303


def test_an_idle_session_ends_after_an_hour(web, clock):
    sign_in(web)
    for _ in range(3):
        clock.advance(minutes=50)
        assert web.get("/jobs").status_code == 200

    clock.advance(minutes=61)

    assert web.get("/jobs").status_code == 303


def test_a_page_that_asks_for_progress_does_not_keep_an_idle_session(web, clock):
    sign_in(web)
    asks = {"X-Requested-With": "fetch"}
    clock.advance(minutes=50)
    assert web.get(f"{JOB}/progress", headers=asks).status_code == 404  # signed in, but no such job

    clock.advance(minutes=11)

    assert web.get(f"{JOB}/progress", headers=asks).status_code == 401
    assert web.get("/jobs").status_code == 303


def test_a_session_in_use_ends_after_twelve_hours(web, clock):
    sign_in(web)
    for _ in range(14):
        clock.advance(minutes=50)
        assert web.get("/jobs").status_code == 200

    clock.advance(minutes=50)

    assert web.get("/jobs").status_code == 303


def test_guessing_the_password_is_slowed_down_per_address(new_web, clock):
    web = new_web(client=("203.0.113.5", 1))
    for _ in range(10):
        assert sign_in(web, password="guess").status_code == 401

    blocked = sign_in(web)

    assert blocked.status_code == 429
    assert 0 < int(blocked.headers["retry-after"]) <= 300
    assert "Too many failed sign-ins" in page(blocked).text_content()
    clock.advance(seconds=301)
    assert sign_in(web).status_code == 303


def test_one_address_cannot_lock_out_another(new_web):
    attacker = new_web(client=("203.0.113.5", 1))
    for _ in range(11):
        sign_in(attacker, password="guess")

    admin = new_web(app=attacker.app, client=("198.51.100.7", 1))

    assert sign_in(admin).status_code == 303


def test_failed_sign_ins_from_many_networks_stay_cheap(clock):
    """Whoever has an IPv6 /48 has 65,536 networks to guess from. This used to take minutes."""
    login = AdminLogin("admin", PASSWORD, cookie_secure=True, clock=clock)

    started = time.process_time()
    for network in range(20_000):
        assert login.start_session("admin", "guess", f"2001:db8:0:{network:x}::1") is None

    assert time.process_time() - started < 10


def test_an_address_that_keeps_guessing_is_remembered_among_others(clock):
    """Its first failures expire before those of the addresses that came after it."""
    login = AdminLogin("admin", PASSWORD, cookie_secure=True, clock=clock)
    for _ in range(9):
        login.start_session("admin", "guess", "203.0.113.5")
        clock.advance(seconds=20)
        login.start_session("admin", "guess", "198.51.100.7")
    clock.advance(seconds=130)
    for _ in range(3):
        login.start_session("admin", "guess", "203.0.113.5")

    assert login.retry_after("203.0.113.5") > 0
    assert login.retry_after("198.51.100.7") == 0


@pytest.mark.parametrize(
    "target", ["https://evil.test/", "//evil.test/", "/\\evil.test", "javascript:alert(1)", ""]
)
def test_the_login_only_leads_to_pages_of_the_ui(web, target):
    assert sign_in(web, next=target).headers["location"] == "/"


@pytest.mark.parametrize(
    "headers",
    [
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
        {"Origin": "https://evil.test"},
        {"Origin": "null"},
    ],
)
def test_other_sites_cannot_submit_forms(web, headers):
    sign_in(web)

    refused = web.post("/logout", headers=headers)

    assert refused.status_code == 403
    assert web.get("/jobs").status_code == 200


@pytest.mark.parametrize("headers", [{"Sec-Fetch-Site": "same-origin"}, {"Origin": ORIGIN}])
def test_the_uis_own_forms_are_accepted(web, headers):
    sign_in(web)

    assert web.post("/logout", headers=headers).status_code == 303


@pytest.mark.parametrize("path", ["/login", "/jobs", "/static/app.js", "/nowhere"])
def test_pages_can_only_run_the_uis_own_scripts(web, path):
    sign_in(web)

    headers = web.get(path).headers

    policy = headers["content-security-policy"]
    assert "default-src 'none'" in policy
    assert "script-src 'self'" in policy
    assert "unsafe" not in policy
    assert "frame-ancestors 'none'" in policy
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["referrer-policy"] == "same-origin"


def test_pages_are_not_cached(web):
    sign_in(web)

    assert web.get("/jobs").headers["cache-control"] == "no-store"


def test_settings_come_from_the_environment():
    settings = WebSettings.from_env(SETTINGS | {"OCRD_WEB_ADMIN_USERNAME": "moro"})

    assert settings.api_url == "http://api:8000"
    assert settings.admin_username == "moro"
    assert settings.cookie_secure is True
    assert WebSettings.from_env(SETTINGS).admin_username == "admin"
    assert WebSettings.from_env(SETTINGS | {"OCRD_WEB_COOKIE_SECURE": "0"}).cookie_secure is False
    assert PASSWORD not in repr(settings)
    assert SETTINGS["OCRD_WEB_API_KEY"] not in repr(settings)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("OCRD_WEB_API_URL", ""),
        ("OCRD_WEB_API_URL", "api:8000"),
        ("OCRD_WEB_API_URL", "http://user:secret@api:8000"),
        ("OCRD_WEB_API_URL", "http://user:12/secret@api:8000"),
        ("OCRD_WEB_API_URL", "http://user:12?secret@api:8000"),
        ("OCRD_WEB_API_URL", "http://user:12#secret@api:8000"),
        ("OCRD_WEB_API_KEY", ""),
        ("OCRD_WEB_API_KEY", "not-a-token"),
        ("OCRD_WEB_ADMIN_PASSWORD", ""),
        ("OCRD_WEB_ADMIN_PASSWORD", "short"),
        ("OCRD_WEB_COOKIE_SECURE", "maybe"),
    ],
)
def test_unusable_settings_are_refused_at_startup(name, value):
    with pytest.raises(ConfigurationError, match=name) as refusal:
        WebSettings.from_env(SETTINGS | {name: value})

    assert "secret" not in str(refusal.value)


def test_the_web_command_serves_the_ui_with_settings_from_a_file(
    clean_environ, signal_handlers, monkeypatch, tmp_path
):
    import uvicorn

    served = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **options: served.append((app, options)))
    env_file = write_env_file(tmp_path / ".env", **SETTINGS)

    assert main(["web", "--env-file", str(env_file), "--port", "9090"]) == 0

    ((app, options),) = served
    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as browser:
        assert sign_in(browser).status_code == 303
    assert (options["host"], options["port"]) == ("127.0.0.1", 9090)


def test_health_and_readiness_need_no_login(web):
    assert web.get("/healthz").json() == {"status": "ok"}
    assert web.get("/readyz").json() == {"status": "ready"}


def test_the_ui_is_alive_but_not_ready_while_the_api_is_unreachable(new_web):
    def refuse(request):
        raise httpx2.ConnectError("refused")

    web = new_web(transport=httpx2.MockTransport(refuse))

    assert web.get("/healthz").status_code == 200
    unready = web.get("/readyz")
    assert unready.status_code == 503
    assert unready.json() == {"status": "unavailable", "reason": "api_unreachable"}
    sign_in(web)
    failed = web.get("/jobs")
    assert failed.status_code == 503
    assert "The OCRd API cannot be reached" in page(failed).text_content()


def test_the_ui_is_not_ready_with_a_key_that_the_api_refuses(new_web):
    web = new_web(api_key="ocrd_ffffffffffff_" + "x" * 43)

    unready = web.get("/readyz")

    assert unready.status_code == 503
    assert unready.json()["reason"] == "api_key_refused"
    sign_in(web)
    failed = web.get("/jobs")
    assert failed.status_code == 502
    assert "OCRD_WEB_API_KEY" in page(failed).text_content()


def test_readiness_probes_do_not_use_up_the_keys_request_rate(new_web):
    calls = []

    def answer(request):
        calls.append(request)
        return httpx2.Response(200, json={"keys": []})

    web = new_web(transport=httpx2.MockTransport(answer))

    for _ in range(50):
        assert web.get("/readyz").status_code == 200

    assert len(calls) == 1
