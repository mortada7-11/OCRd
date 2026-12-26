"""Upload sessions and the source documents they become (quarantine, finalize, promote).

A client declares an upload's size and SHA-256, sends its bytes to a quarantine
object, then finalizes it. Finalize checks the stored bytes against the declaration
and identifies the content, then promotes exactly the bytes it checked to a source.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import IO, NamedTuple

from sqlalchemy import (
    BigInteger,
    Column,
    ColumnElement,
    Connection,
    ForeignKey,
    Row,
    String,
    Table,
    or_,
    select,
)
from sqlalchemy.engine import Engine

from .api_keys import ApiKey, lock_key
from .database import LONG_AGO, Clock, UtcDateTime, metadata, utc_now
from .errors import (
    InputLimitError,
    ObjectNotFoundError,
    OcrdError,
    SourceNotFoundError,
    UploadConflictError,
    UploadNotFoundError,
    UploadVerificationError,
)
from .ingest import sniff_document_mime
from .limits import IngestLimits, check_file_size, format_bytes
from .storage import PresignedRequest, StorageBackend, quarantine_key, source_key
from .telemetry import metrics
from .telemetry.names import Span
from .telemetry.tracing import span

MAX_FILENAME_LENGTH = 255
PRESIGNED_UPLOAD_SECONDS = 120
"""How long a presigned upload can be started for."""
TRANSFER_TIME = timedelta(hours=1)
"""How long one that has started may take, so that what it stores still counts and is deleted.
Enough for 256 MiB at 600 kbit/s. The sweep deletes what even slower ones store."""
UPLOAD_LIFETIME = timedelta(hours=24)
"""When an upload that was not finalized expires, and can no longer be finished."""
DELETE_EXPIRED_AFTER = UPLOAD_LIFETIME + timedelta(seconds=PRESIGNED_UPLOAD_SECONDS)
"""When an expired upload can be deleted: no presigned URL can store its content again."""
_DELETED_AT_ONCE = 50
"""How many expired uploads one request deletes at most, so that it does not take long."""

_log = logging.getLogger(__name__)

_UPLOAD_ID = re.compile(r"upl_[0-9a-f]{32}")
_SOURCE_ID = re.compile(r"src_[0-9a-f]{32}")

uploads_table = Table(
    "uploads",
    metadata,
    Column("id", String(40), primary_key=True),
    Column("key_id", String(32), ForeignKey("api_keys.id"), nullable=False),
    # Allocated with the upload, so a finalize that is retried writes the same object.
    Column("source_id", String(40), nullable=False, unique=True),
    Column("filename", String(MAX_FILENAME_LENGTH), nullable=True),
    Column("size_bytes", BigInteger(), nullable=False),
    Column("sha256", String(64), nullable=False),
    # Also decides when the upload expires. One that is deleted early was created long ago.
    Column("created_at", UtcDateTime(), nullable=False),
    Column("finalized_at", UtcDateTime(), nullable=True),
    # Until when a transfer with a presigned URL may store the content, if there was a URL.
    Column("presigned_until", UtcDateTime(), nullable=True),
)

sources_table = Table(
    "sources",
    metadata,
    Column("id", String(40), primary_key=True),
    Column("key_id", String(32), ForeignKey("api_keys.id"), nullable=False),
    Column("filename", String(MAX_FILENAME_LENGTH), nullable=True),
    Column("mime", String(100), nullable=False),
    Column("size_bytes", BigInteger(), nullable=False),
    Column("sha256", String(64), nullable=False),
    Column("created_at", UtcDateTime(), nullable=False),
    Column("expires_at", UtcDateTime(), nullable=False, index=True),
)


@dataclass(frozen=True, slots=True)
class Upload:
    """An upload session: what the client declared it will send."""

    id: str
    key_id: str
    source_id: str
    filename: str | None
    size_bytes: int
    sha256: str
    created_at: datetime
    finalized_at: datetime | None

    @property
    def expires_at(self) -> datetime:
        """Until when the upload can be finalized."""
        return self.created_at + UPLOAD_LIFETIME

    def check_received(self, size: int) -> None:
        """Raise ``upload_size_mismatch`` once ``size`` bytes are more than were declared."""
        if size > self.size_bytes:
            raise _size_mismatch(self, f"More than {self.size_bytes} bytes were")


@dataclass(frozen=True, slots=True)
class Source:
    """A verified source document, ready to be parsed."""

    id: str
    key_id: str
    filename: str | None
    mime: str
    size_bytes: int
    sha256: str
    created_at: datetime
    expires_at: datetime
    """When the source and its jobs are deleted."""


class ExpiredUpload(NamedTuple):
    """What it takes to delete an upload."""

    id: str
    source_id: str


class UploadService:
    """Runs upload sessions over the service database and object storage.

    ``check_storage_quota`` raises if a key has no room for so many more bytes at that time.
    ``ttl`` is how long a source is kept.
    """

    def __init__(
        self,
        engine: Engine,
        storage: StorageBackend,
        limits: IngestLimits,
        check_storage_quota: Callable[[Connection, ApiKey, int, datetime], None],
        *,
        ttl: timedelta,
        clock: Clock = utc_now,
    ) -> None:
        self._engine = engine
        self._storage = storage
        self._limits = limits
        self._check_storage_quota = check_storage_quota
        self._ttl = ttl
        self._clock = clock

    @span(Span.UPLOAD_CREATE)
    def create(self, key: ApiKey, *, size_bytes: int, sha256: str, filename: str | None) -> Upload:
        """Open an upload session owned by ``key`` for a file of this size and SHA-256.

        Raises :class:`InputLimitError` if the file is over the service's or the key's
        size limit, and :class:`StorageQuotaError` if it does not fit in the key's quota.
        The upload takes up its declared size until it is deleted.
        """
        check_file_size(size_bytes, self._limits)
        if size_bytes > key.limits.upload_bytes:
            raise InputLimitError(
                "file_too_large",
                f"The file is {format_bytes(size_bytes)}, more than this API key's limit of"
                f" {format_bytes(key.limits.upload_bytes)}. Split it, or ask an admin to raise"
                " the key's upload_bytes limit.",
            )
        upload = Upload(
            id=f"upl_{secrets.token_hex(16)}",
            key_id=key.id,
            source_id=f"src_{secrets.token_hex(16)}",
            filename=filename,
            size_bytes=size_bytes,
            sha256=sha256.lower(),
            created_at=self._clock(),
            finalized_at=None,
        )
        delete_expired_uploads(self._engine, self._storage, upload.created_at, key.id)
        with self._engine.begin() as conn:
            lock_key(conn, key.id)  # so that simultaneous uploads count each other
            self._check_storage_quota(conn, key, size_bytes, upload.created_at)
            conn.execute(
                uploads_table.insert().values(
                    id=upload.id,
                    key_id=upload.key_id,
                    source_id=upload.source_id,
                    filename=upload.filename,
                    size_bytes=upload.size_bytes,
                    sha256=upload.sha256,
                    created_at=upload.created_at,
                )
            )
        return upload

    def get_open(self, key: ApiKey, upload_id: str) -> Upload:
        """The upload session, if it can still receive content.

        Raises :class:`UploadNotFoundError`, or ``upload_finalized``.
        """
        upload = self._get(key, upload_id)
        if upload.finalized_at is not None:
            raise UploadConflictError(
                "upload_finalized",
                f"Upload {upload.id!r} is already finalized as source {upload.source_id!r}. Create"
                " a new upload to send another file. To delete the document, delete its jobs, or"
                " the source if it has none.",
            )
        return upload

    @span(Span.UPLOAD_STORE)
    def store_content(self, key: ApiKey, upload_id: str, content: IO[bytes]) -> None:
        """Put ``content``, a seekable file, in quarantine, replacing anything sent before.

        Raises what :meth:`get_open` raises, or ``upload_size_mismatch`` if ``content``
        is longer than declared. Neither keeps ``content``.
        """
        upload = self.get_open(key, upload_id)
        upload.check_received(content.seek(0, os.SEEK_END))
        content.seek(0)
        self._storage.put(quarantine_key(upload.id), content)
        try:
            self.get_open(key, upload_id)
        except (UploadConflictError, UploadNotFoundError):
            # Finalized or expired meanwhile, so this content was not used.
            self._discard(quarantine_key(upload.id))
            raise

    def presign_content(self, key: ApiKey, upload_id: str) -> PresignedRequest:
        """A request that sends the declared content to quarantine without the API.

        It can still be made after a finalize. The source is a copy and does not change, but
        the content then stays in quarantine until garbage collection deletes it.
        Raises what :meth:`get_open` raises, or :class:`PresigningUnavailableError`.
        """
        upload = self.get_open(key, upload_id)
        request = self._storage.presign_put(
            quarantine_key(upload.id),
            size=upload.size_bytes,
            sha256=upload.sha256,
            seconds=PRESIGNED_UPLOAD_SECONDS,
        )
        until = self._clock() + timedelta(seconds=PRESIGNED_UPLOAD_SECONDS) + TRANSFER_TIME
        with self._engine.begin() as conn:
            recorded = conn.execute(
                uploads_table.update()
                .where(*_is_unchanged(upload))
                .values(presigned_until=until)
            )
        if recorded.rowcount == 0:
            self.get_open(key, upload_id)  # raises: it was finalized or deleted meanwhile
        return request

    @span(Span.UPLOAD_FINALIZE)
    def finalize(self, key: ApiKey, upload_id: str) -> Source:
        """Verify the upload's stored content and promote it to a source document.

        Finalizing a finalized upload returns its source, so a client can retry when
        it lost the response. After a failed check the session stays open and the
        client can send the content again.

        Raises :class:`UploadNotFoundError`, :class:`UploadConflictError` when no
        content was sent, :class:`UploadVerificationError` when it is not what was
        declared, and the ingestion errors of :func:`sniff_document_mime` when it is
        not a document that can be parsed.
        """
        upload = self._get(key, upload_id)
        if upload.finalized_at is not None:
            return self._source(upload)
        try:
            content = self._verified_content(upload)
            mime = sniff_document_mime(content, limits=self._limits)
        except OcrdError:
            # A simultaneous finalize may have promoted the content since the check above.
            upload = self._get(key, upload_id)
            if upload.finalized_at is None:
                raise
            return self._source(upload)
        now = self._clock()
        source = Source(
            id=upload.source_id,
            key_id=upload.key_id,
            filename=upload.filename,
            mime=mime,
            size_bytes=len(content),
            sha256=upload.sha256,
            created_at=now,
            expires_at=now + self._ttl,
        )
        # Promote the bytes that were checked, not whatever quarantine holds by now.
        # Simultaneous finalizes write the same bytes here; the first to commit wins.
        self._storage.put(source_key(source.id), io.BytesIO(content))
        if not self._record(upload, source):
            try:
                return self._source(self._get(key, upload_id))
            except UploadNotFoundError:  # expired and deleted meanwhile
                self._discard(source_key(source.id))
                raise
        self._discard(quarantine_key(upload.id))
        return source

    def delete(self, key: ApiKey, upload_id: str) -> None:
        """Delete an upload that is not finalized, with whatever was sent for it.

        The upload is gone at once. While a transfer with a presigned URL may store its content,
        or if that cannot be deleted yet, it still counts against the key's quota, until it is deleted
        like an expired upload.
        Raises what :meth:`get_open` raises.
        """
        upload = self.get_open(key, upload_id)
        # It expires before its content is deleted, so a transfer or finalize that stores
        # something afterwards finds the upload gone, and deletes that itself.
        uploads = uploads_table.c
        with self._engine.begin() as conn:
            expired = conn.execute(
                uploads_table.update()
                .where(uploads.id == upload.id, uploads.finalized_at.is_(None))
                .values(created_at=LONG_AGO)
            )
            writable = conn.scalar(
                select(uploads.id).where(
                    uploads.id == upload.id, uploads.presigned_until > self._clock()
                )
            )
        if expired.rowcount == 0:
            self.get_open(key, upload_id)  # raises: it was finalized or deleted meanwhile
        if writable is None:
            expired_upload = ExpiredUpload(upload.id, upload.source_id)
            _try_to_delete(self._engine, self._storage, expired_upload)
        else:
            self._discard(quarantine_key(upload.id))

    def _discard(self, object_key: str) -> None:
        """Delete an object that is no longer needed; a failure leaves it for garbage collection."""
        try:
            self._storage.delete(object_key)
        except Exception:
            _log.warning("Could not delete %s", object_key, exc_info=True)
            metrics.gc_failed(metrics.GcKind.FILE)

    def _record(self, upload: Upload, source: Source) -> bool:
        """Mark ``upload`` finalized as ``source``.

        False if another finalize already did, or if the upload is being or has been deleted.
        """
        with self._engine.begin() as conn:
            claimed = conn.execute(
                uploads_table.update()
                .where(*_is_unchanged(upload))
                .values(finalized_at=source.created_at)
            )
            if claimed.rowcount == 0:
                return False
            conn.execute(
                sources_table.insert().values(
                    id=source.id,
                    key_id=source.key_id,
                    filename=source.filename,
                    mime=source.mime,
                    size_bytes=source.size_bytes,
                    sha256=source.sha256,
                    created_at=source.created_at,
                    expires_at=source.expires_at,
                )
            )
        return True

    def _get(self, key: ApiKey, upload_id: str) -> Upload:
        """The upload session, if ``key`` created it or is an admin key.

        Raises :class:`UploadNotFoundError`, also if it expired.
        """
        if _UPLOAD_ID.fullmatch(upload_id) is None:  # PostgreSQL refuses NUL in a query
            raise _upload_not_found(upload_id)
        with self._engine.connect() as conn:
            row = conn.execute(select(uploads_table).where(uploads_table.c.id == upload_id)).first()
        if row is None or not key.can_access(row.key_id):
            raise _upload_not_found(upload_id)
        upload = _row_to_upload(row)
        if upload.created_at == LONG_AGO:  # deleted, but its content could not be yet
            raise _upload_not_found(upload_id)
        if upload.finalized_at is None and upload.expires_at <= self._clock():
            raise UploadNotFoundError(
                f"Upload {upload.id!r} expired: it was not finalized within"
                f" {UPLOAD_LIFETIME // timedelta(hours=1)} hours. Create a new upload."
            )
        return upload

    def _source(self, upload: Upload) -> Source:
        """The source a finalized upload became.

        Raises :class:`UploadNotFoundError` if it has expired or was deleted.
        """
        with self._engine.connect() as conn:
            source = _live_source(conn, upload.source_id, self._clock())
        if source is None:
            raise UploadNotFoundError(
                f"The document of upload {upload.id!r} has expired or was deleted. Create a new"
                " upload."
            )
        return source

    def _verified_content(self, upload: Upload) -> bytes:
        """The quarantined bytes, if they have the size and SHA-256 the client declared."""
        key = quarantine_key(upload.id)
        try:
            size = self._storage.size(key)
            if size != upload.size_bytes:  # checked first, so an oversized object is never read
                raise _size_mismatch(upload, f"{size} bytes were")
            with self._storage.get(key) as stream:
                content = stream.read(size + 1)
        except ObjectNotFoundError:
            raise UploadConflictError(
                "upload_content_missing",
                f"Upload {upload.id!r} has no content yet; send the file, then finalize again.",
            ) from None
        actual = hashlib.sha256(content).hexdigest()
        if actual != upload.sha256:
            raise UploadVerificationError(
                "upload_checksum_mismatch",
                f"The content's SHA-256 is {actual}, but {upload.sha256} was declared. Send the"
                " file again, or create a new upload if the declared checksum is wrong.",
            )
        return content


def _is_unchanged(upload: Upload) -> tuple[ColumnElement[bool], ...]:
    """The conditions that an open upload meets until it is finalized or deleted."""
    uploads = uploads_table.c
    return (
        uploads.id == upload.id,
        uploads.finalized_at.is_(None),
        uploads.created_at == upload.created_at,  # deleting it early changes that
    )


def hold_presigned_upload(conn: Connection, source_id: str, now: datetime) -> None:
    """Turn the upload of a deleted source into a deleted upload if it had a URL not long ago.

    It then counts against the quota for as long as a transfer may store its content again.
    """
    uploads = uploads_table.c
    conn.execute(
        uploads_table.update()
        .where(uploads.source_id == source_id, uploads.presigned_until > now)
        .values(finalized_at=None, created_at=LONG_AGO)
    )


def delete_expired_uploads(
    engine: Engine, storage: StorageBackend, now: datetime, key_id: str
) -> None:
    """Delete the key's expired uploads and their content, to make room in its storage quota.

    An upload whose content cannot be deleted is kept, and still counts.
    """
    with engine.connect() as conn:
        uploads = expired_uploads(conn, now, key_id)
    for upload in uploads[:_DELETED_AT_ONCE]:
        if not _try_to_delete(engine, storage, upload):
            return  # the storage is probably down, so the others would fail too


def _try_to_delete(engine: Engine, storage: StorageBackend, upload: ExpiredUpload) -> bool:
    """Delete an expired upload. False if that failed, and is left for the next attempt."""
    try:
        delete_expired_upload(engine, storage, upload)
    except Exception:
        _log.warning("Could not delete expired upload %s", upload.id, exc_info=True)
        metrics.gc_failed(metrics.GcKind.UPLOAD)
        return False
    return True


def expired_uploads(
    conn: Connection, now: datetime, key_id: str | None = None
) -> list[ExpiredUpload]:
    """The uploads to delete, of one key or of all.

    Without those whose content a transfer with a presigned URL may still store.
    """
    presigned_until = uploads_table.c.presigned_until
    query = select(uploads_table.c.id, uploads_table.c.source_id).where(
        uploads_table.c.finalized_at.is_(None),
        uploads_table.c.created_at <= now - DELETE_EXPIRED_AFTER,
        or_(presigned_until.is_(None), presigned_until <= now),
    )
    if key_id is not None:
        query = query.where(uploads_table.c.key_id == key_id)
    return [ExpiredUpload(row.id, row.source_id) for row in conn.execute(query)]


def delete_expired_upload(
    engine: Engine, storage: StorageBackend, upload: ExpiredUpload
) -> bool:
    """Delete an upload and its content. False if it was finalized or deleted meanwhile."""
    unfinished = (uploads_table.c.id == upload.id, uploads_table.c.finalized_at.is_(None))
    # The upload ends before its files are deleted, so a finalize that is about to record its
    # source finds it gone, even if the row cannot be deleted afterwards. Then the row stays.
    with engine.begin() as conn:
        ended = conn.execute(uploads_table.update().where(*unfinished).values(created_at=LONG_AGO))
    if ended.rowcount == 0:
        return False
    storage.delete(quarantine_key(upload.id))
    storage.delete(source_key(upload.source_id))  # of a finalize that stopped halfway
    with engine.begin() as conn:
        deleted = conn.execute(uploads_table.delete().where(*unfinished))
    metrics.gc_deleted(metrics.GcKind.UPLOAD, deleted.rowcount)
    return deleted.rowcount > 0


def fetch_source(conn: Connection, source_id: str) -> Source:
    """The source with this ID, which must exist."""
    row = conn.execute(select(sources_table).where(sources_table.c.id == source_id)).one()
    return _row_to_source(row)


def fetch_owned_source(conn: Connection, key: ApiKey, source_id: str, now: datetime) -> Source:
    """The source, if ``key`` uploaded it or is an admin key.

    It is not deleted before the transaction ends. Raises :class:`SourceNotFoundError`, also
    if the source has expired.
    """
    source = None
    if _SOURCE_ID.fullmatch(source_id) is not None:  # PostgreSQL refuses NUL in a query
        source = _live_source(conn, source_id, now, lock=True)
    if source is None or not key.can_access(source.key_id):
        raise SourceNotFoundError(
            f"No source has ID {source_id!r}. It may have expired, or been deleted, for example"
            " with its last job."
        )
    return source


def _live_source(
    conn: Connection, source_id: str, now: datetime, *, lock: bool = False
) -> Source | None:
    """The source, unless it has expired or was deleted."""
    query = select(sources_table).where(
        sources_table.c.id == source_id, sources_table.c.expires_at > now
    )
    row = conn.execute(query.with_for_update(read=True) if lock else query).first()
    return None if row is None else _row_to_source(row)


def _upload_not_found(upload_id: str) -> UploadNotFoundError:
    return UploadNotFoundError(f"No upload has ID {upload_id!r}.")


def _size_mismatch(upload: Upload, received: str) -> UploadVerificationError:
    return UploadVerificationError(
        "upload_size_mismatch",
        f"{received} received, but {upload.size_bytes} bytes were declared. Send the whole file"
        " again, or create a new upload if the declared size is wrong.",
    )


def _row_to_upload(row: Row[tuple[object, ...]]) -> Upload:
    return Upload(
        id=row.id,
        key_id=row.key_id,
        source_id=row.source_id,
        filename=row.filename,
        size_bytes=row.size_bytes,
        sha256=row.sha256,
        created_at=row.created_at,
        finalized_at=row.finalized_at,
    )


def _row_to_source(row: Row[tuple[object, ...]]) -> Source:
    return Source(
        id=row.id,
        key_id=row.key_id,
        filename=row.filename,
        mime=row.mime,
        size_bytes=row.size_bytes,
        sha256=row.sha256,
        created_at=row.created_at,
        expires_at=row.expires_at,
    )
