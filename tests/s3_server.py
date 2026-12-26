"""A real S3-compatible server (RustFS) for the tests of the S3 storage driver.

The tests use the server at ``OCRD_TEST_S3_ENDPOINT_URL``, or start the ``rustfs``
command if it is installed, and are skipped when there is neither. An imitation would
not do: signatures, expiry and private buckets are what most of these tests are about.
"""

import os
import secrets
import shutil
import socket
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

ACCESS_KEY = "ocrd-test"
SECRET_KEY = "ocrd-test-secret"
SSE_MASTER_KEY = "b2NyZC10ZXN0LXNzZS1tYXN0ZXIta2V5LTAxMjM0NTY="
"""What RustFS encrypts with when an object asks for ``AES256``: 32 bytes in base64."""


def s3_client(endpoint_url: str):
    return boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        region_name="us-east-1",
        aws_access_key_id=ACCESS_KEY,
        aws_secret_access_key=SECRET_KEY,
        config=Config(s3={"addressing_style": "path"}),
    )


@contextmanager
def running_server(directory: Path) -> Iterator[str]:
    """The endpoint URL of the configured server, or of one that keeps its data in ``directory``."""
    configured = os.environ.get("OCRD_TEST_S3_ENDPOINT_URL")
    if configured:
        yield configured
        return
    command = shutil.which("rustfs")
    if command is None:
        pytest.skip("needs OCRD_TEST_S3_ENDPOINT_URL or the rustfs command")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        address = f"127.0.0.1:{probe.getsockname()[1]}"
    environ = {
        **os.environ,
        "RUSTFS_ACCESS_KEY": ACCESS_KEY,
        "RUSTFS_SECRET_KEY": SECRET_KEY,
        "RUSTFS_SSE_S3_MASTER_KEY": SSE_MASTER_KEY,
        "RUSTFS_ADDRESS": address,
        "RUSTFS_CONSOLE_ENABLE": "false",
    }
    data = directory / "data"
    data.mkdir()
    with (directory / "rustfs.log").open("wb") as log:
        server = subprocess.Popen(
            [command, "server", str(data)],
            cwd=directory, env=environ, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            _wait_until_ready(server, f"http://{address}", directory / "rustfs.log")
            yield f"http://{address}"
        finally:
            server.terminate()
            server.wait(timeout=30)


def _wait_until_ready(server: subprocess.Popen, endpoint_url: str, log: Path) -> None:
    client = s3_client(endpoint_url)
    deadline = time.monotonic() + 60
    while True:
        try:
            client.list_buckets()
            return
        except (BotoCoreError, ClientError) as exc:
            if server.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError(f"rustfs did not start:\n{log.read_text()}") from exc
            time.sleep(0.2)


@contextmanager
def new_bucket(endpoint_url: str) -> Iterator[str]:
    """An empty bucket, deleted with its objects afterwards."""
    client = s3_client(endpoint_url)
    bucket = f"ocrd-test-{secrets.token_hex(8)}"
    client.create_bucket(Bucket=bucket)
    try:
        yield bucket
    finally:
        listed = client.list_object_versions(Bucket=bucket)
        for item in listed.get("Versions", []) + listed.get("DeleteMarkers", []):
            client.delete_object(Bucket=bucket, Key=item["Key"], VersionId=item["VersionId"])
        client.delete_bucket(Bucket=bucket)
