"""Object storage port, its local filesystem driver, and the workspace object layout.

Object keys are built only from server-generated IDs, by the ``*_key`` functions
here. Clients see IDs, never keys, and an uploaded file's name never reaches a key.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import IO, TYPE_CHECKING, BinaryIO, Protocol

from .errors import ConfigurationError, ObjectNotFoundError, PresigningUnavailableError

if TYPE_CHECKING:  # the S3 driver needs the ``s3`` extra
    from .s3_storage import S3Settings

_log = logging.getLogger(__name__)

type StorageSettings = Path | S3Settings
"""The local driver's directory, or the settings of the S3 driver."""

MAX_RETENTION_DAYS = 7
"""No object is kept longer than this after it was stored, whatever the settings say."""

_KEY = re.compile(r"[a-z0-9_]+(?:/[a-z0-9_]+)*")
_PARTIAL_DIR = ".partial"
"""Where the local driver writes objects before they are complete; not a valid key."""
_NO_PRESIGNING = (
    "This service keeps files in local storage, which has no presigned URLs."
    " Transfer the file through the API instead."
)


QUARANTINE_PREFIX = "quarantine/uploads"
STORED_PREFIXES = (
    QUARANTINE_PREFIX,
    "documents/source",
    "artifacts",
    "work/pages",
    "work/document",
    "work/checkpoints",
)
"""What every key that the functions below return starts with, before a slash."""
_STORED_KEY = re.compile(
    r"(?:quarantine/uploads/upl|documents/source/src|artifacts/[a-z_]+/art)_[0-9a-f]{32}"
    r"|work/(?:pages|document)/job_[0-9a-f]{32}_[0-9]+"
    r"|work/checkpoints/job_[0-9a-f]{32}_[0-9]+_[0-9]+"
)


def quarantine_key(upload_id: str) -> str:
    """Where an upload's unverified content waits for finalize."""
    return f"quarantine/uploads/{upload_id}"


def source_key(source_id: str) -> str:
    """Where a verified source document is kept."""
    return f"documents/source/{source_id}"


def artifact_key(kind: str, artifact_id: str) -> str:
    """Where an artifact of ``kind`` (for example ``markdown``) is kept."""
    return f"artifacts/{kind}/{artifact_id}"


def page_bundle_key(job_id: str, attempt: int) -> str:
    """Where one attempt at ingesting a job leaves its pages for the later stages.

    Attempts never share an object, so a worker that was replaced cannot overwrite the
    work of its replacement.
    """
    return f"work/pages/{job_id}_{attempt}"


def parsed_document_key(job_id: str, attempt: int) -> str:
    """Where one attempt at parsing a job leaves the canonical document for export."""
    return f"work/document/{job_id}_{attempt}"


def checkpoint_prefix(job_id: str) -> str:
    """What the keys of all checkpoints of a job start with."""
    return f"work/checkpoints/{job_id}_"


def checkpoint_key(job_id: str, *, attempt: int, page: int) -> str:
    """Where one attempt at parsing a job keeps the engine's result for the page at an index."""
    return f"{checkpoint_prefix(job_id)}{attempt}_{page}"


def is_stored_key(key: str) -> bool:
    """Whether the functions above can have returned ``key`` for an ID the service made.

    Whatever else is in the same directory or bucket is not the service's to delete.
    """
    return _STORED_KEY.fullmatch(key) is not None


@dataclass(frozen=True, slots=True)
class PresignedRequest:
    """One request on one object that whoever holds ``url`` can make until ``expires_at``.

    The URL is a credential, so it must not be logged; the ``repr`` omits it.
    """

    method: str
    url: str = field(repr=False)
    headers: Mapping[str, str]
    """Headers the request must have, with exactly these values."""
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class Swept:
    """How many old objects a sweep deleted, and how many it could not delete."""

    deleted: int
    failed: int


