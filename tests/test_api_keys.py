"""HTTP contract tests for API-key authentication, scopes and admin key management."""

import os
from pathlib import Path
from typing import Annotated

import pytest
from api_helpers import BOOTSTRAP, bearer, create_key, write_env_file
from fastapi.testclient import TestClient

from ocrd_v2.api import ApiSettings, create_app, require_scope
from ocrd_v2.api_keys import ApiKey, Scope
from ocrd_v2.cli import main
from ocrd_v2.errors import ConfigurationError


def test_bootstrap_admin_key_from_settings_can_list_keys(client):
    response = client.get("/v1/admin/keys", headers=bearer(BOOTSTRAP))

    assert response.status_code == 200
    [key] = response.json()["keys"]
    assert key["name"] == "bootstrap-admin"
    assert key["prefix"] == "0123456789ab"
    assert key["scopes"] == ["admin"]
    assert key["revoked_at"] is None
    assert BOOTSTRAP not in response.text


def test_admin_creates_a_key_whose_token_is_shown_only_once(client):
    created = create_key(client, "invoice-app", ["parse", "read"])

    secret = created["token"]
    key = created["key"]
    assert secret.startswith(f"ocrd_{key['prefix']}_")
    assert key["name"] == "invoice-app"
    assert key["scopes"] == ["parse", "read"]
    assert key["revoked_at"] is None

    inspected = client.get(f"/v1/admin/keys/{key['id']}", headers=bearer(BOOTSTRAP))
    assert inspected.status_code == 200
    assert inspected.json() == key
    listed = client.get("/v1/admin/keys", headers=bearer(BOOTSTRAP))
    assert [k["name"] for k in listed.json()["keys"]] == ["bootstrap-admin", "invoice-app"]
    assert secret not in inspected.text + listed.text


def test_a_key_without_admin_scope_cannot_manage_keys(client):
    secret = create_key(client, "reader", ["parse", "read", "delete"])["token"]
    target = create_key(client, "target", ["read"])["key"]["id"]

    for method, path in [
        ("GET", "/v1/admin/keys"),
        ("POST", "/v1/admin/keys"),
        ("GET", "/v1/admin/key-limits"),
        ("GET", f"/v1/admin/keys/{target}"),
        ("PATCH", f"/v1/admin/keys/{target}"),
        ("POST", f"/v1/admin/keys/{target}/rotate"),
        ("POST", f"/v1/admin/keys/{target}/revoke"),
    ]:
        response = client.request(
            method, path, json={"name": "x", "scopes": ["admin"]}, headers=bearer(secret)
        )
        assert response.status_code == 403, (method, path)
        assert response.json()["error"]["code"] == "insufficient_scope"


@pytest.fixture
def scoped_client(settings):
    """The API plus one probe route per scope, guarded the way job routes are."""
    app = create_app(settings)
    for scope in Scope:

        def probe(key: Annotated[ApiKey, require_scope(scope)]) -> dict[str, str]:
            return {"prefix": key.prefix}

        app.add_api_route(f"/probe/{scope.value}", probe, methods=["GET"])
    with TestClient(app) as test_client:
        yield test_client


@pytest.mark.parametrize(
    ("granted", "allowed"),
    [
        (["parse"], {"parse"}),
        (["read"], {"read"}),
        (["delete"], {"delete"}),
        (["read", "delete"], {"read", "delete"}),
        (["admin"], {"parse", "read", "delete", "admin"}),
    ],
)
def test_scopes_are_enforced_and_admin_implies_all(scoped_client, granted, allowed):
    created = create_key(scoped_client, "app", granted)

    for scope in ["parse", "read", "delete", "admin"]:
        response = scoped_client.get(f"/probe/{scope}", headers=bearer(created["token"]))
        if scope in allowed:
            assert response.status_code == 200, scope
            assert response.json() == {"prefix": created["key"]["prefix"]}
        else:
            assert response.status_code == 403, scope
            assert response.json()["error"] == {
                "code": "insufficient_scope",
                "message": f"This operation requires the `{scope}` scope.",
            }


