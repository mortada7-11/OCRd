"""Webhook deliveries: which finished jobs are still to be announced, and how that went.

A delivery is recorded in the transaction that finishes its job, so none is lost.
Workers make the requests with ``ocrd_v2.webhook_delivery``, and record every attempt
through :class:`WebhookOutbox`. ``WebhookLog`` shows the result to the API key that owns
the job.
"""

from __future__ import annotations

import json
import logging
import secrets
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    Column,
    Connection,
    ForeignKey,
    Integer,
    Row,
    Select,
    String,
    Table,
    and_,
    func,
    select,
)
from sqlalchemy.engine import Engine

from .api_keys import ApiKey, Scope, api_keys_table
from .database import Clock, UtcDateTime, metadata, utc_now
from .job_records import Webhook, jobs_table
from .pagination import cursor_pattern, fetch_page
from .telemetry import metrics

_log = logging.getLogger(__name__)

MAX_ATTEMPTS = 8
"""How often a delivery is attempted before it is given up, about two days after the job."""
_FIRST_RETRY_SECONDS = 30.0
_RETRY_FACTOR = 4
"""Every wait is this many times as long as the one before."""
CLAIM_SECONDS = 120.0
"""How long one attempt may take before another worker makes the next one. Longer than a
request's time limit and a slow DNS lookup together."""
CURSOR_PATTERN = cursor_pattern("evt")


class DeliveryStatus(StrEnum):
    """Where a delivery is. The last two are final."""

    PENDING = "pending"
    DELIVERED = "delivered"
    FAILED = "failed"


class AttemptError(StrEnum):
    """Why an attempt failed."""

    HOST_NOT_FOUND = "host_not_found"
    ADDRESS_NOT_ALLOWED = "address_not_allowed"
    CONNECTION_FAILED = "connection_failed"
    TLS_FAILED = "tls_failed"
    TIMED_OUT = "timed_out"
    INVALID_RESPONSE = "invalid_response"
    UNSUCCESSFUL_RESPONSE = "unsuccessful_response"


webhook_deliveries_table = Table(
    "webhook_deliveries",
    metadata,
    Column("id", String(40), primary_key=True),
    Column("job_id", String(40), ForeignKey("jobs.id"), nullable=False, unique=True),
    Column("status", String(20), nullable=False),
    # How many attempts were started.
    Column("attempts", Integer(), nullable=False),
    # While an attempt runs, when its worker is presumed dead. Null once the status is final.
    Column("next_attempt_at", UtcDateTime(), nullable=True, index=True),
    Column("created_at", UtcDateTime(), nullable=False, index=True),
)

webhook_attempts_table = Table(
    "webhook_attempts",
    metadata,
    Column("delivery_id", String(40), ForeignKey("webhook_deliveries.id"), primary_key=True),
    Column("number", Integer(), primary_key=True, autoincrement=False),
    Column("started_at", UtcDateTime(), nullable=False),
    Column("finished_at", UtcDateTime(), nullable=True),
    Column("response_status", Integer(), nullable=True),
    Column("error", String(40), nullable=True),
)


@dataclass(frozen=True, slots=True)
class DueDelivery:
    """An attempt to make now, claimed by one worker."""

    id: str
    job_id: str
    attempt: int
    """1 for the first attempt."""
    started_at: datetime
    webhook: Webhook
    body: bytes
    """The same in every attempt."""
    key_prefix: str
    """The non-secret prefix of the key that owns the job."""
    traceparent: str | None
    """The trace of the request that submitted the job."""


@dataclass(frozen=True, slots=True)
class Outcome:
    """How an attempt went: the receiver's HTTP status if it answered, and what was wrong."""

    response_status: int | None
    error: AttemptError | None


@dataclass(frozen=True, slots=True)
class Attempt:
    """A logged attempt. One without ``finished_at`` is running, or its worker died."""

    started_at: datetime
    finished_at: datetime | None
    response_status: int | None
    error: AttemptError | None


@dataclass(frozen=True, slots=True)
class Delivery:
    """The announcement of one finished job, and the attempts to deliver it so far."""

    id: str
    job_id: str
    key_id: str
    """The API key that owns the job."""
    event: str
    url: str
    status: DeliveryStatus
    created_at: datetime
    next_attempt_at: datetime | None
    attempts: tuple[Attempt, ...]


@dataclass(frozen=True, slots=True)
class DeliveryPage:
    """Part of the delivery log, and the cursor of the next part if there is one."""

    deliveries: list[Delivery]
    next_cursor: str | None


def record_webhook_delivery(conn: Connection, job_id: str, now: datetime) -> None:
    """Record that the job's webhook, if it has one, is to be delivered from now on."""
    url = conn.execute(select(jobs_table.c.webhook_url).where(jobs_table.c.id == job_id)).scalar()
    if url is None:
        return
    conn.execute(
        webhook_deliveries_table.insert().values(
            id=f"evt_{secrets.token_hex(16)}",
            job_id=job_id,
            status=DeliveryStatus.PENDING.value,
            attempts=0,
            next_attempt_at=now,
            created_at=now,
        )
    )


