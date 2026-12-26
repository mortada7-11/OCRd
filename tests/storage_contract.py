"""The contract every ``StorageBackend`` driver must meet.

A driver's tests subclass :class:`StorageBackendContract` and provide a ``storage``
fixture returning an empty backend (see ``test_storage.py``).
"""

import io
from datetime import UTC, datetime, timedelta

import pytest

from ocrd_v2.artifacts import ArtifactKind
from ocrd_v2.errors import ObjectNotFoundError
from ocrd_v2.storage import (
    STORED_PREFIXES,
    Swept,
    artifact_key,
    checkpoint_key,
    checkpoint_prefix,
    page_bundle_key,
    parsed_document_key,
    quarantine_key,
    source_key,
)

ID = "0" * 32
KEY = f"quarantine/uploads/upl_{ID}"


class BrokenStream(io.RawIOBase):
    """A source that fails after its first bytes, like a dropped connection."""

    def __init__(self) -> None:
        self._sent = False

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        if self._sent:
            raise ConnectionError("connection lost")
        self._sent = True
        return b"partial"


def read(storage, key: str) -> bytes:
    with storage.get(key) as stream:
        return stream.read()


class StorageBackendContract:
    def test_a_usable_backend_passes_its_check(self, storage):
        storage.check()

        assert storage.backend in ("local", "s3")

    def test_a_stored_object_can_be_read_back(self, storage):
        storage.put(KEY, io.BytesIO(b"\x00scan\r\n\xff"))

        assert storage.exists(KEY)
        assert storage.size(KEY) == 8
        assert read(storage, KEY) == b"\x00scan\r\n\xff"

    def test_an_object_can_be_read_in_parts(self, storage):
        storage.put(KEY, io.BytesIO(b"abcdef"))

        with storage.get(KEY) as stream:
            assert [stream.read(4), stream.read(4), stream.read(4)] == [b"abcd", b"ef", b""]

    def test_an_empty_object_exists(self, storage):
        storage.put(KEY, io.BytesIO(b""))

        assert storage.exists(KEY)
        assert storage.size(KEY) == 0
        assert read(storage, KEY) == b""

    def test_putting_an_existing_key_replaces_the_object(self, storage):
        storage.put(KEY, io.BytesIO(b"first version"))
        storage.put(KEY, io.BytesIO(b"second"))

        assert read(storage, KEY) == b"second"

    @pytest.mark.parametrize("size", [5, 9 << 20], ids=["small", "large"])
    def test_putting_leaves_the_callers_file_open(self, storage, size):
        content = io.BytesIO(bytes(size))

        storage.put(KEY, content)

        assert not content.closed
        assert storage.size(KEY) == size

    def test_keys_are_independent(self, storage):
        storage.put("documents/source/src_1", io.BytesIO(b"one"))
        storage.put("documents/source/src_2", io.BytesIO(b"two"))
        storage.delete("documents/source/src_1")

        assert not storage.exists("documents/source/src_1")
        assert read(storage, "documents/source/src_2") == b"two"

    def test_a_missing_object_is_reported(self, storage):
        assert not storage.exists(KEY)
        with pytest.raises(ObjectNotFoundError):
            storage.size(KEY)
        with pytest.raises(ObjectNotFoundError):
            storage.get(KEY)

    def test_a_key_prefix_is_not_an_object(self, storage):
        storage.put(KEY, io.BytesIO(b"scan"))

        assert not storage.exists("quarantine/uploads")
        with pytest.raises(ObjectNotFoundError):
            storage.size("quarantine/uploads")
        with pytest.raises(ObjectNotFoundError):
            storage.get("quarantine/uploads")
        storage.delete("quarantine/uploads")
        assert read(storage, KEY) == b"scan"

    def test_deleting_is_idempotent(self, storage):
        storage.put(KEY, io.BytesIO(b"scan"))

        storage.delete(KEY)
        storage.delete(KEY)

        assert not storage.exists(KEY)

    def test_a_failed_put_stores_nothing(self, storage):
        with pytest.raises(ConnectionError):
            storage.put(KEY, BrokenStream())

        assert not storage.exists(KEY)

    def test_a_failed_put_keeps_the_previous_object(self, storage):
        storage.put(KEY, io.BytesIO(b"previous"))

        with pytest.raises(ConnectionError):
            storage.put(KEY, BrokenStream())

        assert read(storage, KEY) == b"previous"

    def test_sweeping_deletes_the_old_objects_under_a_prefix(self, storage):
        pages, document = f"work/pages/job_{ID}_1", f"work/document/job_{ID}_12"
        for key in (pages, document, KEY):
            storage.put(key, io.BytesIO(b"x"))
        hour = timedelta(hours=1)  # the server's clock may differ a little

        assert storage.sweep("work", datetime.now(UTC) - hour) == Swept(deleted=0, failed=0)
        assert storage.exists(pages)
        assert storage.sweep("work", datetime.now(UTC) + hour) == Swept(deleted=2, failed=0)

        assert not storage.exists(pages)
        assert not storage.exists(document)
        assert storage.exists(KEY)

    @pytest.mark.parametrize("prefix", STORED_PREFIXES)
    def test_every_kind_of_object_is_swept(self, storage, prefix):
        keys = [
            quarantine_key(f"upl_{ID}"),
            source_key(f"src_{ID}"),
            *(artifact_key(kind.value, f"art_{ID}") for kind in ArtifactKind),
            page_bundle_key(f"job_{ID}", 1),
            parsed_document_key(f"job_{ID}", 1),
            checkpoint_key(f"job_{ID}", attempt=1, page=0),
        ]
        for key in keys:
            storage.put(key, io.BytesIO(b"x"))
        swept = [key for key in keys if key.startswith(f"{prefix}/")]

        deleted = storage.sweep(prefix, datetime.now(UTC) + timedelta(hours=1)).deleted

        assert swept and deleted == len(swept)
        assert [key for key in keys if not storage.exists(key)] == swept

    def test_sweeping_leaves_what_the_service_did_not_store(self, storage):
        """The operator may have chosen a directory or bucket that others use as well."""
        foreign = [
            f"documents/source/scan_{ID}",
            f"documents/source/src_{ID}_copy",
            f"documents/source/2024/src_{ID}",
            "documents/source/src_1",
            f"artifacts/art_{ID}",
            f"artifacts/txt/art_{ID.replace('0', 'z')}",
            f"work/pages/job_{ID}",
            f"work/checkpoints/job_{ID}_1",
            "workshop/notes",
        ]
        for key in foreign:
            storage.put(key, io.BytesIO(b"x"))

        for prefix in (*STORED_PREFIXES, "documents", "work"):
            swept = storage.sweep(prefix, datetime.now(UTC) + timedelta(hours=1))
            assert swept == Swept(deleted=0, failed=0)

        assert all(storage.exists(key) for key in foreign)

    def test_sweeping_an_empty_storage_deletes_nothing(self, storage):
        assert storage.sweep("work", datetime.now(UTC)) == Swept(deleted=0, failed=0)

    def test_everything_under_a_prefix_can_be_deleted_at_once(self, storage):
        job, other = f"job_{ID}", f"job_{'1' * 32}"
        own = [checkpoint_key(job, attempt=a, page=p) for a in (1, 2) for p in range(12)]
        kept = [
            checkpoint_key(other, attempt=1, page=0),
            page_bundle_key(job, 1),
            f"{checkpoint_prefix(job)}notes",  # not the service's
        ]
        for key in (*own, *kept):
            storage.put(key, io.BytesIO(b"x"))

        storage.delete_all(checkpoint_prefix(job))
        storage.delete_all(checkpoint_prefix(job))

        assert not any(storage.exists(key) for key in own)
        assert all(storage.exists(key) for key in kept)

    def test_deleting_all_of_nothing_does_nothing(self, storage):
        storage.delete_all(checkpoint_prefix(f"job_{ID}"))

    @pytest.mark.parametrize(
        "key",
        ["", "/etc/passwd", "../outside", "a/../../b", "a//b", "a/", "a\\b", "C:/x", "a/./b", "scan.pdf", "a\n"],
    )
    def test_malformed_keys_are_refused(self, storage, key):
        with pytest.raises(ValueError):
            storage.put(key, io.BytesIO(b"x"))
        with pytest.raises(ValueError):
            storage.get(key)
        with pytest.raises(ValueError):
            storage.size(key)
        with pytest.raises(ValueError):
            storage.exists(key)
        with pytest.raises(ValueError):
            storage.delete(key)
        with pytest.raises(ValueError):
            storage.delete_all(key)
        with pytest.raises(ValueError):
            storage.sweep(key, datetime.now(UTC))
        with pytest.raises(ValueError):
            storage.presign_put(key, size=1, sha256="0" * 64, seconds=60)
        with pytest.raises(ValueError):
            storage.presign_get(
                key, content_type="text/plain", content_disposition="attachment", seconds=60
            )