def test_rotation_issues_a_new_secret_and_the_old_one_stops_working(scoped_client):
    created = create_key(scoped_client, "agent", ["read"])
    old_secret, key = created["token"], created["key"]

    response = scoped_client.post(
        f"/v1/admin/keys/{key['id']}/rotate", headers=bearer(BOOTSTRAP)
    )

    assert response.status_code == 200
    rotated = response.json()
    new_secret = rotated["token"]
    assert new_secret != old_secret
    assert rotated["key"]["id"] == key["id"]
    assert rotated["key"]["name"] == "agent"
    assert rotated["key"]["scopes"] == ["read"]
    assert rotated["key"]["prefix"] == key["prefix"]
    assert new_secret.startswith(f"ocrd_{key['prefix']}_")
    assert rotated["key"]["rotated_at"] is not None
    old = scoped_client.get("/probe/read", headers=bearer(old_secret))
    assert old.status_code == 401
    assert old.json()["error"]["code"] == "invalid_api_key"
    assert scoped_client.get("/probe/read", headers=bearer(new_secret)).status_code == 200


def test_revocation_blocks_authentication_immediately_but_keeps_the_key(scoped_client):
    created = create_key(scoped_client, "agent", ["read"])
    secret, key = created["token"], created["key"]
    assert scoped_client.get("/probe/read", headers=bearer(secret)).status_code == 200

    response = scoped_client.post(
        f"/v1/admin/keys/{key['id']}/revoke", headers=bearer(BOOTSTRAP)
    )

    assert response.status_code == 200
    revoked = response.json()
    assert revoked["revoked_at"] is not None
    assert {k: v for k, v in revoked.items() if k != "revoked_at"} == {
        k: v for k, v in key.items() if k != "revoked_at"
    }
    rejected = scoped_client.get("/probe/read", headers=bearer(secret))
    assert rejected.status_code == 401
    assert rejected.headers["WWW-Authenticate"] == "Bearer"
    assert rejected.json()["error"]["code"] == "api_key_revoked"
    inspected = scoped_client.get(f"/v1/admin/keys/{key['id']}", headers=bearer(BOOTSTRAP))
    assert inspected.json() == revoked
    listed = scoped_client.get("/v1/admin/keys", headers=bearer(BOOTSTRAP)).json()["keys"]
    assert revoked in listed


def test_revoking_twice_keeps_the_first_revocation_time(client):
    key = create_key(client, "agent", ["read"])["key"]
    first = client.post(f"/v1/admin/keys/{key['id']}/revoke", headers=bearer(BOOTSTRAP))

    again = client.post(f"/v1/admin/keys/{key['id']}/revoke", headers=bearer(BOOTSTRAP))

    assert again.status_code == 200
    assert again.json() == first.json()


def test_a_revoked_key_cannot_be_rotated_back_to_life(client):
    created = create_key(client, "agent", ["admin"])
    key_id = created["key"]["id"]
    client.post(f"/v1/admin/keys/{key_id}/revoke", headers=bearer(BOOTSTRAP))

    response = client.post(f"/v1/admin/keys/{key_id}/rotate", headers=bearer(BOOTSTRAP))

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "cannot_rotate_revoked_key"
    assert client.get("/v1/admin/keys", headers=bearer(created["token"])).status_code == 401


def test_keys_cannot_be_deleted(client):
    key = create_key(client, "agent", ["read"])["key"]

    response = client.delete(f"/v1/admin/keys/{key['id']}", headers=bearer(BOOTSTRAP))

    assert response.status_code == 405
    assert client.get(f"/v1/admin/keys/{key['id']}", headers=bearer(BOOTSTRAP)).status_code == 200


