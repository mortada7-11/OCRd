"""HTTP contract tests for upload sessions: create, transfer, finalize."""

import asyncio
import hashlib
import io
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest
from api_helpers import BOOTSTRAP, bearer, create_key
from fastapi.testclient import TestClient
from PIL import Image

from ocrd_v2.api import create_app
from ocrd_v2.limits import IngestLimits
from ocrd_v2.storage import LocalStorage

FIXTURES = Path(__file__).parent / "fixtures" / "ingestion"


def png(color: str = "white") -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (40, 30), color).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def parse_headers(client):
    return bearer(create_key(client, "invoice-app", ["parse"])["token"])


def create_upload(client, headers, content: bytes, **overrides):
    body = {
        "filename": "scan.png",
        "size_bytes": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
    } | overrides
    return client.post("/v1/uploads", json=body, headers=headers)


def start_upload(client, headers, content: bytes, **overrides) -> str:
    """Create an upload session for ``content`` and return its ID."""
    response = create_upload(client, headers, content, **overrides)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def send(client, headers, upload_id: str, content):
    return client.put(f"/v1/uploads/{upload_id}/content", content=content, headers=headers)


def finalize(client, headers, upload_id: str):
    return client.post(f"/v1/uploads/{upload_id}/finalize", headers=headers)


def stored(storage_dir) -> dict[str, bytes]:
    """Every object in local storage, by key."""
    return {
        path.relative_to(storage_dir).as_posix(): path.read_bytes()
        for path in storage_dir.rglob("*")
        if path.is_file()
    }


def test_a_verified_upload_becomes_a_source_document(client, parse_headers, storage_dir):
    content = png()

    created = create_upload(client, parse_headers, content)
    assert created.status_code == 201
    upload = created.json()
    assert upload["id"].startswith("upl_")
    assert upload["size_bytes"] == len(content)
    assert upload["sha256"] == hashlib.sha256(content).hexdigest()
    assert upload["filename"] == "scan.png"

    assert send(client, parse_headers, upload["id"], content).status_code == 204
    assert stored(storage_dir) == {f"quarantine/uploads/{upload['id']}": content}

    finalized = finalize(client, parse_headers, upload["id"])
    assert finalized.status_code == 200
    source = finalized.json()
    assert source["id"].startswith("src_")
    assert source["sha256"] == hashlib.sha256(content).hexdigest()
    assert source["size_bytes"] == len(content)
    assert source["mime"] == "image/png"
    assert source["filename"] == "scan.png"
    assert stored(storage_dir) == {f"documents/source/{source['id']}": content}


def error_of(response, status: int) -> dict:
    assert response.status_code == status, response.text
    return response.json()["error"]


def assert_nothing_promoted(storage_dir) -> None:
    assert [key for key in stored(storage_dir) if key.startswith("documents/")] == []


def test_finalizing_before_sending_content_is_refused(client, parse_headers, storage_dir):
    upload_id = start_upload(client, parse_headers, png())

    error = error_of(finalize(client, parse_headers, upload_id), 409)

    assert error["code"] == "upload_content_missing"
    assert "send the file" in error["message"]
    assert_nothing_promoted(storage_dir)


def test_a_truncated_transfer_fails_the_size_check(client, parse_headers, storage_dir):
    content = png()
    upload_id = start_upload(client, parse_headers, content)
    send(client, parse_headers, upload_id, content[:-5])

    error = error_of(finalize(client, parse_headers, upload_id), 422)

    assert error["code"] == "upload_size_mismatch"
    assert f"{len(content) - 5} bytes" in error["message"]
    assert f"{len(content)} bytes" in error["message"]
    assert_nothing_promoted(storage_dir)


def test_altered_content_fails_the_checksum(client, parse_headers, storage_dir):
    content = png()
    altered = content[:-1] + bytes([content[-1] ^ 1])
    upload_id = start_upload(client, parse_headers, content)
    send(client, parse_headers, upload_id, altered)

    error = error_of(finalize(client, parse_headers, upload_id), 422)

    assert error["code"] == "upload_checksum_mismatch"
    assert hashlib.sha256(altered).hexdigest() in error["message"]
    assert_nothing_promoted(storage_dir)


