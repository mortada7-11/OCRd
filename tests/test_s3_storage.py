"""The S3 storage driver: the backend contract, configuration, and presigned requests."""

import hashlib
import io
import os
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from botocore.exceptions import BotoCoreError, ClientError
from s3_server import s3_client
from storage_contract import StorageBackendContract

from ocrd_v2.cli import main
from ocrd_v2.errors import ConfigurationError
from ocrd_v2.s3_storage import S3Settings, S3Storage
from ocrd_v2.storage import Swept, open_storage, storage_settings_from_env


class TestS3Storage(StorageBackendContract):
    @pytest.fixture
    def storage(self, s3_settings):
        return open_storage(s3_settings)


def test_the_local_driver_is_the_default():
    assert storage_settings_from_env({"OCRD_STORAGE_DIR": "data"}) == Path("data")


def s3_environ(**values: str) -> dict[str, str]:
    return {"OCRD_STORAGE_BACKEND": "s3", "OCRD_S3_BUCKET": "scans"} | values


def test_aws_needs_only_a_bucket_and_region():
    environ = s3_environ(OCRD_S3_REGION="eu-west-3")

    assert storage_settings_from_env(environ) == S3Settings(
        bucket="scans", region="eu-west-3", endpoint_url=None, path_style=False
    )


def test_a_self_hosted_server_gets_path_style_requests_unless_told_otherwise():
    environ = s3_environ(OCRD_S3_ENDPOINT_URL="http://rustfs:9000")

    assert storage_settings_from_env(environ) == S3Settings(
        bucket="scans", endpoint_url="http://rustfs:9000", path_style=True
    )
    virtual = storage_settings_from_env(environ | {"OCRD_S3_PATH_STYLE": "false"})
    assert virtual == S3Settings(
        bucket="scans", endpoint_url="http://rustfs:9000", path_style=False
    )


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("OCRD_STORAGE_BACKEND", "azure"),
        ("OCRD_S3_BUCKET", ""),
        ("OCRD_S3_ENDPOINT_URL", "rustfs:9000"),
        ("OCRD_S3_ENDPOINT_URL", "http://user:hunter2@rustfs:9000"),
        ("OCRD_S3_PUBLIC_ENDPOINT_URL", "ftp://files.example.com"),
        ("OCRD_S3_PUBLIC_ENDPOINT_URL", "https://files.example.com:abc"),
        ("OCRD_S3_PUBLIC_ENDPOINT_URL", "https://files.example.com/?tenant=1"),
        ("OCRD_S3_PATH_STYLE", "maybe"),
        ("OCRD_S3_SSE", "rot13"),
        ("OCRD_S3_SSE_KMS_KEY_ID", "a-key-without-kms"),
    ],
)
def test_an_invalid_storage_setting_is_named(setting, value):
    with pytest.raises(ConfigurationError, match=setting) as raised:
        storage_settings_from_env(s3_environ(**{setting: value}))

    assert "hunter2" not in str(raised.value)


def test_a_bucket_that_does_not_exist_stops_startup(s3_settings):
    with pytest.raises(ConfigurationError, match="OCRD_S3_BUCKET"):
        open_storage(replace(s3_settings, bucket="ocrd-no-such-bucket"))


def test_refused_credentials_stop_startup(s3_settings, monkeypatch):
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "wrong-secret")

    with pytest.raises(ConfigurationError, match="credentials") as raised:
        open_storage(s3_settings)

    assert "wrong-secret" not in str(raised.value)


