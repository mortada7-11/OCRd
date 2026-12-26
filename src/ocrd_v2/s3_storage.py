"""The S3-compatible storage driver, for AWS S3 and self-hosted servers (the ``s3`` extra)."""

from __future__ import annotations

import base64
import io
import logging
import os
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import IO, Any, BinaryIO
from urllib.parse import urlsplit

import boto3  # type: ignore[import-untyped]
from botocore.config import Config  # type: ignore[import-untyped]
from botocore.exceptions import BotoCoreError, ClientError  # type: ignore[import-untyped]

from .errors import ConfigurationError, ObjectNotFoundError
from .limits import boolean_from_env
from .storage import (
    MAX_RETENTION_DAYS,
    STORED_PREFIXES,
    PresignedRequest,
    Swept,
    check_key,
    is_stored_key,
    object_not_found,
)

_log = logging.getLogger(__name__)

_CONNECTIONS = 50
"""Connections kept open, enough for every thread that serves API requests."""
_DELETIONS = 8
"""Objects that are deleted simultaneously. The request that deletes many at once needs a
checksum that not every S3-compatible server knows."""
_KMS_ENCRYPTION = ("aws:kms", "aws:kms:dsse")
_ENCRYPTION = ("AES256", *_KMS_ENCRYPTION)
_ENCRYPTION_HEADERS = {
    "ServerSideEncryption": "x-amz-server-side-encryption",
    "SSEKMSKeyId": "x-amz-server-side-encryption-aws-kms-key-id",
}
"""The request headers that boto3's encryption parameters become."""
_READ_BYTES = 1 << 16
_RULE_ID = "ocrd-expire-"
"""What the IDs of the service's own lifecycle rules start with."""
_PREFIXES = tuple(f"{prefix}/" for prefix in STORED_PREFIXES)
_NO_RULES = "NoSuchLifecycleConfiguration"


@dataclass(frozen=True, slots=True)
class S3Settings:
    """Where and how the S3 driver stores objects; :meth:`from_env` reads ``OCRD_S3_*``.

    Credentials are not settings: boto3 finds them, in the ``AWS_*`` variables, the shared
    AWS files or the instance role.
    """

    bucket: str
    region: str | None = None
    """None takes the one boto3 finds or, with an ``endpoint_url``, falls back to us-east-1."""
    endpoint_url: str | None = None
    """The server, if it is not AWS."""
    public_endpoint_url: str | None = None
    """How clients reach the server, for presigned URLs, if not at ``endpoint_url``."""
    path_style: bool = False
    """Whether the bucket is named in the URL's path instead of its host."""
    sse: str | None = None
    """The server-side encryption to ask for; None leaves it to the bucket's default."""
    sse_kms_key_id: str | None = None

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> S3Settings:
        env = os.environ if environ is None else environ

        def setting(name: str) -> str | None:
            return env.get(name, "").strip() or None

        bucket = setting("OCRD_S3_BUCKET")
        if bucket is None:
            raise ConfigurationError(
                "Set OCRD_S3_BUCKET to the bucket that will hold documents and artifacts."
            )
        endpoint_url = _url("OCRD_S3_ENDPOINT_URL", setting("OCRD_S3_ENDPOINT_URL"))
        path_style = boolean_from_env("OCRD_S3_PATH_STYLE", env, default=endpoint_url is not None)
        sse = setting("OCRD_S3_SSE")
        if sse is not None and sse not in _ENCRYPTION:
            raise ConfigurationError(
                f"OCRD_S3_SSE must be one of {', '.join(_ENCRYPTION)}, got {sse!r}"
            )
        sse_kms_key_id = setting("OCRD_S3_SSE_KMS_KEY_ID")
        if sse_kms_key_id is not None and sse not in _KMS_ENCRYPTION:
            raise ConfigurationError(
                f"OCRD_S3_SSE_KMS_KEY_ID needs OCRD_S3_SSE to be {' or '.join(_KMS_ENCRYPTION)}."
            )
        return cls(
            bucket=bucket,
            region=setting("OCRD_S3_REGION"),
            endpoint_url=endpoint_url,
            public_endpoint_url=_url(
                "OCRD_S3_PUBLIC_ENDPOINT_URL", setting("OCRD_S3_PUBLIC_ENDPOINT_URL")
            ),
            path_style=path_style,
            sse=sse,
            sse_kms_key_id=sse_kms_key_id,
        )