class StorageBackend(Protocol):
    """Stores whole objects under slash-separated keys.

    Key segments are lower-case letters, digits and underscores; every method
    raises ``ValueError`` for any other key. ``tests/storage_contract.py`` is the
    contract each driver must pass.
    """

    @property
    def backend(self) -> str:
        """The driver's name in ``OCRD_STORAGE_BACKEND``."""
        ...

    def check(self) -> None:
        """Raise :class:`ConfigurationError` or ``OSError`` if objects cannot be stored now."""
        ...

    def put(self, key: str, content: IO[bytes]) -> None:
        """Store ``content``, read to its end, replacing any object at ``key``.

        If reading or storing fails, whatever was at ``key`` before is unchanged.
        """
        ...

    def get(self, key: str) -> BinaryIO:
        """The object's content, for the caller to close; raises :class:`ObjectNotFoundError`."""
        ...

    def size(self, key: str) -> int:
        """The object's size in bytes; raises :class:`ObjectNotFoundError`."""
        ...

    def exists(self, key: str) -> bool:
        """Whether there is an object at ``key``."""
        ...

    def delete(self, key: str) -> None:
        """Remove the object at ``key``, if there is one."""
        ...

    def delete_all(self, prefix: str) -> None:
        """Remove every object whose key starts with ``prefix``, which need not end at a slash.

        Only those that :func:`is_stored_key` recognizes. Raises the first error, and may then
        have left others behind.
        """
        ...

    def sweep(self, prefix: str, stored_before: datetime) -> Swept:
        """Delete the objects stored before then whose key starts with ``prefix`` and a slash.

        Only those that :func:`is_stored_key` recognizes: others were not stored by the
        service. An object that cannot be deleted is logged and skipped.
        """
        ...

    def presign_put(self, key: str, *, size: int, sha256: str, seconds: int) -> PresignedRequest:
        """A request that stores ``size`` bytes with this hexadecimal SHA-256 at ``key``.

        Raises :class:`PresigningUnavailableError` if the driver has no such requests.
        """
        ...

    def presign_get(
        self, key: str, *, content_type: str, content_disposition: str, seconds: int
    ) -> PresignedRequest:
        """A request that reads the object at ``key``, answered with these two headers.

        Does not check that there is an object. Raises :class:`PresigningUnavailableError`
        if the driver has no such requests.
        """
        ...


def storage_settings_from_env(environ: Mapping[str, str] | None = None) -> StorageSettings:
    """The settings of the driver that ``OCRD_STORAGE_BACKEND`` names, by default the local one.

    Raises :class:`ConfigurationError` when a setting is missing or invalid.
    """
    env = os.environ if environ is None else environ
    backend = env.get("OCRD_STORAGE_BACKEND", "").strip() or "local"
    if backend == "s3":
        try:
            from .s3_storage import S3Settings
        except ModuleNotFoundError as exc:
            if (exc.name or "").split(".")[0] not in ("boto3", "botocore"):
                raise
            raise ConfigurationError(
                "OCRD_STORAGE_BACKEND=s3 needs boto3; install it with pip install 'ocrd-v2[s3]'."
            ) from None
        return S3Settings.from_env(env)
    if backend != "local":
        raise ConfigurationError(f"OCRD_STORAGE_BACKEND must be local or s3, got {backend!r}")
    storage_dir = env.get("OCRD_STORAGE_DIR", "").strip()
    if not storage_dir:
        raise ConfigurationError(
            "Set OCRD_STORAGE_DIR to the directory that will hold documents and artifacts."
        )
    return Path(storage_dir)


def open_storage(settings: StorageSettings) -> StorageBackend:
    """The storage driver for ``settings``; raises :class:`ConfigurationError` if it is unusable."""
    if isinstance(settings, Path):
        return LocalStorage(settings)
    from .s3_storage import S3Storage

    storage = S3Storage(settings)
    storage.check()
    for problem in storage.lifecycle_problems():
        _log.warning("%s See `ocrd-v2 storage lifecycle --apply`.", problem)
    return storage