def test_the_last_active_admin_key_cannot_be_revoked(client):
    [bootstrap] = client.get("/v1/admin/keys", headers=bearer(BOOTSTRAP)).json()["keys"]

    response = client.post(
        f"/v1/admin/keys/{bootstrap['id']}/revoke", headers=bearer(BOOTSTRAP)
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "last_admin_key"
    second = create_key(client, "second-admin", ["admin"])["token"]
    response = client.post(f"/v1/admin/keys/{bootstrap['id']}/revoke", headers=bearer(second))
    assert response.status_code == 200
    assert client.get("/v1/admin/keys", headers=bearer(BOOTSTRAP)).status_code == 401


def test_admin_changes_a_keys_name_and_scopes_and_they_apply_at_once(scoped_client):
    created = create_key(scoped_client, "agent", ["read"])
    secret, key_id = created["token"], created["key"]["id"]

    response = scoped_client.patch(
        f"/v1/admin/keys/{key_id}",
        json={"name": "ingest-agent", "scopes": ["parse"]},
        headers=bearer(BOOTSTRAP),
    )

    assert response.status_code == 200
    assert response.json()["name"] == "ingest-agent"
    assert response.json()["scopes"] == ["parse"]
    assert scoped_client.get("/probe/parse", headers=bearer(secret)).status_code == 200
    assert scoped_client.get("/probe/read", headers=bearer(secret)).status_code == 403


def test_the_last_active_admin_key_cannot_lose_its_admin_scope(client):
    [bootstrap] = client.get("/v1/admin/keys", headers=bearer(BOOTSTRAP)).json()["keys"]

    response = client.patch(
        f"/v1/admin/keys/{bootstrap['id']}", json={"scopes": ["read"]}, headers=bearer(BOOTSTRAP)
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "last_admin_key"
    renamed = client.patch(
        f"/v1/admin/keys/{bootstrap['id']}", json={"name": "ops"}, headers=bearer(BOOTSTRAP)
    )
    assert renamed.json()["name"] == "ops"
    assert renamed.json()["scopes"] == ["admin"]


@pytest.mark.parametrize(
    "key_id",
    ["key_missing", "key_0123456789abcdef", "key_%00"],  # PostgreSQL rejects NUL
    ids=["malformed", "unknown", "nul"],
)
def test_managing_an_unknown_key_returns_404(client, key_id):
    for method, path in [
        ("GET", f"/v1/admin/keys/{key_id}"),
        ("POST", f"/v1/admin/keys/{key_id}/rotate"),
        ("POST", f"/v1/admin/keys/{key_id}/revoke"),
        ("PATCH", f"/v1/admin/keys/{key_id}"),
    ]:
        response = client.request(method, path, json={"name": "x"}, headers=bearer(BOOTSTRAP))
        assert response.status_code == 404, (method, path)
        assert response.json()["error"]["code"] == "api_key_not_found"


@pytest.mark.parametrize(
    "body",
    [
        {"name": "x", "scopes": []},
        {"name": "x", "scopes": ["write"]},
        {"name": "", "scopes": ["read"]},
        {"scopes": ["read"]},
    ],
    ids=["no-scopes", "unknown-scope", "empty-name", "missing-name"],
)
def test_creating_a_key_requires_a_name_and_known_scopes(client, body):
    response = client.post("/v1/admin/keys", json=body, headers=bearer(BOOTSTRAP))

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"


def test_openapi_documents_bearer_key_auth_and_admin_key_operations(client):
    document = client.get("/openapi.json").json()

    scheme = document["components"]["securitySchemes"]["ApiKey"]
    assert (scheme["type"], scheme["scheme"]) == ("http", "bearer")
    assert scheme["bearerFormat"] == "ocrd_<prefix>_<secret>"
    operations = {
        (method.upper(), path): operation
        for path, item in document["paths"].items()
        if path.startswith("/v1/admin/")
        for method, operation in item.items()
    }
    assert set(operations) == {
        ("GET", "/v1/admin/keys"),
        ("POST", "/v1/admin/keys"),
        ("GET", "/v1/admin/key-limits"),
        ("GET", "/v1/admin/keys/{key_id}"),
        ("PATCH", "/v1/admin/keys/{key_id}"),
        ("POST", "/v1/admin/keys/{key_id}/rotate"),
        ("POST", "/v1/admin/keys/{key_id}/revoke"),
    }
    for operation in operations.values():
        assert operation["security"] == [{"ApiKey": ["admin"]}]
        for status in ("401", "403"):
            assert status in operation["responses"]
    assert "tenant" not in str(document).lower()


@pytest.fixture
def start(storage_dir):
    """Start the API from environment variables, as a new process would."""

    def start(database_url: str, environ: dict[str, str] | None = None) -> TestClient:
        env = {"OCRD_DATABASE_URL": database_url, "OCRD_BOOTSTRAP_ADMIN_KEY": BOOTSTRAP}
        required = {"OCRD_STORAGE_DIR": str(storage_dir), "OCRD_REDIS_URL": "redis://unused.invalid"}
        env = required | (env if environ is None else environ)
        return TestClient(create_app(ApiSettings.from_env(env)))

    return start


def test_bootstrap_key_is_seeded_from_the_environment_once_across_restarts(start, database_url):
    with start(database_url) as first:
        create_key(first, "app", ["read"])
    with start(database_url) as second:
        keys = second.get("/v1/admin/keys", headers=bearer(BOOTSTRAP)).json()["keys"]

    assert [k["name"] for k in keys] == ["bootstrap-admin", "app"]


def test_restarting_does_not_unrevoke_the_bootstrap_key(start, database_url):
    with start(database_url) as first:
        [bootstrap] = first.get("/v1/admin/keys", headers=bearer(BOOTSTRAP)).json()["keys"]
        other = create_key(first, "ops", ["admin"])["token"]
        first.post(f"/v1/admin/keys/{bootstrap['id']}/revoke", headers=bearer(other))

    with start(database_url) as second:
        response = second.get("/v1/admin/keys", headers=bearer(BOOTSTRAP))

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "api_key_revoked"


def test_restarting_after_rotating_the_bootstrap_key_does_not_restore_the_old_token(
    start, database_url,
):
    with start(database_url) as first:
        [bootstrap] = first.get("/v1/admin/keys", headers=bearer(BOOTSTRAP)).json()["keys"]
        rotated = first.post(
            f"/v1/admin/keys/{bootstrap['id']}/rotate", headers=bearer(BOOTSTRAP)
        ).json()

    with start(database_url) as second:
        old = second.get("/v1/admin/keys", headers=bearer(BOOTSTRAP))
        keys = second.get("/v1/admin/keys", headers=bearer(rotated["token"])).json()["keys"]

    assert old.status_code == 401
    assert [k["id"] for k in keys] == [bootstrap["id"]]


def test_a_bootstrap_value_whose_prefix_is_stored_with_another_secret_is_not_seeded(
    start, database_url, caplog
):
    with start(database_url):
        pass
    clash = "ocrd_0123456789ab_" + "D" * 43
    env = {"OCRD_DATABASE_URL": database_url, "OCRD_BOOTSTRAP_ADMIN_KEY": clash}

    with start(database_url, env) as client:
        response = client.get("/v1/admin/keys", headers=bearer(clash))
        keys = client.get("/v1/admin/keys", headers=bearer(BOOTSTRAP)).json()["keys"]

    assert response.status_code == 401
    assert len(keys) == 1
    assert "Bootstrap admin key was not seeded" in caplog.text
    assert clash not in caplog.text


def test_without_a_bootstrap_key_no_key_exists(start, database_url):
    with start(database_url, {"OCRD_DATABASE_URL": database_url}) as client:
        response = client.get("/v1/admin/keys", headers=bearer(BOOTSTRAP))

    assert response.status_code == 401


@pytest.mark.parametrize(
    ("environ", "message"),
    [
        ({}, "OCRD_DATABASE_URL"),
        (
            {
                "OCRD_DATABASE_URL": "sqlite://",
                "OCRD_REDIS_URL": "redis://unused.invalid",
                "OCRD_STORAGE_DIR": "unused",
                "OCRD_BOOTSTRAP_ADMIN_KEY": "hunter2",
            },
            "ocrd-v2 keys token",
        ),
        (
            {
                "OCRD_DATABASE_URL": "nosuchdb://x",
                "OCRD_REDIS_URL": "redis://unused.invalid",
                "OCRD_STORAGE_DIR": "unused",
            },
            "OCRD_DATABASE_URL",
        ),
        ({"OCRD_DATABASE_URL": "sqlite://", "OCRD_STORAGE_DIR": "unused"}, "OCRD_REDIS_URL"),
        (
            {"OCRD_DATABASE_URL": "sqlite://", "OCRD_REDIS_URL": "redis://unused.invalid"},
            "OCRD_STORAGE_DIR",
        ),
    ],
    ids=["no-database", "malformed-bootstrap", "bad-database-url", "no-redis", "no-storage"],
)
def test_invalid_configuration_stops_startup(environ, message):
    with pytest.raises(ConfigurationError, match=message):
        create_app(ApiSettings.from_env(environ))


def test_settings_repr_hides_secrets():
    settings = ApiSettings(
        database_url="postgresql+psycopg://ocrd:hunter2@db/ocrd",
        redis_url="redis://:hunter2@queue",
        storage=Path("storage"),
        bootstrap_admin_key=BOOTSTRAP,
    )

    assert "hunter2" not in repr(settings)
    assert BOOTSTRAP not in repr(settings)


def test_cli_token_can_be_used_as_the_bootstrap_admin_key(start, database_url, capsys):
    assert main(["keys", "token"]) == 0
    token = capsys.readouterr().out.strip()

    env = {"OCRD_DATABASE_URL": database_url, "OCRD_BOOTSTRAP_ADMIN_KEY": token}
    with start(database_url, env) as client:
        response = client.get("/v1/admin/keys", headers=bearer(token))

    assert response.status_code == 200
    assert response.json()["keys"][0]["name"] == "bootstrap-admin"


def test_cli_create_admin_seeds_an_admin_key_the_api_accepts(start, database_url, monkeypatch, capsys):
    monkeypatch.setenv("OCRD_DATABASE_URL", database_url)

    assert main(["keys", "create-admin", "--name", "ops"]) == 0
    token = capsys.readouterr().out.strip().splitlines()[-1]

    with start(database_url, {"OCRD_DATABASE_URL": database_url}) as client:
        response = client.get("/v1/admin/keys", headers=bearer(token))
    assert response.status_code == 200
    [key] = response.json()["keys"]
    assert (key["name"], key["scopes"]) == ("ops", ["admin"])


def test_cli_create_admin_needs_a_database(monkeypatch, capsys):
    monkeypatch.delenv("OCRD_DATABASE_URL", raising=False)

    assert main(["keys", "create-admin"]) == 1
    assert "OCRD_DATABASE_URL" in capsys.readouterr().err


def test_cli_create_admin_reads_its_database_from_an_env_file(
    start, tmp_path, database_url, clean_environ, capsys
):
    env_file = write_env_file(tmp_path / ".env", OCRD_DATABASE_URL=database_url)

    assert main(["keys", "create-admin", "--env-file", str(env_file)]) == 0
    token = capsys.readouterr().out.strip()

    with start(database_url, {"OCRD_DATABASE_URL": database_url}) as client:
        assert client.get("/v1/admin/keys", headers=bearer(token)).status_code == 200


def test_the_environment_takes_precedence_over_the_env_file(
    start, tmp_path, database_url, clean_environ, capsys
):
    elsewhere = f"sqlite:///{(tmp_path / 'other.db').as_posix()}"
    env_file = write_env_file(tmp_path / ".env", OCRD_DATABASE_URL=elsewhere)
    os.environ["OCRD_DATABASE_URL"] = database_url

    assert main(["keys", "create-admin", "--env-file", str(env_file)]) == 0
    token = capsys.readouterr().out.strip()

    with start(database_url, {"OCRD_DATABASE_URL": database_url}) as client:
        assert client.get("/v1/admin/keys", headers=bearer(token)).status_code == 200
    assert not (tmp_path / "other.db").exists()


def test_serve_seeds_the_bootstrap_key_from_an_env_file(
    tmp_path, database_url, storage_dir, clean_environ, monkeypatch
):
    env_file = write_env_file(
        tmp_path / ".env",
        OCRD_DATABASE_URL=database_url,
        OCRD_REDIS_URL="redis://unused.invalid",
        OCRD_STORAGE_DIR=str(storage_dir),
        OCRD_BOOTSTRAP_ADMIN_KEY=BOOTSTRAP,
    )
    served = []
    monkeypatch.setattr("uvicorn.run", lambda app, **options: served.append(app))

    assert main(["serve", "--env-file", str(env_file)]) == 0

    with TestClient(served[0]) as client:
        assert client.get("/v1/admin/keys", headers=bearer(BOOTSTRAP)).status_code == 200


def test_a_missing_env_file_is_an_error(tmp_path, clean_environ, capsys):
    missing = tmp_path / "missing.env"

    assert main(["keys", "create-admin", "--env-file", str(missing)]) == 1
    assert str(missing) in capsys.readouterr().err


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Basic dXNlcjpwYXNz"},
        bearer("not-an-ocrd-key"),
        bearer("ocrd_0123456789ab_" + "C" * 43),
        bearer("ocrd_ffffffffffff_" + "B" * 43),
    ],
    ids=["missing", "not-bearer", "malformed", "wrong-secret", "unknown-prefix"],
)
def test_requests_without_a_valid_key_are_unauthorized(client, headers):
    response = client.get("/v1/admin/keys", headers=headers)

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert response.json()["error"]["code"] == "invalid_api_key"
