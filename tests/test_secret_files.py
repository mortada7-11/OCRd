"""Secrets that the services read from files, as Compose and Kubernetes provide them."""

from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest
from api_helpers import BOOTSTRAP
from sqlalchemy import make_url

from ocrd_v2 import PaddleOCREngine
from ocrd_v2.api import ApiSettings
from ocrd_v2.database import connect, database_url_from_env
from ocrd_v2.errors import ConfigurationError, EngineUnavailableError
from ocrd_v2.job_queue import connect_redis
from ocrd_v2.web import WebSettings

API = {
    "OCRD_DATABASE_URL": "postgresql+psycopg://ocrd@postgres/ocrd",
    "OCRD_REDIS_URL": "redis://valkey:6379/0",
    "OCRD_STORAGE_DIR": "unused",
}
WEB = {"OCRD_WEB_API_URL": "http://api:8000"}


@pytest.fixture
def secret_file(tmp_path):
    def secret_file(name: str, content: str) -> str:
        path = tmp_path / name
        path.write_text(content, encoding="utf-8", newline="")
        return str(path)

    return secret_file


@pytest.mark.parametrize("ending", ["", "\n", "\r\n"])
def test_the_bootstrap_key_can_come_from_a_file(secret_file, ending):
    environ = API | {"OCRD_BOOTSTRAP_ADMIN_KEY_FILE": secret_file("key", BOOTSTRAP + ending)}

    settings = ApiSettings.from_env(environ)

    assert settings.bootstrap_admin_key == BOOTSTRAP


def test_an_emptied_bootstrap_key_file_means_that_there_is_none(secret_file):
    """So that an operator can remove the token after the first start and keep the deployment."""
    environ = API | {"OCRD_BOOTSTRAP_ADMIN_KEY_FILE": secret_file("key", "\n")}

    assert ApiSettings.from_env(environ).bootstrap_admin_key is None


def test_the_web_ui_reads_its_key_and_password_from_files(secret_file):
    settings = WebSettings.from_env(
        WEB
        | {
            "OCRD_WEB_API_KEY_FILE": secret_file("key", BOOTSTRAP + "\n"),
            "OCRD_WEB_ADMIN_PASSWORD_FILE": secret_file("password", " spaces  count \n"),
        }
    )

    assert settings.api_key == BOOTSTRAP
    assert settings.admin_password == " spaces  count "


