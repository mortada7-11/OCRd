"""Managing API keys in the web UI."""

from dataclasses import replace

import httpx2
import pytest
from api_helpers import BOOTSTRAP, bearer, create_key
from web_helpers import alert, fields, links, page, rows, sign_in

from ocrd_v2 import IngestLimits
from ocrd_v2.api import create_app
from ocrd_v2.key_limits import KeyLimitSettings
from ocrd_v2.rate_limiter import RateLimiter

ADMIN = bearer(BOOTSTRAP)


@pytest.fixture
def settings(settings):
    """An API whose operator changed some limits."""
    return replace(
        settings,
        limits=IngestLimits(max_file_bytes=40 * 1024**2 + 1, max_pages=200),
        key_limits=KeyLimitSettings(default_upload_bytes=30 * 1024**2, default_pages_per_document=50),
    )


SHOWN_LIMITS = {
    "requests_per_minute": ("600", "6000"),
    "upload_bytes": ("30 MiB", "41943041 B"),
    "pages_per_document": ("50", "200"),
    "concurrent_jobs": ("20", "1000"),
    "storage_bytes": ("10 GiB", "1 TiB"),
}
"""The default and maximum of each limit, as the form shows them."""


def beside(response, name: str) -> str:
    """The text next to the field ``name``."""
    (label,) = page(response).xpath("//label[.//input[@name=$name]]", name=name)
    return " ".join(label.text_content().split())


def api_key(client, key_id: str) -> dict:
    return client.get(f"/v1/admin/keys/{key_id}", headers=ADMIN).json()


def works(client, token: str) -> bool:
    return client.get("/v1/jobs", headers=bearer(token)).status_code == 200


def shown_token(response) -> str:
    """The token on the page; there must be exactly one."""
    (token,) = page(response).iterfind(".//input[@readonly]")
    return token.get("value")


@pytest.fixture
def app_key(client):
    return create_key(client, "invoice-app", ["parse", "read"])


@pytest.fixture
def key_page(app_key):
    return f"/keys/{app_key['key']['id']}"


def test_a_new_keys_token_is_shown_once(admin, client):
    form = fields(admin.get("/keys/new"), "/keys")

    created = admin.post(
        "/keys", data=form | {"name": "Archive bot", "scopes": ["parse", "read"]}
    )

    assert created.status_code == 201
    token = shown_token(created)
    assert works(client, token)
    assert created.headers["cache-control"] == "no-store"
    listed = admin.get("/keys")
    (key,) = (row for row in rows(listed) if row[0] == "Archive bot")
    assert "parse, read" in key
    detail = admin.get(links(listed)["Archive bot"])
    assert token not in listed.text + detail.text
    secret = token.split("_", 2)[2]  # which can itself contain "_"
    assert secret not in listed.text + detail.text


def test_a_key_can_be_created_with_limits(admin, client):
    created = admin.post(
        "/keys",
        data={
            "name": "bounded",
            "scopes": "parse",
            "requests_per_minute": "30",
            "upload_bytes": "20 MiB",
            "pages_per_document": "",
            "concurrent_jobs": "2",
            "storage_bytes": "1.5 GiB",
        },
    )

    assert created.status_code == 201, alert(created)
    key = client.get("/v1/admin/keys", headers=ADMIN).json()["keys"][-1]
    assert key["limit_overrides"] == {
        "requests_per_minute": 30,
        "upload_bytes": 20 * 1024**2,
        "pages_per_document": None,
        "concurrent_jobs": 2,
        "storage_bytes": 1536 * 1024**2,
    }


def test_the_form_shows_the_default_and_maximum_of_each_limit(admin, key_page):
    for response in (
        admin.get("/keys/new"),
        admin.get(key_page),
        admin.post("/keys", data={"name": "app", "scopes": "read", "storage_bytes": "2 TiB"}),
    ):
        for name, (default, maximum) in SHOWN_LIMITS.items():
            assert f"Default {default}, at most {maximum}." in beside(response, name)
        assert "Leave a limit empty to use its default" in page(response).text_content()


def test_every_maximum_can_be_typed_as_it_is_shown(admin, client):
    maximums = {name: maximum for name, (_, maximum) in SHOWN_LIMITS.items()}

    created = admin.post("/keys", data={"name": "app", "scopes": "read"} | maximums)

    assert created.status_code == 201, alert(created)
    key = client.get("/v1/admin/keys", headers=ADMIN).json()["keys"][-1]
    limits = client.get("/v1/admin/key-limits", headers=ADMIN).json()
    assert key["limit_overrides"] == limits["maximums"]