def test_content_can_be_sent_again_after_a_failed_finalize(client, parse_headers, storage_dir):
    content = png()
    upload_id = start_upload(client, parse_headers, content)
    send(client, parse_headers, upload_id, content[:-5])
    assert finalize(client, parse_headers, upload_id).status_code == 422

    assert send(client, parse_headers, upload_id, content).status_code == 204
    finalized = finalize(client, parse_headers, upload_id)

    assert finalized.status_code == 200
    assert stored(storage_dir) == {f"documents/source/{finalized.json()['id']}": content}


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (b"plain text, not a document", "unsupported_input"),
        (b"GIF89a" + bytes(20), "unsupported_input"),
        ((FIXTURES / "office-fr-ar.docx").read_bytes()[:-400], "invalid_input"),
        ((FIXTURES / "hostile" / "password.docx").read_bytes(), "encrypted_input"),
    ],
    ids=["text", "gif", "truncated-docx", "password-protected"],
)
def test_content_that_cannot_be_parsed_is_rejected_whatever_its_name(
    client, parse_headers, storage_dir, content, code
):
    upload_id = start_upload(client, parse_headers, content, filename="scan.pdf")
    send(client, parse_headers, upload_id, content)

    error = error_of(finalize(client, parse_headers, upload_id), 422)

    assert error["code"] == code
    assert error["message"]
    assert_nothing_promoted(storage_dir)


@pytest.fixture
def small_client(settings):
    """The API with a 1,000-byte file size limit."""
    app = create_app(replace(settings, limits=IngestLimits(max_file_bytes=1000)))
    with TestClient(app) as test_client:
        yield test_client


def test_a_file_over_the_size_limit_is_refused_before_it_is_sent(small_client):
    headers = bearer(BOOTSTRAP)

    error = error_of(create_upload(small_client, headers, bytes(1001)), 413)

    assert error["code"] == "file_too_large"
    assert create_upload(small_client, headers, bytes(1000)).status_code == 201


def test_a_transfer_longer_than_declared_is_refused_and_not_stored(
    client, parse_headers, storage_dir
):
    content = png()
    upload_id = start_upload(client, parse_headers, content)

    error = error_of(send(client, parse_headers, upload_id, content + b"x"), 422)

    assert error["code"] == "upload_size_mismatch"
    assert f"{len(content)} bytes" in error["message"]
    assert stored(storage_dir) == {}


def test_a_refused_transfer_keeps_the_content_sent_before(client, parse_headers):
    content = png()
    upload_id = start_upload(client, parse_headers, content)
    send(client, parse_headers, upload_id, content)

    assert send(client, parse_headers, upload_id, content + b"x").status_code == 422

    assert finalize(client, parse_headers, upload_id).status_code == 200


@pytest.mark.parametrize(
    "overrides",
    [
        {"size_bytes": 0},
        {"size_bytes": -1},
        {"size_bytes": None},
        {"sha256": "abc"},
        {"sha256": None},
        {"filename": ""},
        {"filename": "a\u0000b.pdf"},
        {"filename": "x" * 256},
    ],
    ids=["empty", "negative", "no-size", "bad-hash", "no-hash", "empty-name", "control-char", "long-name"],
)
def test_an_invalid_declaration_is_refused(client, parse_headers, overrides):
    error = error_of(create_upload(client, parse_headers, png(), **overrides), 422)

    assert error["code"] == "invalid_request"


def test_the_filename_is_optional_and_the_checksum_may_be_upper_case(client, parse_headers):
    content = png()
    digest = hashlib.sha256(content).hexdigest()
    upload_id = start_upload(client, parse_headers, content, filename=None, sha256=digest.upper())
    send(client, parse_headers, upload_id, content)

    source = finalize(client, parse_headers, upload_id).json()

    assert source["filename"] is None
    assert source["sha256"] == digest