@pytest.fixture
def no_aws_settings(monkeypatch, tmp_path):
    """Nothing for boto3 to find, whatever the machine running the tests is set up with."""
    for name in [name for name in os.environ if name.startswith("AWS_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


def test_missing_credentials_stop_startup(no_aws_settings):
    with pytest.raises(ConfigurationError, match="AWS_ACCESS_KEY_ID"):
        open_storage(S3Settings(bucket="scans", region="eu-west-3"))


def test_aws_without_a_region_stops_startup(no_aws_settings, monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")

    with pytest.raises(ConfigurationError, match="OCRD_S3_REGION"):
        open_storage(S3Settings(bucket="scans"))


@pytest.fixture
def aws_credentials(no_aws_settings, monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")


@pytest.mark.parametrize(
    ("environ", "settings"),
    [
        ({"AWS_PROFILE": "no-such-profile"}, S3Settings(bucket="scans", region="eu-west-3")),
        ({}, S3Settings(bucket="scans", region="not a region")),
        ({}, S3Settings(bucket="scans", endpoint_url="http://my_rustfs:9000")),
        (
            {},
            S3Settings(
                bucket="scans",
                endpoint_url="http://rustfs:9000",
                public_endpoint_url="http://my_rustfs:9000",
            ),
        ),
    ],
    ids=["profile", "region", "endpoint", "public-endpoint"],
)
def test_settings_that_boto3_refuses_are_configuration_errors(
    aws_credentials, monkeypatch, environ, settings
):
    for name, value in environ.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(ConfigurationError, match="S3"):
        open_storage(settings)


@pytest.fixture
def scripted_s3(aws_credentials):
    """Start a server that gives one scripted reply, for what a healthy server never does."""
    servers = []

    def start(headers: dict[str, str], body: bytes = b"") -> str:
        class Handler(BaseHTTPRequestHandler):
            def do_HEAD(self):
                self.send_response(200)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()

            def do_GET(self):
                self.do_HEAD()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        servers.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{server.server_port}"

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def test_the_wrong_aws_region_stops_startup(scripted_s3, monkeypatch):
    """boto3 finds the bucket anyway, but signs URLs for the region it was given."""
    # Stands in for AWS, which names the bucket's region in every reply.
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", scripted_s3({"x-amz-bucket-region": "eu-west-3"}))
    settings = S3Settings(bucket="scans", region="us-east-1", path_style=True)

    with pytest.raises(ConfigurationError, match="OCRD_S3_REGION.*eu-west-3"):
        open_storage(settings)
    open_storage(replace(settings, region="eu-west-3"))


def test_an_object_cut_off_in_transit_is_an_error_not_a_shorter_object(scripted_s3):
    endpoint_url = scripted_s3({"Content-Length": "1000"}, body=bytes(400))
    storage = S3Storage(S3Settings(bucket="scans", endpoint_url=endpoint_url, path_style=True))

    with storage.get("documents/source/src_1") as stream, pytest.raises(BotoCoreError):
        stream.read(1001)


def presigned_get(storage, **changes):
    options = {"content_type": "text/plain", "content_disposition": "attachment", "seconds": 60}
    return storage.presign_get("artifacts/txt/art_1", **options | changes)


@pytest.mark.parametrize(
    ("settings", "url"),
    [
        (
            S3Settings(bucket="scans", region="eu-west-3"),
            "https://scans.s3.eu-west-3.amazonaws.com/artifacts/txt/art_1",
        ),
        (
            S3Settings(bucket="scans", endpoint_url="http://rustfs:9000", path_style=True),
            "http://rustfs:9000/scans/artifacts/txt/art_1",
        ),
        (
            S3Settings(
                bucket="scans",
                endpoint_url="http://rustfs:9000",
                public_endpoint_url="https://files.example.com",
                path_style=True,
            ),
            "https://files.example.com/scans/artifacts/txt/art_1",
        ),
    ],
    ids=["aws", "self-hosted", "public-endpoint"],
)
def test_presigned_urls_name_the_host_that_clients_reach(aws_credentials, settings, url):
    assert presigned_get(S3Storage(settings)).url.split("?")[0] == url


def test_a_presigned_url_stops_working(s3_settings):
    """By the clock of the storage server, which in a container can be seconds behind this one."""
    storage = open_storage(s3_settings)
    storage.put("artifacts/txt/art_1", io.BytesIO(b"text"))
    presigned = presigned_get(storage, seconds=2)
    signed = parse_qs(urlsplit(presigned.url).query)["X-Amz-Date"][0]
    signed_at = datetime.strptime(signed, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    give_up = time.monotonic() + 60
    age = 0.0

    while age < 4:
        assert time.monotonic() < give_up
        answer = httpx2.get(presigned.url)
        age = (parsedate_to_datetime(answer.headers["date"]) - signed_at).total_seconds()
        if not 1 < age < 3:  # the header has whole seconds, so around 2 either answer is right
            assert (age, answer.status_code) == (age, 200 if age <= 1 else 403)
        time.sleep(0.1)


def test_objects_are_encrypted_as_configured(s3_settings, s3_endpoint):
    storage = open_storage(replace(s3_settings, sse="AES256"))
    presigned = storage.presign_put(
        "quarantine/uploads/upl_1", size=4, sha256=hashlib.sha256(b"scan").hexdigest(), seconds=60
    )

    storage.put("documents/source/src_1", io.BytesIO(b"scan"))
    large = 9 << 20  # sent in parts
    storage.put("documents/source/src_2", io.BytesIO(bytes(large)))
    unencrypted = {k: v for k, v in presigned.headers.items() if "encryption" not in k}
    refused = httpx2.put(presigned.url, content=b"scan", headers=unencrypted)
    sent = httpx2.put(presigned.url, content=b"scan", headers=dict(presigned.headers))

    assert (refused.status_code, sent.status_code) == (403, 200)
    for key in ("documents/source/src_1", "documents/source/src_2", "quarantine/uploads/upl_1"):
        stored = s3_client(s3_endpoint).head_object(Bucket=s3_settings.bucket, Key=key)
        assert stored["ServerSideEncryption"] == "AES256"
    with storage.get("documents/source/src_1") as stream:
        assert stream.read() == b"scan"


def test_a_kms_key_is_part_of_a_presigned_upload(aws_credentials):
    environ = s3_environ(
        OCRD_S3_REGION="eu-west-3", OCRD_S3_SSE="aws:kms", OCRD_S3_SSE_KMS_KEY_ID="alias/ocrd"
    )
    storage = S3Storage(storage_settings_from_env(environ))

    presigned = storage.presign_put(
        "quarantine/uploads/upl_1", size=4, sha256=hashlib.sha256(b"scan").hexdigest(), seconds=60
    )

    assert presigned.headers == {
        "x-amz-checksum-sha256": "Wa0bL8dCh97Ru6evZ3ZdI61KSfGuUZAswu0/jr7pbPo=",
        "x-amz-server-side-encryption": "aws:kms",
        "x-amz-server-side-encryption-aws-kms-key-id": "alias/ocrd",
    }
    [signed] = parse_qs(urlsplit(presigned.url).query)["X-Amz-SignedHeaders"]
    assert set(signed.split(";")) == {"content-length", "host", *presigned.headers}


def test_a_sweep_goes_on_after_an_object_that_cannot_be_deleted(s3_settings, monkeypatch):
    storage = open_storage(s3_settings)
    first, second = (f"work/pages/job_{'0' * 32}_{attempt}" for attempt in (1, 2))
    for key in (first, second):
        storage.put(key, io.BytesIO(b"x"))
    delete_object = storage._client.delete_object

    def refuse_the_first(**request):
        if request["Key"] == first:
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "DeleteObject")
        return delete_object(**request)

    monkeypatch.setattr(storage._client, "delete_object", refuse_the_first)

    swept = storage.sweep("work", datetime.now(UTC) + timedelta(hours=1))

    assert swept == Swept(deleted=1, failed=1)
    assert storage.exists(first)


# --- creating the bucket ----------------------------------------------------------------------


def test_the_bucket_can_be_created_once_and_asked_for_again(
    clean_environ, s3_endpoint, s3_settings, monkeypatch, capsys
):
    """A deployment runs the command at every start, so an existing bucket is no error."""
    client = s3_client(s3_endpoint)
    bucket = f"{s3_settings.bucket}-new"
    monkeypatch.setenv("OCRD_STORAGE_BACKEND", "s3")
    monkeypatch.setenv("OCRD_S3_BUCKET", bucket)
    monkeypatch.setenv("OCRD_S3_ENDPOINT_URL", s3_settings.endpoint_url)

    try:
        assert main(["storage", "create-bucket"]) == 0
        assert main(["storage", "create-bucket"]) == 0
        assert main(["storage", "lifecycle", "--apply"]) == 0
        client.put_object(Bucket=bucket, Key="kept", Body=b"x")
        assert main(["storage", "create-bucket"]) == 0

        assert [item["Key"] for item in client.list_objects_v2(Bucket=bucket)["Contents"]] == ["kept"]
    finally:
        client.delete_object(Bucket=bucket, Key="kept")
        client.delete_bucket(Bucket=bucket)
    assert "already exists" in capsys.readouterr().out


def test_a_bucket_that_the_credentials_cannot_create_is_reported(
    clean_environ, s3_settings, monkeypatch, capsys
):
    monkeypatch.setenv("OCRD_STORAGE_BACKEND", "s3")
    monkeypatch.setenv("OCRD_S3_BUCKET", f"{s3_settings.bucket}-new")
    monkeypatch.setenv("OCRD_S3_ENDPOINT_URL", s3_settings.endpoint_url)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "wrong")

    assert main(["storage", "create-bucket"]) == 1

    assert "OCRD_S3_BUCKET" in capsys.readouterr().err


# --- the lifecycle rules that delete what the service could not ------------------------------


@pytest.fixture
def lifecycle(clean_environ, s3_settings, monkeypatch):
    """Run ``ocrd-v2 storage lifecycle`` on the test bucket and return its exit status."""
    monkeypatch.setenv("OCRD_STORAGE_BACKEND", "s3")
    monkeypatch.setenv("OCRD_S3_BUCKET", s3_settings.bucket)
    monkeypatch.setenv("OCRD_S3_ENDPOINT_URL", s3_settings.endpoint_url)
    return lambda *options: main(["storage", "lifecycle", *options])


@pytest.fixture
def bucket_rules(s3_endpoint, s3_settings):
    """Read the bucket's lifecycle rules, or replace them."""
    client = s3_client(s3_endpoint)

    def bucket_rules(*new: dict) -> list[dict]:
        if new:
            client.put_bucket_lifecycle_configuration(
                Bucket=s3_settings.bucket, LifecycleConfiguration={"Rules": list(new)}
            )
        return client.get_bucket_lifecycle_configuration(Bucket=s3_settings.bucket)["Rules"]

    return bucket_rules


OWN_PREFIXES = {
    "quarantine/uploads/", "documents/source/", "artifacts/", "work/pages/", "work/document/",
    "work/checkpoints/",
}


def rule(prefix: str = "", days: int = 7, status: str = "Enabled", **changes) -> dict:
    return {
        "ID": f"rule-{prefix.strip('/') or 'all'}",
        "Status": status,
        "Filter": {"Prefix": prefix},
        "Expiration": {"Days": days},
        "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 1},
    } | changes


def test_a_bucket_without_lifecycle_rules_is_reported_and_can_be_given_them(
    lifecycle, bucket_rules, capsys
):
    assert lifecycle() == 1
    assert "--apply" in capsys.readouterr().err

    assert lifecycle("--apply") == 0

    rules = {item["Filter"]["Prefix"]: item for item in bucket_rules()}
    assert set(rules) == OWN_PREFIXES
    for item in rules.values():
        assert (item["Status"], item["Expiration"]) == ("Enabled", {"Days": 7})
        assert item["AbortIncompleteMultipartUpload"] == {"DaysAfterInitiation": 1}
    assert lifecycle() == 0


def test_the_rules_of_others_are_kept(lifecycle, bucket_rules):
    bucket_rules(rule("backups/", days=90))

    assert lifecycle("--apply") == 0
    assert lifecycle("--apply") == 0

    rules = {item["Filter"]["Prefix"]: item["Expiration"]["Days"] for item in bucket_rules()}
    assert rules == {"backups/": 90} | dict.fromkeys(OWN_PREFIXES, 7)
    assert len(bucket_rules()) == 7


def test_the_wider_rules_of_earlier_versions_are_replaced(lifecycle, bucket_rules):
    """They would also delete the files of others under ``documents/``."""
    bucket_rules(rule("documents/", ID="ocrd-expire-documents"))

    assert lifecycle("--apply") == 0

    assert {item["Filter"]["Prefix"] for item in bucket_rules()} == OWN_PREFIXES


def test_all_the_rules_of_an_earlier_version_are_replaced(
    lifecycle, bucket_rules, s3_settings, caplog, capsys
):
    """Together they cover every document, but they would also delete the files of others."""
    earlier = ("quarantine", "documents", "artifacts", "work")
    bucket_rules(
        rule("backups/", days=90), *(rule(f"{name}/", ID=f"ocrd-expire-{name}") for name in earlier)
    )

    assert lifecycle() == 1
    assert "earlier version" in capsys.readouterr().err
    open_storage(s3_settings)
    assert "ocrd-v2 storage lifecycle --apply" in caplog.text
    assert lifecycle("--apply") == 0

    prefixes = [item["Filter"]["Prefix"] for item in bucket_rules()]
    assert sorted(prefixes) == sorted(["backups/", *OWN_PREFIXES])


def test_one_rule_for_the_whole_bucket_is_enough(lifecycle, bucket_rules):
    bucket_rules(rule())

    assert lifecycle() == 0


@pytest.mark.parametrize(
    "weak",
    [
        rule(days=8),
        rule(status="Disabled"),
        rule("artifacts/"),
        rule(Filter={"Tag": {"Key": "temporary", "Value": "yes"}}),
    ],
    ids=["too-late", "disabled", "one-prefix", "tagged-only"],
)
def test_rules_that_let_a_document_stay_longer_are_not_enough(
    lifecycle, bucket_rules, weak, capsys
):
    if "Tag" in weak["Filter"]:
        del weak["AbortIncompleteMultipartUpload"]  # S3 does not allow both
    bucket_rules(weak)

    assert lifecycle() == 1

    assert "documents/source/" in capsys.readouterr().err


def test_rules_must_also_clean_up_unfinished_transfers(lifecycle, bucket_rules, capsys):
    incomplete = rule()
    del incomplete["AbortIncompleteMultipartUpload"]
    bucket_rules(incomplete)

    assert lifecycle() == 1

    assert "multipart" in capsys.readouterr().err


@pytest.mark.parametrize("statuses", [["Enabled"], ["Enabled", "Suspended"]], ids=["on", "suspended"])
def test_a_versioned_bucket_is_reported_because_it_keeps_deleted_documents(
    lifecycle, s3_endpoint, s3_settings, capsys, statuses
):
    for status in statuses:
        s3_client(s3_endpoint).put_bucket_versioning(
            Bucket=s3_settings.bucket, VersioningConfiguration={"Status": status}
        )

    assert lifecycle("--apply") == 1

    assert "old versions" in capsys.readouterr().err


def test_the_service_starts_with_a_warning_when_the_backstop_is_missing(
    s3_settings, lifecycle, caplog
):
    open_storage(s3_settings)
    assert "ocrd-v2 storage lifecycle --apply" in caplog.text
    caplog.clear()

    lifecycle("--apply")
    open_storage(s3_settings)

    assert caplog.text == ""


def test_local_storage_has_no_lifecycle_rules(clean_environ, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("OCRD_STORAGE_DIR", str(tmp_path))

    assert main(["storage", "lifecycle"]) == 1

    assert "OCRD_STORAGE_BACKEND" in capsys.readouterr().err


def test_a_server_that_cannot_report_its_rules_does_not_stop_startup(scripted_s3, caplog):
    endpoint_url = scripted_s3({"Content-Length": "9"}, body=b"not <xml>")

    open_storage(S3Settings(bucket="scans", endpoint_url=endpoint_url, path_style=True))

    assert "could not be checked" in caplog.text