def delete_webhook_delivery(conn: Connection, job_id: str) -> None:
    """Delete the job's delivery, if it has one, and its log. No more attempts are made."""
    deliveries = webhook_deliveries_table.c
    # The lock keeps a worker from starting another attempt.
    delivery_id = conn.scalar(
        select(deliveries.id).where(deliveries.job_id == job_id).with_for_update()
    )
    if delivery_id is not None:
        attempts = webhook_attempts_table.c
        conn.execute(webhook_attempts_table.delete().where(attempts.delivery_id == delivery_id))
        conn.execute(webhook_deliveries_table.delete().where(deliveries.id == delivery_id))


class WebhookOutbox:
    """Hands due deliveries to workers, and records and schedules their attempts."""

    def __init__(
        self, engine: Engine, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        self._engine = engine
        self._clock = clock

    def claim_due(self) -> DueDelivery | None:
        """Start the next attempt that is due, or None if none is.

        If the worker dies during it, the next attempt is due after :data:`CLAIM_SECONDS`.
        """
        while True:
            now = self._clock()
            with self._engine.begin() as conn:
                row = conn.execute(_due(now)).first()
                if row is None:
                    return None
                number = row.attempts + 1
                exhausted = number > MAX_ATTEMPTS  # the last one killed its worker
                if exhausted:
                    given_up = _give_up(conn, row.id, row.job_id)
                else:
                    claimed = _update(
                        conn,
                        row.id,
                        row.attempts,
                        attempts=number,
                        next_attempt_at=now + timedelta(seconds=CLAIM_SECONDS),
                    )
                    if not claimed:  # another worker was faster
                        continue
                    conn.execute(
                        webhook_attempts_table.insert().values(
                            delivery_id=row.id, number=number, started_at=now
                        )
                    )
            if exhausted:
                if given_up:
                    metrics.webhook_settled(DeliveryStatus.FAILED.value)
                continue
            return DueDelivery(
                id=row.id,
                job_id=row.job_id,
                attempt=number,
                started_at=now,
                webhook=Webhook(row.webhook_url, row.webhook_secret),
                body=_event(row),
                key_prefix=row.key_prefix,
                traceparent=row.traceparent,
            )

    def record(self, delivery: DueDelivery, outcome: Outcome) -> None:
        """Log how the attempt went, and settle the delivery or schedule its next attempt."""
        now = self._clock()
        attempts, deliveries = webhook_attempts_table.c, webhook_deliveries_table.c
        settled: DeliveryStatus | None = None
        with self._engine.begin() as conn:
            # First, as everywhere else, so that deleting the delivery cannot deadlock with this.
            conn.execute(
                select(deliveries.id).where(deliveries.id == delivery.id).with_for_update()
            )
            conn.execute(
                webhook_attempts_table.update()
                .where(attempts.delivery_id == delivery.id, attempts.number == delivery.attempt)
                .values(
                    finished_at=now,
                    response_status=outcome.response_status,
                    error=None if outcome.error is None else outcome.error.value,
                )
            )
            if outcome.error is None:
                # Even if another worker has repeated the attempt or given up meanwhile.
                delivered = DeliveryStatus.DELIVERED
                updated = conn.execute(
                    webhook_deliveries_table.update()
                    .where(deliveries.id == delivery.id, deliveries.status != delivered.value)
                    .values(status=delivered.value, next_attempt_at=None)
                )
                _forget_secret(conn, delivery.job_id)
                settled = delivered if updated.rowcount else None
            elif delivery.attempt >= MAX_ATTEMPTS:
                if _give_up(conn, delivery.id, delivery.job_id):
                    settled = DeliveryStatus.FAILED
            else:
                wait = _FIRST_RETRY_SECONDS * _RETRY_FACTOR ** (delivery.attempt - 1)
                due = now + timedelta(seconds=wait)
                _update(conn, delivery.id, delivery.attempt, next_attempt_at=due)
        metrics.webhook_attempt((outcome.error or DeliveryStatus.DELIVERED).value)
        if settled is not None:
            metrics.webhook_settled(settled.value)


class WebhookLog:
    """Reads the deliveries of the jobs an API key owns, or of every job for an admin key."""

    def __init__(self, engine: Engine, *, clock: Clock = utc_now) -> None:
        self._engine = engine
        self._clock = clock

    def list(
        self,
        key: ApiKey,
        *,
        limit: int,
        cursor: str | None = None,
        job_id: str | None = None,
        status: DeliveryStatus | None = None,
    ) -> DeliveryPage:
        """The deliveries, newest first, optionally only a job's or those with a status.

        ``cursor`` is the ``next_cursor`` of the previous page.
        """
        deliveries, attempts = webhook_deliveries_table.c, webhook_attempts_table.c
        query = _with_job().where(jobs_table.c.expires_at > self._clock())
        if not key.has_scope(Scope.ADMIN):
            query = query.where(jobs_table.c.key_id == key.id)
        if job_id is not None:
            query = query.where(deliveries.job_id == job_id)
        if status is not None:
            query = query.where(deliveries.status == status.value)
        with self._engine.connect() as conn:
            rows, next_cursor = fetch_page(
                conn, query, deliveries.created_at, deliveries.id, limit=limit, cursor=cursor
            )
            attempt_rows = conn.execute(
                select(webhook_attempts_table)
                .where(attempts.delivery_id.in_([row.id for row in rows]))
                .order_by(attempts.number)
            ).all()
        made: defaultdict[str, list[Attempt]] = defaultdict(list)
        for row in attempt_rows:
            made[row.delivery_id].append(_row_to_attempt(row))
        return DeliveryPage(
            [_row_to_delivery(row, tuple(made[row.id])) for row in rows], next_cursor
        )


def _with_job() -> Select[Any]:
    """Deliveries, with what they need from their jobs."""
    jobs = jobs_table.c
    return select(
        webhook_deliveries_table,
        jobs.key_id,
        jobs.source_id,
        jobs.status.label("job_status"),
        jobs.error.label("job_error"),
        jobs.webhook_url,
        jobs.webhook_secret,
    ).join_from(webhook_deliveries_table, jobs_table)


def _due(now: datetime) -> Select[Any]:
    """The delivery to attempt next: the longest due, of the key with the fewest attempts running.

    Jobs that have expired are not announced any more: a receiver could not fetch them.
    Without the preference, the backlog of one key whose receiver hangs would occupy every thread.
    """
    deliveries, attempts, jobs = webhook_deliveries_table.c, webhook_attempts_table.c, jobs_table.c
    running = (
        select(jobs.key_id, func.count().label("attempts"))
        .join_from(webhook_deliveries_table, jobs_table)
        .join(
            webhook_attempts_table,
            and_(attempts.delivery_id == deliveries.id, attempts.number == deliveries.attempts),
        )
        .where(deliveries.next_attempt_at > now, attempts.finished_at.is_(None))
        .group_by(jobs.key_id)
        .subquery()
    )
    return (
        _with_job()
        .add_columns(jobs.traceparent, api_keys_table.c.prefix.label("key_prefix"))
        .join(api_keys_table, api_keys_table.c.id == jobs.key_id)
        .outerjoin(running, running.c.key_id == jobs.key_id)
        .where(deliveries.next_attempt_at <= now, jobs.expires_at > now)
        .order_by(func.coalesce(running.c.attempts, 0), deliveries.next_attempt_at)
        .limit(1)
    )


def _give_up(conn: Connection, delivery_id: str, job_id: str) -> bool:
    """Make no more attempts, unless the last one is not the last or has succeeded after all."""
    given_up = _update(
        conn, delivery_id, MAX_ATTEMPTS, status=DeliveryStatus.FAILED.value, next_attempt_at=None
    )
    if given_up:
        _forget_secret(conn, job_id)
        extra = {"delivery_id": delivery_id, "job_id": job_id}
        _log.warning("Webhook %s for job %s: given up", delivery_id, job_id, extra=extra)
    return given_up


def _forget_secret(conn: Connection, job_id: str) -> None:
    """Erase the signing secret of a delivery that needs no more attempts."""
    conn.execute(jobs_table.update().where(jobs_table.c.id == job_id).values(webhook_secret=None))


def _update(conn: Connection, delivery_id: str, attempt: int, **values: Any) -> bool:
    """Change a delivery, unless it is settled or an attempt after ``attempt`` was started."""
    deliveries = webhook_deliveries_table.c
    updated = conn.execute(
        webhook_deliveries_table.update()
        .where(
            deliveries.id == delivery_id,
            deliveries.attempts == attempt,
            deliveries.status == DeliveryStatus.PENDING.value,
        )
        .values(**values)
    )
    return updated.rowcount == 1


def _event_type(row: Row[Any]) -> str:
    return f"job.{row.job_status}"


def _event(row: Row[Any]) -> bytes:
    """The request body. It has no error message or file name: those can quote the document."""
    event = {
        "type": _event_type(row),
        "timestamp": row.created_at.isoformat().replace("+00:00", "Z"),
        "data": {
            "job_id": row.job_id,
            "source_id": row.source_id,
            "status": row.job_status,
            "error_code": None if row.job_error is None else row.job_error["code"],
        },
    }
    return json.dumps(event, separators=(",", ":")).encode()


def _row_to_attempt(row: Row[Any]) -> Attempt:
    return Attempt(
        started_at=row.started_at,
        finished_at=row.finished_at,
        response_status=row.response_status,
        error=None if row.error is None else AttemptError(row.error),
    )


def _row_to_delivery(row: Row[Any], attempts: tuple[Attempt, ...]) -> Delivery:
    return Delivery(
        id=row.id,
        job_id=row.job_id,
        key_id=row.key_id,
        event=_event_type(row),
        url=row.webhook_url,
        status=DeliveryStatus(row.status),
        created_at=row.created_at,
        next_attempt_at=row.next_attempt_at,
        attempts=attempts,
    )