def test_filenames_never_reach_object_keys_or_the_type_check(client, parse_headers, storage_dir):
    content = png()
    name = "../../etc/\u062a\u0642\u0631\u064a\u0631 final.docx"
    upload_id = start_upload(client, parse_headers, content, filename=name)
    send(client, parse_headers, upload_id, content)

    source = finalize(client, parse_headers, upload_id).json()

    assert source["filename"] == name
    assert source["mime"] == "image/png"
    assert set(stored(storage_dir)) == {f"documents/source/{source['id']}"}


def test_uploads_require_the_parse_scope(client, parse_headers, storage_dir):
    content = png()
    upload_id = start_upload(client, parse_headers, content)
    reader = bearer(create_key(client, "reader", ["read", "delete"])["token"])

    for headers, status, code in [
        (reader, 403, "insufficient_scope"),
        ({}, 401, "invalid_api_key"),
    ]:
        for response in [
            create_upload(client, headers, content),
            send(client, headers, upload_id, content),
            finalize(client, headers, upload_id),
        ]:
            assert error_of(response, status)["code"] == code
    assert stored(storage_dir) == {}


def test_another_keys_upload_does_not_exist_except_for_admins(client, parse_headers, storage_dir):
    content = png()
    upload_id = start_upload(client, parse_headers, content)
    other = bearer(create_key(client, "other-app", ["parse"])["token"])

    assert error_of(send(client, other, upload_id, content), 404)["code"] == "upload_not_found"
    assert stored(storage_dir) == {}
    send(client, parse_headers, upload_id, content)
    assert error_of(finalize(client, other, upload_id), 404)["code"] == "upload_not_found"
    assert_nothing_promoted(storage_dir)

    assert finalize(client, bearer(BOOTSTRAP), upload_id).status_code == 200


def test_an_unknown_upload_is_not_found(client, parse_headers):
    for upload_id in ["upl_missing", "upl_" + "0" * 32, "upl_%00"]:  # PostgreSQL rejects NUL
        for response in [
            send(client, parse_headers, upload_id, b"x"),
            finalize(client, parse_headers, upload_id),
        ]:
            assert error_of(response, 404)["code"] == "upload_not_found"


def test_finalizing_again_returns_the_same_source(client, parse_headers, storage_dir):
    content = png()
    upload_id = start_upload(client, parse_headers, content)
    send(client, parse_headers, upload_id, content)

    first = finalize(client, parse_headers, upload_id)
    second = finalize(client, parse_headers, upload_id)

    assert second.status_code == 200
    assert second.json() == first.json()
    assert len(stored(storage_dir)) == 1


def test_a_finalized_upload_accepts_no_more_content(client, parse_headers, storage_dir):
    content = png()
    upload_id = start_upload(client, parse_headers, content)
    send(client, parse_headers, upload_id, content)
    source = finalize(client, parse_headers, upload_id).json()

    error = error_of(send(client, parse_headers, upload_id, content), 409)

    assert error["code"] == "upload_finalized"
    assert source["id"] in error["message"]
    assert set(stored(storage_dir)) == {f"documents/source/{source['id']}"}


class HookedStorage(LocalStorage):
    """Local storage that runs an action once, just before a chosen operation on a key prefix."""

    def __init__(self, root):
        super().__init__(root)
        self._hooks = {}

    def before(self, operation: str, prefix: str, action) -> None:
        self._hooks[operation, prefix] = action

    def _run(self, operation: str, key: str) -> None:
        for (name, prefix), action in list(self._hooks.items()):
            if name == operation and key.startswith(prefix):
                del self._hooks[name, prefix]
                action()

    def put(self, key, content):
        self._run("put", key)
        super().put(key, content)

    def size(self, key):
        self._run("size", key)
        return super().size(key)

    def delete(self, key):
        self._run("delete", key)
        super().delete(key)


