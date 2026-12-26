"""HTTP contract tests for idempotency keys: a retried submission does not start a second job."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from api_helpers import (
    BOOTSTRAP,
    bearer,
    create_key,
    error_of,
    get_job,
    png,
    scan,
    submit,
    upload_source,
)

WEBHOOK = {"url": "https://app.example/hooks/ocr", "secret": "whsec_" + "c2VjcmV0" * 4}


@pytest.fixture
def app_headers(client):
    return bearer(create_key(client, "invoice-app", ["parse", "read", "delete"])["token"])


def retry_as(headers, idempotency_key: str) -> dict[str, str]:
    return headers | {"Idempotency-Key": idempotency_key}


def job_ids(client, headers) -> list[str]:
    return [job["id"] for job in client.get("/v1/jobs", headers=headers).json()["jobs"]]


def test_a_retried_submission_returns_the_original_job(client, app_headers, new_worker):
    source_id = upload_source(client, app_headers, png())
    headers = retry_as(app_headers, "invoice-17")
    first = submit(client, headers, source_id, ["txt", "json"])
    assert first.status_code == 202

    again = submit(client, headers, source_id, ["json", "txt", "json"])

    assert again.status_code == 202
    assert again.json() == first.json()
    assert again.headers["location"] == first.headers["location"]
    assert job_ids(client, app_headers) == [first.json()["id"]]
    new_worker().run_pending()
    finished = submit(client, headers, source_id, ["txt", "json"]).json()
    assert finished == get_job(client, app_headers, first.json()["id"])
    assert finished["status"] == "completed"


@pytest.mark.parametrize(
    "change",
    [
        {"outputs": ["json"]},
        {"language_hints": ["ara"]},
        {"pdfa": True},
        {"webhook": WEBHOOK | {"url": "https://app.example/other"}},
        {"webhook": None},
    ],
    ids=["outputs", "language-hints", "pdfa", "webhook-url", "no-webhook"],
)
def test_the_same_key_with_another_request_is_refused(client, app_headers, change):
    source_id = upload_source(client, app_headers, png())
    headers = retry_as(app_headers, "invoice-17")
    request = {"outputs": ["pdf_searchable"], "webhook": WEBHOOK}
    first = submit(client, headers, source_id, **request).json()

    refused = submit(client, headers, source_id, **request | change)

    error = error_of(refused, 409)
    assert error["code"] == "idempotency_key_reused"
    assert first["id"] in error["message"]
    assert job_ids(client, app_headers) == [first["id"]]


def test_a_retry_that_uploads_the_document_again_returns_the_original_job(client, app_headers):
    """A client that lost track repeats everything, and then has another source ID."""
    headers = retry_as(app_headers, "invoice-17")
    first = submit(client, headers, upload_source(client, app_headers, png())).json()

    again = submit(client, headers, upload_source(client, app_headers, png()))

    assert (again.status_code, again.json()) == (202, first)
    assert job_ids(client, app_headers) == [first["id"]]


@pytest.mark.parametrize(
    "document",
    [(png(scan(ink="Another")), "scan.png"), (png(), "other.png"), (png(), None)],
    ids=["content", "file-name", "no-file-name"],
)
def test_the_same_key_with_another_document_is_refused(client, app_headers, document):
    headers = retry_as(app_headers, "invoice-17")
    submit(client, headers, upload_source(client, app_headers, png(), "scan.png"))

    refused = submit(client, headers, upload_source(client, app_headers, *document))

    assert error_of(refused, 409)["code"] == "idempotency_key_reused"


def test_a_retry_with_a_source_that_the_key_cannot_use_is_refused(client, app_headers):
    """Whether it holds the same document is not for this key to know."""
    other = bearer(create_key(client, "other-app", ["parse", "read"])["token"])
    headers = retry_as(app_headers, "invoice-17")
    submit(client, headers, upload_source(client, app_headers, png()))

    for source_id in (upload_source(client, other, png()), "src_" + "0" * 32, "no-source"):
        refused = submit(client, headers, source_id)
        assert error_of(refused, 409)["code"] == "idempotency_key_reused"


def test_each_api_key_has_its_own_idempotency_keys(client, app_headers):
    other = bearer(create_key(client, "other-app", ["parse", "read"])["token"])

    ids = {
        submit(client, retry_as(headers, "1"), upload_source(client, headers, png())).json()["id"]
        for headers in (app_headers, other)
    }

    assert len(ids) == 2


def test_a_cancelled_job_is_returned_as_it_is(client, app_headers, new_worker):
    source_id = upload_source(client, app_headers, png())
    headers = retry_as(app_headers, "invoice-17")
    job_id = submit(client, headers, source_id).json()["id"]
    cancelled = client.post(f"/v1/jobs/{job_id}/cancel", headers=app_headers).json()

    assert submit(client, headers, source_id).json() == cancelled

    new_worker().run_pending()
    assert get_job(client, app_headers, job_id)["status"] == "cancelled"
    restarted = submit(client, retry_as(app_headers, "invoice-17b"), source_id).json()
    assert restarted["status"] == "queued"


def test_a_deleted_job_is_not_returned(client, app_headers):
    source_id = upload_source(client, app_headers, png())
    submit(client, app_headers, source_id)  # keeps the source
    headers = retry_as(app_headers, "invoice-17")
    deleted = submit(client, headers, source_id).json()["id"]
    assert client.delete(f"/v1/jobs/{deleted}", headers=app_headers).status_code == 204

    again = submit(client, headers, source_id, ["json"])

    assert again.status_code == 202
    assert again.json()["id"] != deleted


def test_a_retry_is_answered_even_when_the_key_is_at_its_limits(client):
    created = create_key(client, "app", ["parse", "read"])
    path = f"/v1/admin/keys/{created['key']['id']}"
    limits = {"limit_overrides": {"concurrent_jobs": 1, "storage_bytes": len(png()) + 1}}
    client.patch(path, json=limits, headers=bearer(BOOTSTRAP))
    headers = retry_as(bearer(created["token"]), "invoice-17")
    source_id = upload_source(client, headers, png())
    first = submit(client, headers, source_id).json()

    assert submit(client, headers, source_id).json() == first


@pytest.mark.parametrize("idempotency_key", ["", "x" * 256, "two words", "caf\u00e9"])
def test_a_malformed_idempotency_key_is_refused(client, app_headers, idempotency_key):
    source_id = upload_source(client, app_headers, png())
    headers = app_headers | {"Idempotency-Key": idempotency_key.encode("latin-1")}

    error = error_of(submit(client, headers, source_id), 422)

    assert error["code"] == "invalid_request"
    assert job_ids(client, app_headers) == []


def test_simultaneous_submissions_with_one_key_start_one_job(client, app_headers):
    with ThreadPoolExecutor(8) as pool:
        for attempt in range(10):
            source_id = upload_source(client, app_headers, png())
            headers = retry_as(app_headers, f"invoice-{attempt}")
            answers = list(pool.map(lambda _: submit(client, headers, source_id), range(8)))
            assert {answer.status_code for answer in answers} == {202}
            assert len({answer.json()["id"] for answer in answers}) == 1
            client.delete(f"/v1/jobs/{answers[0].json()['id']}", headers=app_headers)


def test_openapi_documents_the_idempotency_key(client):
    operation = client.get("/openapi.json").json()["paths"]["/v1/jobs"]["post"]

    (header,) = [item for item in operation["parameters"] if item["in"] == "header"]
    assert (header["name"], header["required"]) == ("Idempotency-Key", False)
    assert "`idempotency_key_reused`" in operation["responses"]["409"]["description"]