def _url(name: str, value: str | None) -> str | None:
    if value is None:
        return None
    try:
        url = urlsplit(value)
        valid = (
            url.scheme in ("http", "https")
            and bool(url.hostname)
            and "@" not in url.netloc
            and not (url.query or url.fragment)
            and url.port != 0  # reading the port raises ValueError if it is not a number
        )
    except ValueError:
        valid = False
    if not valid:  # the value is not repeated, because it can hold a password
        raise ConfigurationError(
            f"{name} must be an http:// or https:// URL without credentials or a query,"
            " e.g. https://s3.example.com:9000."
        )
    return value


class S3Storage:
    """A :class:`~ocrd_v2.storage.StorageBackend` that keeps objects in one S3 bucket.

    Raises :class:`ConfigurationError` if there are no credentials or no region, or if boto3
    refuses the settings.
    """

    backend = "s3"

    def __init__(self, settings: S3Settings) -> None:
        _keep_signatures_out_of_logs()
        self._settings = settings
        self._bucket = settings.bucket
        self._encryption = {
            name: value
            for name, value in (
                ("ServerSideEncryption", settings.sse),
                ("SSEKMSKeyId", settings.sse_kms_key_id),
            )
            if value is not None
        }
        try:
            self._connect()
        except (BotoCoreError, ValueError) as exc:
            raise ConfigurationError(f"The S3 settings are not usable: {exc}") from None

    def _connect(self) -> None:
        settings = self._settings
        self._session = boto3.Session(region_name=settings.region)
        if self._session.get_credentials() is None:
            raise ConfigurationError(
                "There are no S3 credentials: set AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY,"
                " or run on a host with an instance role."
            )
        if self._session.region_name is None and settings.endpoint_url is None:
            raise ConfigurationError("Set OCRD_S3_REGION to the bucket's AWS region.")
        self._client = self._new_client(settings.endpoint_url)
        # A signature covers the host name, so URLs are signed for the one that clients use.
        self._presigner = (
            self._client
            if settings.public_endpoint_url is None
            else self._new_client(settings.public_endpoint_url)
        )

    def _new_client(self, endpoint_url: str | None) -> Any:
        settings = self._settings
        return self._session.client(
            "s3",
            region_name=self._session.region_name or "us-east-1",  # what other servers expect
            endpoint_url=endpoint_url,
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path" if settings.path_style else "virtual"},
                max_pool_connections=_CONNECTIONS,
                retries={"mode": "standard"},
                # Not every S3-compatible server knows the checksums boto3 adds by default.
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        )

    def create_bucket(self) -> bool:
        """Create the bucket unless it exists, and return whether it was created.

        Raises :class:`ConfigurationError` if there is no usable bucket afterwards.
        """
        missing = False
        try:
            self._client.head_bucket(Bucket=self._bucket)
        except ClientError as exc:
            missing = exc.response["ResponseMetadata"].get("HTTPStatusCode") == 404
        except BotoCoreError:
            pass  # `check` says why the server cannot be used
        if missing:
            region = self._client.meta.region_name
            options: dict[str, Any] = {}
            if region != "us-east-1":  # S3 refuses to be told about its default region
                options["CreateBucketConfiguration"] = {"LocationConstraint": region}
            try:
                self._client.create_bucket(Bucket=self._bucket, **options)
            except (BotoCoreError, ClientError) as exc:
                raise ConfigurationError(
                    f"The bucket {self._bucket!r} (OCRD_S3_BUCKET) could not be created: {exc}."
                    " The credentials need s3:CreateBucket."
                ) from None
        self.check()
        return missing

    def check(self) -> None:
        """Raise :class:`ConfigurationError` unless the bucket exists where the settings say.

        Permission to read and write objects is not checked.
        """
        try:
            reply = self._client.head_bucket(Bucket=self._bucket)
        except (BotoCoreError, ClientError) as exc:
            status = None
            if isinstance(exc, ClientError):
                status = exc.response["ResponseMetadata"].get("HTTPStatusCode")
            if status == 404:
                reason = "it does not exist; create it, and keep it private"
            elif status in (401, 403):
                # Without s3:ListBucket, S3 also reports missing objects as forbidden.
                reason = "the credentials are wrong or do not allow s3:ListBucket on it"
            else:
                reason = str(exc)
            raise ConfigurationError(
                f"The bucket {self._bucket!r} (OCRD_S3_BUCKET) is not usable: {reason}."
            ) from None
        # boto3 follows AWS to the right region for its own requests, but it would sign URLs
        # for the wrong one.
        region = reply["ResponseMetadata"]["HTTPHeaders"].get("x-amz-bucket-region")
        configured = self._client.meta.region_name
        if self._settings.endpoint_url is None and region not in (None, configured):
            raise ConfigurationError(
                f"Set OCRD_S3_REGION to {region}, the region of the bucket {self._bucket!r};"
                f" it is {configured} now."
            )

    def lifecycle_problems(self) -> list[str]:
        """Why the bucket itself would not delete every object soon after seven days.

        The service deletes objects on time; the bucket's lifecycle rules are for when it
        cannot. An empty list means that they are in place.
        """
        try:
            rules = self._lifecycle_rules().get("Rules", [])
            versioning = self._client.get_bucket_versioning(Bucket=self._bucket).get("Status")
        except Exception as exc:  # whatever the server answers, this check must not fail
            code = exc.response["Error"]["Code"] if isinstance(exc, ClientError) else type(exc)
            return [
                f"The lifecycle rules of the bucket {self._bucket!r} could not be checked ({code})."
                " The credentials need s3:GetLifecycleConfiguration and s3:GetBucketVersioning."
            ]
        problems = []
        kept = _uncovered(rules, "Expiration", "Days")
        if kept:
            problems.append(
                f"The bucket {self._bucket!r} has no lifecycle rule that deletes objects under"
                f" {', '.join(kept)} after at most {MAX_RETENTION_DAYS} days."
            )
        if _uncovered(rules, "AbortIncompleteMultipartUpload", "DaysAfterInitiation"):
            problems.append(
                f"The bucket {self._bucket!r} has no lifecycle rule that deletes incomplete"
                f" multipart uploads after at most {MAX_RETENTION_DAYS} days."
            )
        wider = _wider_rules(rules)
        if wider:
            problems.append(
                f"The bucket {self._bucket!r} still has lifecycle rules of an earlier version of"
                f" OCRd, which delete everything under {', '.join(wider)}, also the files of"
                " others."
            )
        if versioning in ("Enabled", "Suspended"):  # suspending it keeps the versions so far
            problems.append(
                f"The bucket {self._bucket!r} keeps deleted objects as old versions; use a bucket"
                " that never had versioning."
            )
        return problems

    def add_lifecycle_rules(self) -> None:
        """Give the bucket the service's lifecycle rules, and keep the rules of others.

        Raises :class:`ConfigurationError` if the bucket does not accept them.
        """
        own = [
            {
                "ID": f"{_RULE_ID}{prefix.replace('/', '-')}",
                "Status": "Enabled",
                "Filter": {"Prefix": f"{prefix}/"},
                "Expiration": {"Days": MAX_RETENTION_DAYS},
                "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 1},
            }
            for prefix in STORED_PREFIXES
        ]
        try:
            # S3 replaces the whole configuration, so what is there is sent back with it.
            current = self._lifecycle_rules()
            others = [
                rule
                for rule in current.get("Rules", [])
                if not rule.get("ID", "").startswith(_RULE_ID)
            ]
            size = "TransitionDefaultMinimumObjectSize"
            self._client.put_bucket_lifecycle_configuration(
                Bucket=self._bucket,
                LifecycleConfiguration={"Rules": others + own},
                **({size: current[size]} if size in current else {}),
            )
        except (BotoCoreError, ClientError) as exc:
            raise ConfigurationError(
                f"The bucket {self._bucket!r} did not accept the lifecycle rules: {exc}. The"
                " credentials need s3:GetLifecycleConfiguration and s3:PutLifecycleConfiguration."
            ) from None

    def _lifecycle_rules(self) -> dict[str, Any]:
        """The bucket's lifecycle configuration, which is empty if it has none."""
        try:
            reply: dict[str, Any] = self._client.get_bucket_lifecycle_configuration(
                Bucket=self._bucket
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == _NO_RULES:
                return {}
            raise
        return reply

    def put(self, key: str, content: IO[bytes]) -> None:
        # Large objects are sent in parts, which only become an object once all have arrived.
        self._client.upload_fileobj(
            _KeptOpen(content), self._bucket, check_key(key), ExtraArgs=self._encryption
        )

    def get(self, key: str) -> BinaryIO:
        with _reporting_missing(key):
            reply = self._client.get_object(Bucket=self._bucket, Key=check_key(key))
        # The reply's own `read(n)` can return less than the whole object without an error when
        # the connection drops. The buffer reads on until boto3 notices.
        return io.BufferedReader(reply["Body"], _READ_BYTES)

    def size(self, key: str) -> int:
        with _reporting_missing(key):
            reply = self._client.head_object(Bucket=self._bucket, Key=check_key(key))
        size: int = reply["ContentLength"]
        return size

    def exists(self, key: str) -> bool:
        try:
            self.size(key)
        except ObjectNotFoundError:
            return False
        return True

    def delete(self, key: str) -> None:
        self._client.delete_object(Bucket=self._bucket, Key=check_key(key))

    def delete_all(self, prefix: str) -> None:
        pages = self._client.get_paginator("list_objects_v2").paginate(
            Bucket=self._bucket, Prefix=check_key(prefix)
        )
        with ThreadPoolExecutor(_DELETIONS) as pool:
            for page in pages:
                keys = [item["Key"] for item in page.get("Contents", [])]
                list(pool.map(self.delete, filter(is_stored_key, keys)))

    def sweep(self, prefix: str, stored_before: datetime) -> Swept:
        deleted = failed = 0
        pages = self._client.get_paginator("list_objects_v2").paginate(
            Bucket=self._bucket, Prefix=f"{check_key(prefix)}/"
        )
        for page in pages:
            for item in page.get("Contents", []):
                if item["LastModified"] >= stored_before or not is_stored_key(item["Key"]):
                    continue
                try:
                    self._client.delete_object(Bucket=self._bucket, Key=item["Key"])
                    deleted += 1
                except (BotoCoreError, ClientError):
                    _log.warning("Could not delete %s", item["Key"], exc_info=True)
                    failed += 1
        return Swept(deleted, failed)

    def presign_put(self, key: str, *, size: int, sha256: str, seconds: int) -> PresignedRequest:
        checksum = base64.b64encode(bytes.fromhex(sha256)).decode()
        parameters = {"ContentLength": size, "ChecksumSHA256": checksum, **self._encryption}
        headers = {"x-amz-checksum-sha256": checksum}
        headers |= {_ENCRYPTION_HEADERS[name]: value for name, value in self._encryption.items()}
        return self._presigned("PUT", "put_object", key, parameters, headers, seconds)

    def presign_get(
        self, key: str, *, content_type: str, content_disposition: str, seconds: int
    ) -> PresignedRequest:
        parameters = {
            "ResponseContentType": content_type,
            "ResponseContentDisposition": content_disposition,
        }
        return self._presigned("GET", "get_object", key, parameters, {}, seconds)

    def _presigned(
        self,
        method: str,
        operation: str,
        key: str,
        parameters: Mapping[str, object],
        headers: Mapping[str, str],
        seconds: int,
    ) -> PresignedRequest:
        expires_at = datetime.now(UTC) + timedelta(seconds=seconds)
        url = self._presigner.generate_presigned_url(
            operation,
            Params={"Bucket": self._bucket, "Key": check_key(key), **parameters},
            ExpiresIn=seconds,
        )
        return PresignedRequest(method, url, headers, expires_at)


def _uncovered(rules: list[dict[str, Any]], action: str, days: str) -> list[str]:
    """The service's prefixes where no rule takes ``action`` in time on every object."""

    def covers(rule: dict[str, Any], prefix: str) -> bool:
        condition = rule.get("Filter", {})
        return (
            rule["Status"] == "Enabled"
            and rule.get(action, {}).get(days, MAX_RETENTION_DAYS + 1) <= MAX_RETENTION_DAYS
            and not set(condition) - {"Prefix"}  # others select objects by tag or size
            and prefix.startswith(condition.get("Prefix", rule.get("Prefix", "")))
        )

    return [prefix for prefix in _PREFIXES if not any(covers(rule, prefix) for rule in rules)]


def _wider_rules(rules: list[dict[str, Any]]) -> list[str]:
    """The prefixes of the service's own rules that are not, or no longer, those of its keys."""
    own = [rule for rule in rules if rule.get("ID", "").startswith(_RULE_ID)]
    prefixes = [rule.get("Filter", {}).get("Prefix", rule.get("Prefix", "")) for rule in own]
    return [prefix for prefix in prefixes if prefix not in _PREFIXES]


class _KeptOpen:
    """A file that boto3 can read but not close, which it otherwise does with small ones."""

    def __init__(self, file: IO[bytes]) -> None:
        self._file = file

    def __getattr__(self, name: str) -> Any:
        return getattr(self._file, name)

    def close(self) -> None:
        pass


def _keep_signatures_out_of_logs() -> None:
    """Turn off boto3's debug logging, which holds everything needed to rebuild a signed URL."""
    for name in ("boto3", "botocore", "s3transfer"):
        logger = logging.getLogger(name)
        logger.setLevel(max(logger.getEffectiveLevel(), logging.INFO))


@contextmanager
def _reporting_missing(key: str) -> Iterator[None]:
    try:
        yield
    except ClientError as exc:
        # A HEAD reply has no body, so its error code is only the status.
        if exc.response["Error"]["Code"] in ("NoSuchKey", "404"):
            raise object_not_found(key) from None
        raise