QUARANTINE = "quarantine/uploads/"
SOURCES = "documents/source/"


@pytest.fixture
def hooked(storage_dir):
    return HookedStorage(storage_dir)


@pytest.fixture
def hooked_client(settings, hooked):
    app = create_app(settings, storage=hooked)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


@pytest.fixture
def sent_upload(hooked_client):
    """An upload whose content is in quarantine, ready to finalize: its ID and content."""
    content = png()
    upload_id = start_upload(hooked_client, bearer(BOOTSTRAP), content)
    send(hooked_client, bearer(BOOTSTRAP), upload_id, content)
    return upload_id, content


def storage_failure():
    raise OSError("disk full")


def test_the_promoted_bytes_are_the_bytes_that_were_checked(
    hooked_client, hooked, sent_upload, storage_dir
):
    upload_id, content = sent_upload
    hooked.before("put", SOURCES, lambda: hooked.put(QUARANTINE + upload_id, io.BytesIO(b"junk")))

    source = finalize(hooked_client, bearer(BOOTSTRAP), upload_id).json()

    assert stored(storage_dir) == {SOURCES + source["id"]: content}


def test_finalize_can_be_retried_after_the_source_could_not_be_stored(
    hooked_client, hooked, sent_upload, storage_dir
):
    upload_id, content = sent_upload
    hooked.before("put", SOURCES, storage_failure)
    assert finalize(hooked_client, bearer(BOOTSTRAP), upload_id).status_code == 500

    retried = finalize(hooked_client, bearer(BOOTSTRAP), upload_id)

    assert retried.status_code == 200
    assert stored(storage_dir) == {SOURCES + retried.json()["id"]: content}


def test_finalize_succeeds_when_only_the_quarantine_copy_cannot_be_deleted(
    hooked_client, hooked, sent_upload, storage_dir
):
    upload_id, content = sent_upload
    hooked.before("delete", QUARANTINE, storage_failure)

    finalized = finalize(hooked_client, bearer(BOOTSTRAP), upload_id)

    assert finalized.status_code == 200
    assert stored(storage_dir)[SOURCES + finalized.json()["id"]] == content


@pytest.mark.parametrize("late_content", [None, b"junk"], ids=["promoted-away", "overwritten"])
@pytest.mark.parametrize(
    ("operation", "prefix"), [("size", QUARANTINE), ("put", SOURCES)], ids=["checking", "promoting"]
)
def test_a_finalize_overtaken_by_another_returns_its_source(
    hooked_client, hooked, sent_upload, storage_dir, operation, prefix, late_content
):
    upload_id, content = sent_upload
    winners = []

    def overtake():
        winners.append(finalize(hooked_client, bearer(BOOTSTRAP), upload_id))
        if late_content is not None:
            hooked.put(QUARANTINE + upload_id, io.BytesIO(late_content))

    hooked.before(operation, prefix, overtake)
    overtaken = finalize(hooked_client, bearer(BOOTSTRAP), upload_id)

    assert [winner.status_code for winner in winners] == [200]
    assert overtaken.status_code == 200
    assert overtaken.json() == winners[0].json()
    assert stored(storage_dir)[SOURCES + overtaken.json()["id"]] == content


def test_a_transfer_overtaken_by_finalize_is_refused_and_not_kept(
    hooked_client, hooked, sent_upload, storage_dir
):
    upload_id, content = sent_upload
    winners = []
    hooked.before(
        "put",
        QUARANTINE,
        lambda: winners.append(finalize(hooked_client, bearer(BOOTSTRAP), upload_id)),
    )

    error = error_of(send(hooked_client, bearer(BOOTSTRAP), upload_id, b"late"), 409)

    assert error["code"] == "upload_finalized"
    assert stored(storage_dir) == {SOURCES + winners[0].json()["id"]: content}