def check_key(key: str) -> str:
    """``key``, or ``ValueError`` if it is not a well-formed object key."""
    if _KEY.fullmatch(key) is None:
        raise ValueError(f"malformed object key {key!r}")
    return key


class LocalStorage:
    """A :class:`StorageBackend` that keeps each object as a file under ``root``.

    Meant for development and tests. It does not force writes to disk, so a power loss can
    lose recent objects. On Windows, replacing or deleting an object fails while it is being
    read, so simultaneous finalizes of one upload can fail there; retrying succeeds.
    """

    backend = "local"

    def __init__(self, root: Path) -> None:
        self._root = root
        self._partial = root / _PARTIAL_DIR
        try:
            self._partial.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ConfigurationError(f"OCRD_STORAGE_DIR is not usable: {exc}") from exc

    def check(self) -> None:
        # Fails if the directory is gone, read-only or full, as after a lost mount.
        with tempfile.TemporaryFile(dir=self._partial) as probe:
            probe.write(b"ok")

    def put(self, key: str, content: IO[bytes]) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(dir=self._partial)
        try:
            with os.fdopen(descriptor, "wb") as partial:
                shutil.copyfileobj(content, partial)
            os.replace(name, path)
        except BaseException:
            os.unlink(name)
            raise

    def get(self, key: str) -> BinaryIO:
        path = self._file(key)
        try:
            return path.open("rb")
        except FileNotFoundError:
            raise object_not_found(key) from None

    def size(self, key: str) -> int:
        path = self._file(key)
        try:
            return path.stat().st_size
        except FileNotFoundError:
            raise object_not_found(key) from None

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()

    def delete(self, key: str) -> None:
        path = self._path(key)
        if path.is_file():
            path.unlink(missing_ok=True)

    def delete_all(self, prefix: str) -> None:
        start = self._path(prefix)
        for path in list(start.parent.glob(f"{start.name}*")):
            key = path.relative_to(self._root).as_posix()
            if is_stored_key(key):
                self.delete(key)

    def sweep(self, prefix: str, stored_before: datetime) -> Swept:
        """As for every driver. Also deletes the partial files of processes that were killed."""
        stored = (
            path
            for path in self._path(prefix).rglob("*")
            if is_stored_key(path.relative_to(self._root).as_posix())
        )
        objects = _delete_files(stored, stored_before)
        partial = _delete_files(self._partial.glob(f"{tempfile.gettempprefix()}*"), stored_before)
        return Swept(objects.deleted, objects.failed + partial.failed)

    def presign_put(self, key: str, *, size: int, sha256: str, seconds: int) -> PresignedRequest:
        check_key(key)
        raise PresigningUnavailableError(_NO_PRESIGNING)

    def presign_get(
        self, key: str, *, content_type: str, content_disposition: str, seconds: int
    ) -> PresignedRequest:
        check_key(key)
        raise PresigningUnavailableError(_NO_PRESIGNING)

    def _path(self, key: str) -> Path:
        return self._root / check_key(key)

    def _file(self, key: str) -> Path:
        path = self._path(key)
        if not path.is_file():  # also a directory: a prefix of other keys
            raise object_not_found(key)
        return path


def _delete_files(paths: Iterable[Path], modified_before: datetime) -> Swept:
    deleted = failed = 0
    for path in paths:
        try:
            if path.is_file() and path.stat().st_mtime < modified_before.timestamp():
                path.unlink()
                deleted += 1
        except FileNotFoundError:  # someone else deleted it
            pass
        except OSError:
            _log.warning("Could not delete %s", path, exc_info=True)
            failed += 1
    return Swept(deleted, failed)


def object_not_found(key: str) -> ObjectNotFoundError:
    return ObjectNotFoundError(f"There is no stored object at {key!r}.")