def test_what_was_typed_is_kept_when_the_limits_cannot_be_read(new_web):
    web = new_web(transport=httpx2.MockTransport(lambda request: httpx2.Response(503)))
    sign_in(web)

    refused = web.post("/keys", data={"name": "app", "scopes": "read", "concurrent_jobs": "7"})

    assert refused.status_code == 502
    assert "The API failed to answer" in alert(refused)
    form = fields(refused, "/keys")
    assert (form["name"], form["concurrent_jobs"]) == ("app", "7")


def test_every_page_says_how_long_to_wait_when_the_uis_key_is_over_its_rate(new_web):
    def refuse(request):
        error = {"error": {"code": "rate_limited", "message": "Too many requests."}}
        return httpx2.Response(429, json=error, headers={"Retry-After": "7"})

    web = new_web(transport=httpx2.MockTransport(refuse))
    sign_in(web)

    for refused in (web.get("/keys"), web.post("/keys", data={"name": "app", "scopes": "read"})):
        assert refused.status_code == 429
        assert alert(refused).startswith("Too many requests.")
        assert refused.headers["retry-after"] == "7"


def test_the_key_page_shows_the_limits_that_apply(admin, client, app_key, key_page):
    client.patch(
        f"/v1/admin{key_page}",
        json={"limit_overrides": {"concurrent_jobs": 3, "storage_bytes": 5 * 1024**3 + 1}},
        headers=ADMIN,
    )

    shown = admin.get(key_page)

    form = fields(shown, key_page)
    assert form["concurrent_jobs"] == "3"
    assert form["storage_bytes"] == str(5 * 1024**3 + 1)  # exact, so that saving changes nothing
    assert form["requests_per_minute"] == ""
    assert "Now 3." in beside(shown, "concurrent_jobs")
    assert "Now 600." in beside(shown, "requests_per_minute")  # the default applies instead


def test_saving_an_unchanged_key_changes_nothing(admin, client, app_key, key_page):
    before = api_key(client, app_key["key"]["id"])

    saved = admin.post(key_page, data=fields(admin.get(key_page), key_page))

    assert (saved.status_code, saved.headers["location"]) == (303, key_page)
    assert api_key(client, app_key["key"]["id"]) == before


def test_a_key_above_a_lowered_maximum_can_still_be_changed(
    client, settings, queue, redis_client, new_web, app_key, key_page
):
    key_id = app_key["key"]["id"]
    client.patch(
        f"/v1/admin{key_page}", json={"limit_overrides": {"concurrent_jobs": 900}}, headers=ADMIN
    )
    lowered = replace(settings, key_limits=KeyLimitSettings(max_concurrent_jobs=500))
    restarted = create_app(lowered, queue=queue, rate_limiter=RateLimiter(redis_client))
    admin = new_web(transport=httpx2.ASGITransport(app=restarted))
    sign_in(admin)
    form = fields(admin.get(key_page), key_page)

    saved = admin.post(key_page, data=form | {"name": "billing", "scopes": ["read"]})
    refused = admin.post(key_page, data=form | {"concurrent_jobs": "800"})

    assert saved.status_code == 303, alert(saved)
    key = api_key(client, key_id)
    assert (key["name"], key["scopes"]) == ("billing", ["read"])
    assert key["limit_overrides"]["concurrent_jobs"] == 900
    assert refused.status_code == 422
    assert "at most 500" in alert(refused)
    assert admin.post(key_page, data=form | {"concurrent_jobs": "400"}).status_code == 303
    assert api_key(client, key_id)["limit_overrides"]["concurrent_jobs"] == 400


def test_name_scopes_and_limits_can_be_changed(admin, client, app_key, key_page):
    form = fields(admin.get(key_page), key_page)

    admin.post(key_page, data=form | {"concurrent_jobs": "7"})
    admin.post(key_page, data=form | {"name": "billing", "scopes": ["read", "delete"]})

    key = api_key(client, app_key["key"]["id"])
    assert key["name"] == "billing"
    assert set(key["scopes"]) == {"read", "delete"}
    assert key["limit_overrides"]["concurrent_jobs"] is None  # emptied, so the default is back