def test_a_docx_over_an_expansion_limit_is_refused(settings, storage_dir):
    content = (FIXTURES / "office-fr-ar.docx").read_bytes()
    headers = bearer(BOOTSTRAP)
    app = create_app(replace(settings, limits=IngestLimits(max_zip_entries=2)))
    with TestClient(app) as client:
        upload_id = start_upload(client, headers, content)
        send(client, headers, upload_id, content)

        error = error_of(finalize(client, headers, upload_id), 413)

    assert error["code"] == "zip_too_many_entries"
    assert_nothing_promoted(storage_dir)


def test_damage_after_a_pdf_header_is_left_for_parsing(client, parse_headers):
    """Finalize never decodes pages: that is the sandboxed workers' job."""
    content = b"%PDF-1.7 truncated"
    upload_id = start_upload(client, parse_headers, content)
    send(client, parse_headers, upload_id, content)

    finalized = finalize(client, parse_headers, upload_id)

    assert finalized.status_code == 200
    assert finalized.json()["mime"] == "application/pdf"


@pytest.mark.skipif(
    sys.platform == "win32", reason="Windows cannot replace or delete a file another thread has open"
)
def test_simultaneous_finalizes_agree_on_one_source(client, parse_headers, storage_dir):
    for shade in range(10):
        content = png(f"rgb({shade},0,0)")
        upload_id = start_upload(client, parse_headers, content)
        send(client, parse_headers, upload_id, content)

        with ThreadPoolExecutor(4) as pool:
            responses = list(
                pool.map(lambda _: finalize(client, parse_headers, upload_id), range(4))
            )

        assert [response.status_code for response in responses] == [200] * 4
        assert len({response.text for response in responses}) == 1
        assert len(stored(storage_dir)) == shade + 1


def test_a_dropped_connection_stores_nothing_and_is_not_a_server_error(
    settings, client, parse_headers, storage_dir
):
    content = png()
    upload_id = start_upload(client, parse_headers, content)
    path = f"/v1/uploads/{upload_id}/content"
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "PUT",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"authorization", parse_headers["Authorization"].encode())],
    }
    incoming = iter(
        [
            {"type": "http.request", "body": content[:10], "more_body": True},
            {"type": "http.disconnect"},
        ]
    )
    sent = []

    async def receive():
        return next(incoming)

    async def send_message(message):
        sent.append(message)

    asyncio.run(create_app(settings)(scope, receive, send_message))

    assert sent[0]["status"] == 400
    assert stored(storage_dir) == {}


def test_uploads_survive_a_restart(settings):
    content = png()
    headers = bearer(BOOTSTRAP)
    with TestClient(create_app(settings)) as first:
        upload_id = start_upload(first, headers, content)
        send(first, headers, upload_id, content)
    with TestClient(create_app(settings)) as second:
        assert finalize(second, headers, upload_id).status_code == 200


def test_openapi_documents_the_upload_flow(client):
    paths = client.get("/openapi.json").json()["paths"]
    create = paths["/v1/uploads"]["post"]
    content = paths["/v1/uploads/{upload_id}/content"]["put"]
    finish = paths["/v1/uploads/{upload_id}/finalize"]["post"]

    for operation in (create, content, finish):
        assert operation["security"] == [{"ApiKey": ["parse"]}]
        assert "`parse`" in operation["description"]
        assert {"401", "403", "422"} <= set(operation["responses"])
    assert content["requestBody"] == {
        "required": True,
        "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
    }
    documented = [
        (create, {"413": ["file_too_large"]}),
        (content, {
            "404": ["upload_not_found"],
            "409": ["upload_finalized"],
            "422": ["upload_size_mismatch"],
        }),
        (finish, {
            "404": ["upload_not_found"],
            "409": ["upload_content_missing"],
            "413": ["zip_too_large"],
            "422": [
                "upload_size_mismatch",
                "upload_checksum_mismatch",
                "unsupported_input",
                "encrypted_input",
                "invalid_input",
            ],
        }),
    ]
    for operation, statuses in documented:
        for status, codes in statuses.items():
            for code in codes:
                assert f"`{code}`" in operation["responses"][status]["description"]