@pytest.mark.parametrize(("content", "sent"), [("vllm-secret\n", "Bearer vllm-secret"), ("", None)])
def test_the_vllm_key_can_come_from_a_file(secret_file, monkeypatch, content, sent):
    """The file is empty for the server of the Compose stack, which asks for no key."""
    received = []

    class Server(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            received.append(self.headers.get("Authorization"))
            self.send_error(503)

        def log_message(self, *_: object) -> None:
            pass

    monkeypatch.setattr("ocrd_v2.paddle_engine._check_packages", lambda: None)
    monkeypatch.delenv("OCRD_VLLM_API_KEY", raising=False)
    monkeypatch.setenv("OCRD_VLLM_API_KEY_FILE", secret_file("key", content))
    with HTTPServer(("127.0.0.1", 0), Server) as server:
        Thread(target=server.handle_request, daemon=True).start()
        monkeypatch.setenv("OCRD_VLLM_URL", f"http://127.0.0.1:{server.server_port}/v1")

        with pytest.raises(EngineUnavailableError, match="cannot verify the vLLM server"):
            PaddleOCREngine.from_env().check()

    assert received == [sent]


@pytest.mark.parametrize("variable", ["OCRD_DATABASE_PASSWORD", "OCRD_DATABASE_PASSWORD_FILE"])
def test_the_database_password_can_be_given_apart_from_the_url(secret_file, variable):
    password = "p@ss/w:rd%"
    value = secret_file("password", password + "\n") if variable.endswith("_FILE") else password

    url = make_url(database_url_from_env(API | {variable: value}))

    assert (url.username, url.password, url.host, url.database) == (
        "ocrd", password, "postgres", "ocrd",
    )


def test_a_url_with_its_own_password_is_used_as_it_is():
    url = "postgresql+psycopg://ocrd:secret@postgres/ocrd?connect_timeout=5"

    assert database_url_from_env({"OCRD_DATABASE_URL": url}) == url


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+psycopg://ocrd:p%40ss/w?rd#1@postgres/ocrd",
        "postgresql+psycopg://ocrd@server:secret@postgres/ocrd",
        "postgresql+psycopg://ocrd@postgres/ocrd?application_name=ocr@home",
        "postgresql+psycopg://ocrd:secret@postgres/ocrd?sslmode=require&sslcert=/etc/ocr@home.crt",
        "postgresql+psycopg://ocrd:secret@/ocrd?host=/var/run/postgresql",
        "postgresql+psycopg://ocrd:secret@[::1]:5432/ocrd",
        "sqlite:///data/ocrd@home.db",
    ],
)
def test_other_urls_with_an_at_sign_or_a_slash_are_still_accepted(url):
    pytest.importorskip("psycopg")

    assert connect(url).url == make_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "redis://:p%2Fss@redis:6379/0",
        "redis://:p@ss@redis:6379/0",
        "redis://redis:6379/0?password=p@ss",
        "unix://:secret@/run/ocrd@home/redis.sock",
        "unix:///run/ocrd@home/redis.sock?db=1",
        "rediss://:secret@[::1]:6380/0?ssl_ca_certs=/etc/ocr@home.crt",
    ],
)
def test_queue_urls_with_an_at_sign_that_work_are_still_accepted(url):
    connect_redis(url, connect_seconds=1, reply_seconds=1)


def test_two_database_passwords_are_refused_without_repeating_them():
    environ = {
        "OCRD_DATABASE_URL": "postgresql+psycopg://ocrd:hunter2@postgres/ocrd",
        "OCRD_DATABASE_PASSWORD": "hunter3",
    }

    with pytest.raises(ConfigurationError, match="OCRD_DATABASE_PASSWORD") as refused:
        database_url_from_env(environ)

    assert "hunter" not in str(refused.value)


def test_a_malformed_url_is_reported_with_a_separate_password():
    environ = {"OCRD_DATABASE_URL": "not a url", "OCRD_DATABASE_PASSWORD": "hunter2"}

    with pytest.raises(ConfigurationError, match="OCRD_DATABASE_URL"):
        database_url_from_env(environ)


def test_a_secret_given_twice_is_refused(secret_file):
    environ = API | {
        "OCRD_BOOTSTRAP_ADMIN_KEY": BOOTSTRAP,
        "OCRD_BOOTSTRAP_ADMIN_KEY_FILE": secret_file("key", BOOTSTRAP),
    }

    with pytest.raises(ConfigurationError, match="OCRD_BOOTSTRAP_ADMIN_KEY_FILE"):
        ApiSettings.from_env(environ)


def test_a_secret_file_that_cannot_be_read_is_reported(tmp_path):
    environ = API | {"OCRD_BOOTSTRAP_ADMIN_KEY_FILE": str(tmp_path / "missing")}

    with pytest.raises(ConfigurationError, match="OCRD_BOOTSTRAP_ADMIN_KEY_FILE"):
        ApiSettings.from_env(environ)


def test_empty_variables_count_as_unset():
    """Compose passes a variable that has no value as an empty one."""
    environ = API | {
        "OCRD_BOOTSTRAP_ADMIN_KEY": "",
        "OCRD_BOOTSTRAP_ADMIN_KEY_FILE": "",
        "OCRD_DATABASE_PASSWORD": "",
        "OCRD_DATABASE_PASSWORD_FILE": "",
    }

    settings = ApiSettings.from_env(environ)

    assert settings.bootstrap_admin_key is None
    assert settings.database_url == API["OCRD_DATABASE_URL"]