@pytest.mark.parametrize(
    ("change", "status", "problem"),
    [
        ({"concurrent_jobs": "1001"}, 422, "OCRD_KEY_MAX_CONCURRENT_JOBS"),
        ({"concurrent_jobs": "many"}, 422, "Concurrent jobs must be a whole number"),
        ({"concurrent_jobs": "0"}, 422, "greater than or equal to 1"),
        ({"upload_bytes": "20 parsecs"}, 422, "File size must be a size such as 500 MiB"),
        ({"name": " "}, 422, "name"),
        ({"scopes": []}, 422, "Choose at least one scope"),
    ],
)
def test_unusable_changes_are_explained_and_keep_what_was_typed(
    admin, client, app_key, key_page, change, status, problem
):
    before = api_key(client, app_key["key"]["id"])
    form = fields(admin.get(key_page), key_page) | {"requests_per_minute": "42"} | change

    refused = admin.post(key_page, data=form)
    also_refused = admin.post("/keys", data=form)

    assert refused.status_code == also_refused.status_code == status
    assert problem in alert(refused)
    assert problem in alert(also_refused)
    assert fields(refused, key_page)["requests_per_minute"] == "42"
    assert api_key(client, app_key["key"]["id"]) == before
    assert len(client.get("/v1/admin/keys", headers=ADMIN).json()["keys"]) == 3


def test_rotating_a_key_shows_the_new_token_and_stops_the_old_one(
    admin, client, app_key, key_page
):
    rotated = admin.post(f"{key_page}/rotate")

    assert rotated.status_code == 200
    token = shown_token(rotated)
    assert works(client, token)
    assert not works(client, app_key["token"])
    assert token not in admin.get(key_page).text


def test_a_revoked_key_stops_working_and_cannot_be_rotated(admin, client, app_key, key_page):
    revoked = admin.post(f"{key_page}/revoke")

    assert (revoked.status_code, revoked.headers["location"]) == (303, key_page)
    assert not works(client, app_key["token"])
    shown = admin.get(key_page)
    assert "Revoked" in page(shown).text_content()
    assert [form.get("action") for form in page(shown).forms] == ["/logout"]
    (row,) = (row for row in rows(admin.get("/keys")) if row[0] == "invoice-app")
    assert "Revoked" in row
    again = admin.post(f"{key_page}/rotate")
    assert again.status_code == 409
    assert "revoked" in alert(again)


def test_the_ui_does_not_let_its_own_key_be_broken(admin, client, web_key):
    path = f"/keys/{web_key['key']['id']}"

    shown = admin.get(path)
    refusals = [
        admin.post(f"{path}/rotate"),
        admin.post(f"{path}/revoke"),
        admin.post(path, data=fields(shown, path) | {"scopes": ["read"]}),
    ]

    assert [form.get("action") for form in page(shown).forms] == ["/logout", path]
    assert "This web UI uses this key" in page(shown).text_content()
    for refused in refusals:
        assert refused.status_code == 409
        assert "OCRD_WEB_API_KEY" in alert(refused)
    assert works(client, web_key["token"])
    assert admin.post(path, data=fields(shown, path) | {"name": "ui"}).status_code == 303


def test_the_ui_does_not_let_its_own_key_be_limited_until_it_stops_working(
    admin, client, web_key
):
    path = f"/keys/{web_key['key']['id']}"
    form = fields(admin.get(path), path)

    refused = admin.post(path, data=form | {"requests_per_minute": "59"})

    assert refused.status_code == 409
    assert "at least 60 requests per minute" in alert(refused)
    assert fields(refused, path)["requests_per_minute"] == "59"
    assert fields(admin.get(path), path)["requests_per_minute"] == ""
    for rate in ("60", ""):
        assert admin.post(path, data=form | {"requests_per_minute": rate}).status_code == 303
        assert fields(admin.get(path), path)["requests_per_minute"] == rate
    other = f"/keys/{create_key(client, 'app', ['read'])['key']['id']}"
    slow = fields(admin.get(other), other) | {"requests_per_minute": "1"}
    assert admin.post(other, data=slow).status_code == 303


def test_unknown_keys_are_not_found(admin):
    for path in ("/keys/key_0000000000000000", "/keys/%2e%2e", "/keys/x%2fy"):
        assert admin.get(path).status_code in (303, 404)
    assert admin.post("/keys/key_0000000000000000/rotate").status_code == 404


def test_a_key_name_cannot_inject_markup(admin):
    name = "<script>alert(1)</script>"

    created = admin.post("/keys", data={"name": name, "scopes": "read"})

    listed = admin.get("/keys")
    detail = admin.get(links(listed)[name])
    for response in (created, listed, detail):
        assert name in page(response).text_content()
        assert [script.get("src") for script in page(response).iter("script")] == ["/static/app.js"]


def test_the_uis_key_never_reaches_the_browser(admin, web_key, key_page):
    secret = web_key["token"].split("_", 2)[2]

    for path in ("/jobs", "/upload", "/keys", "/keys/new", key_page, "/login", "/nowhere"):
        response = admin.get(path)
        assert secret not in response.text
        assert secret not in str(response.headers)
