"""HTTP contract tests for presigned transfers: clients exchange files with S3 directly."""

import hashlib
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from api_helpers import bearer, create_key, error_of, get_job, png, start_job
from fastapi.testclient import TestClient
from s3_server import SECRET_KEY, s3_client

from ocrd_v2.api import create_app
from ocrd_v2.database import open_database
from ocrd_v2.rate_limiter import RateLimiter
from ocrd_v2.retention import Retention
from ocrd_v2.storage import open_storage, source_key


@pytest.fixture
def s3_api(settings, s3_settings, queue, redis_client, clock):
    """The API, storing its objects in S3."""
    settings = replace(settings, storage=s3_settings)
    app = create_app(settings, queue=queue, rate_limiter=RateLimiter(redis_client), clock=clock)
    with TestClient(app) as client:
        yield client


@pytest.fixture
def headers(s3_api):
    return bearer(create_key(s3_api, "invoice-app", ["parse", "read"])["token"])


def start_upload(client, headers, content: bytes) -> str:
    declared = {"size_bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}
    response = client.post("/v1/uploads", json=declared, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def presign_upload(client, headers, upload_id: str):
    return client.post(f"/v1/uploads/{upload_id}/presigned-url", headers=headers)


def send(presigned: dict, content: bytes, **changes) -> int:
    """Make the presigned request as a client without credentials would; returns the status."""
    request = presigned | changes
    return httpx2.request(
        request["method"], request["url"], headers=request["headers"], content=content
    ).status_code


def finalize(client, headers, upload_id: str):
    return client.post(f"/v1/uploads/{upload_id}/finalize", headers=headers)


def test_a_file_sent_straight_to_storage_becomes_a_source(s3_api, headers):
    content = png()
    upload_id = start_upload(s3_api, headers, content)
    before = datetime.now(UTC)

    response = presign_upload(s3_api, headers, upload_id)

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    presigned = response.json()
    assert presigned["method"] == "PUT"
    lifetime = datetime.fromisoformat(presigned["expires_at"]) - before
    assert timedelta(seconds=115) < lifetime < timedelta(seconds=125)
    assert send(presigned, content) == 200
    source = finalize(s3_api, headers, upload_id)
    assert source.status_code == 200, source.text
    assert source.json()["sha256"] == hashlib.sha256(content).hexdigest()
    assert source.json()["mime"] == "image/png"


def test_a_presigned_upload_accepts_only_the_declared_file(s3_api, headers):
    content = png()
    upload_id = start_upload(s3_api, headers, content)
    other_id = start_upload(s3_api, headers, content)
    presigned = presign_upload(s3_api, headers, upload_id).json()

    assert send(presigned, content + b"more") == 403
    assert send(presigned, content[:-1] + b"?") == 400
    assert send(presigned, content, headers={}) == 403
    assert send(presigned, content, url=presigned["url"].replace(upload_id, other_id)) == 403
    assert send(presigned, b"", method="GET") == 403
    assert send(presigned, b"", method="DELETE") == 403
    for unsent in (upload_id, other_id):
        error = error_of(finalize(s3_api, headers, unsent), 409)
        assert error["code"] == "upload_content_missing"


def test_finalize_identifies_content_that_was_sent_straight_to_storage(s3_api, headers):
    content = b"just some text"
    upload_id = start_upload(s3_api, headers, content)
    assert send(presign_upload(s3_api, headers, upload_id).json(), content) == 200

    error = error_of(finalize(s3_api, headers, upload_id), 422)

    assert error["code"] == "unsupported_input"


def test_a_presigned_url_that_outlives_finalize_cannot_change_the_source(
    s3_api, headers, s3_settings
):
    content = png()
    upload_id = start_upload(s3_api, headers, content)
    presigned = presign_upload(s3_api, headers, upload_id).json()
    assert send(presigned, content) == 200
    source = finalize(s3_api, headers, upload_id).json()

    send(presigned, content)

    assert finalize(s3_api, headers, upload_id).json() == source
    with open_storage(s3_settings).get(source_key(source["id"])) as stream:
        assert stream.read() == content
    error = error_of(presign_upload(s3_api, headers, upload_id), 409)
    assert error["code"] == "upload_finalized"


def test_only_the_keys_that_can_use_an_upload_can_presign_it(s3_api, headers):
    upload_id = start_upload(s3_api, headers, png())
    stranger = bearer(create_key(s3_api, "other-app", ["parse"])["token"])
    reader = bearer(create_key(s3_api, "dashboard", ["read"])["token"])

    assert error_of(presign_upload(s3_api, stranger, upload_id), 404)["code"] == "upload_not_found"
    assert error_of(presign_upload(s3_api, reader, upload_id), 403)["code"] == "insufficient_scope"
    assert presign_upload(s3_api, {}, upload_id).status_code == 401


def test_local_storage_has_no_presigned_uploads(client):
    headers = bearer(create_key(client, "invoice-app", ["parse"])["token"])
    upload_id = start_upload(client, headers, png())

    error = error_of(presign_upload(client, headers, upload_id), 409)

    assert error["code"] == "presigning_unavailable"


@pytest.fixture
def finished_job(s3_api, headers, new_worker, s3_settings) -> str:
    """A job that parsed one document into two artifacts, with everything stored in S3."""
    job_id = start_job(s3_api, headers, outputs=["txt", "markdown"])
    new_worker(storage=open_storage(s3_settings)).run_pending()
    assert get_job(s3_api, headers, job_id)["status"] == "completed"
    return job_id


def artifacts_of(client, headers, job_id: str) -> list[dict]:
    return client.get(f"/v1/jobs/{job_id}/artifacts", headers=headers).json()["artifacts"]


def presign_download(client, headers, job_id: str, artifact_id: str, **query):
    path = f"/v1/jobs/{job_id}/artifacts/{artifact_id}/presigned-url"
    return client.post(path, params=query, headers=headers)


def test_an_artifact_can_be_downloaded_straight_from_storage(s3_api, headers, finished_job):
    text, markdown = artifacts_of(s3_api, headers, finished_job)
    before = datetime.now(UTC)

    response = presign_download(s3_api, headers, finished_job, text["id"])

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    presigned = response.json()
    assert (presigned["method"], presigned["headers"]) == ("GET", {})
    lifetime = datetime.fromisoformat(presigned["expires_at"]) - before
    assert timedelta(seconds=55) < lifetime < timedelta(seconds=65)
    downloaded = httpx2.get(presigned["url"])
    assert downloaded.status_code == 200
    assert hashlib.sha256(downloaded.content).hexdigest() == text["sha256"]
    assert downloaded.headers["content-disposition"] == 'attachment; filename="document.txt"'
    assert downloaded.headers["content-type"] == "text/plain; charset=utf-8"

    other = presigned["url"].replace(text["id"], markdown["id"]).replace("/txt/", "/markdown/")
    assert httpx2.get(other).status_code == 403
    assert httpx2.get(presigned["url"].split("?")[0]).status_code == 403  # a private bucket
    assert send(presigned, b"altered", method="PUT") == 403


@pytest.fixture
def stored_keys(s3_endpoint, s3_settings):
    """List the keys in the test bucket."""

    def stored_keys() -> list[str]:
        reply = s3_client(s3_endpoint).list_objects_v2(Bucket=s3_settings.bucket)
        return [item["Key"] for item in reply.get("Contents", [])]

    return stored_keys


def test_deleting_a_job_empties_the_bucket(s3_api, headers, finished_job, stored_keys):
    text, _ = artifacts_of(s3_api, headers, finished_job)
    presigned = presign_download(s3_api, headers, finished_job, text["id"]).json()
    assert len(stored_keys()) == 3
    deleter = bearer(create_key(s3_api, "janitor", ["admin"])["token"])

    assert s3_api.delete(f"/v1/jobs/{finished_job}", headers=deleter).status_code == 204

    assert stored_keys() == []
    assert httpx2.get(presigned["url"]).status_code == 404


def test_content_sent_again_with_a_presigned_url_is_deleted_after_a_day(
    s3_api, headers, database_url, s3_settings, stored_keys, clock
):
    content = png()
    upload_id = start_upload(s3_api, headers, content)
    presigned = presign_upload(s3_api, headers, upload_id).json()
    send(presigned, content)
    source_id = finalize(s3_api, headers, upload_id).json()["id"]
    assert send(presigned, content) == 200
    database = open_database(database_url)
    retention = Retention(database, open_storage(s3_settings), clock=clock)

    retention.collect_garbage()
    assert len(stored_keys()) == 2
    clock.advance(hours=25)
    collected = retention.collect_garbage()
    database.dispose()

    assert collected.files == 1
    assert stored_keys() == [source_key(source_id)]


def test_the_api_still_serves_artifacts_kept_in_s3(s3_api, headers, finished_job):
    text, _ = artifacts_of(s3_api, headers, finished_job)

    path = f"/v1/jobs/{finished_job}/artifacts/{text['id']}/content"
    response = s3_api.get(path, headers=headers)

    assert hashlib.sha256(response.content).hexdigest() == text["sha256"]
    assert response.headers["content-disposition"] == 'attachment; filename="document.txt"'
    assert response.headers["x-content-type-options"] == "nosniff"


def test_a_client_chooses_how_long_a_download_url_lasts_within_limits(
    s3_api, headers, finished_job
):
    text, _ = artifacts_of(s3_api, headers, finished_job)
    before = datetime.now(UTC)

    longest = presign_download(s3_api, headers, finished_job, text["id"], expires_in=300).json()

    lifetime = datetime.fromisoformat(longest["expires_at"]) - before
    assert timedelta(seconds=295) < lifetime < timedelta(seconds=305)
    assert "X-Amz-Expires=300&" in longest["url"]
    for refused in (59, 301):
        response = presign_download(s3_api, headers, finished_job, text["id"], expires_in=refused)
        assert error_of(response, 422)["code"] == "invalid_request"


def test_a_download_url_never_outlives_its_artifact(s3_api, headers, finished_job, clock):
    text, _ = artifacts_of(s3_api, headers, finished_job)

    def wait_until_left(seconds: float) -> None:
        left = datetime.fromisoformat(text["expires_at"]) - clock()
        clock.advance(seconds=left.total_seconds() - seconds)

    wait_until_left(40)
    presigned = presign_download(s3_api, headers, finished_job, text["id"], expires_in=300).json()

    [seconds] = parse_qs(urlsplit(presigned["url"]).query)["X-Amz-Expires"]
    assert 20 < int(seconds) <= 40  # all of it if the clock has not ticked since
    assert datetime.fromisoformat(presigned["expires_at"]) <= datetime.now(UTC) + timedelta(seconds=40)
    assert httpx2.get(presigned["url"]).status_code == 200

    wait_until_left(0.9)  # S3 counts in whole seconds
    refused = presign_download(s3_api, headers, finished_job, text["id"])
    assert refused.status_code == 404


def test_only_the_keys_that_can_read_a_job_can_presign_its_artifacts(
    s3_api, headers, finished_job
):
    text, _ = artifacts_of(s3_api, headers, finished_job)
    stranger = bearer(create_key(s3_api, "other-app", ["read"])["token"])
    uploader = bearer(create_key(s3_api, "scanner", ["parse"])["token"])

    refused = presign_download(s3_api, stranger, finished_job, text["id"])
    assert error_of(refused, 404)["code"] == "job_not_found"
    refused = presign_download(s3_api, uploader, finished_job, text["id"])
    assert error_of(refused, 403)["code"] == "insufficient_scope"
    refused = presign_download(s3_api, headers, finished_job, "art_unknown")
    assert error_of(refused, 404)["code"] == "artifact_not_found"


def test_presigned_urls_and_credentials_are_never_logged(
    settings, s3_settings, queue, redis_client, caplog, capfd
):
    """Not even when an operator turns on debug logging: boto3 would log every signature."""
    caplog.set_level(logging.DEBUG)
    settings = replace(settings, storage=s3_settings)
    app = create_app(settings, queue=queue, rate_limiter=RateLimiter(redis_client))
    with TestClient(app) as client:
        headers = bearer(create_key(client, "invoice-app", ["parse"])["token"])
        upload_id = start_upload(client, headers, png())
        presigned = presign_upload(client, headers, upload_id).json()
    storage = open_storage(s3_settings)
    download = storage.presign_get(
        "artifacts/txt/art_1", content_type="text/plain", content_disposition="attachment", seconds=60
    )

    captured = capfd.readouterr()
    logged = caplog.text + captured.out + captured.err + repr(download) + repr(s3_settings)
    assert "/presigned-url" in logged  # the API's own requests are logged
    for url in (presigned["url"], download.url):
        [signature] = parse_qs(urlsplit(url).query)["X-Amz-Signature"]
        assert signature not in logged
    assert "X-Amz-" not in logged
    assert "AWS4-HMAC-SHA256" not in logged
    assert SECRET_KEY not in logged
