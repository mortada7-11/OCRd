"""The webhook delivery log (``read`` scope)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from ..api_keys import ApiKey, Scope
from ..jobs import JOB_ID_PATTERN
from ..webhooks import (
    CURSOR_PATTERN,
    Attempt,
    AttemptError,
    Delivery,
    DeliveryStatus,
    WebhookLog,
)
from .auth import require_scope
from .errors import AUTH_RESPONSES

router = APIRouter(
    prefix="/v1/webhook-deliveries", tags=["webhooks"], responses=AUTH_RESPONSES
)


def webhook_log(request: Request) -> WebhookLog:
    log: WebhookLog = request.app.state.webhook_log
    return log


class AttemptOut(BaseModel):
    """One request to the webhook URL."""

    started_at: datetime
    finished_at: datetime | None = Field(
        description="Null while the attempt is running, or if its worker died during it."
    )
    response_status: int | None = Field(description="The HTTP status, if the receiver answered.")
    error: AttemptError | None = Field(
        description=(
            "Why the attempt failed. `host_not_found`: the URL's host name could not be resolved."
            " `address_not_allowed`: the host is on an internal network that the operator has not"
            " allowed. `connection_failed`: the connection was refused or reset. `tls_failed`: the"
            " HTTPS connection failed, for example because of the certificate. `timed_out`: there"
            " was no answer in time. `invalid_response`: the answer was not HTTP, was cut off, or never came before the"
            " connection was closed."
            " `unsuccessful_response`: the status was not 2xx. Redirects are not followed."
        )
    )

    @classmethod
    def of(cls, attempt: Attempt) -> AttemptOut:
        return cls(
            started_at=attempt.started_at,
            finished_at=attempt.finished_at,
            response_status=attempt.response_status,
            error=attempt.error,
        )


class DeliveryOut(BaseModel):
    """The announcement of one finished job."""

    id: str = Field(description="The `webhook-id` header of every attempt.")
    job_id: str
    key_id: str = Field(description="The API key that owns the job.")
    event: str = Field(description="The event's `type`: `job.` and the job's final status.")
    url: str
    status: DeliveryStatus = Field(
        description=(
            "`pending`: an attempt is running or will be made. `delivered`: the receiver answered with a"
            " 2xx status. `failed`: every attempt failed, and no more are made."
        )
    )
    created_at: datetime = Field(description="When the job finished.")
    next_attempt_at: datetime | None = Field(
        description=(
            "When the next attempt is due. While an attempt is running, when it is presumed lost."
            " Null once the status is `delivered` or `failed`."
        )
    )
    attempts: list[AttemptOut] = Field(description="The attempts so far, oldest first.")

    @classmethod
    def of(cls, delivery: Delivery) -> DeliveryOut:
        return cls(
            id=delivery.id,
            job_id=delivery.job_id,
            key_id=delivery.key_id,
            event=delivery.event,
            url=delivery.url,
            status=delivery.status,
            created_at=delivery.created_at,
            next_attempt_at=delivery.next_attempt_at,
            attempts=[AttemptOut.of(attempt) for attempt in delivery.attempts],
        )


class DeliveryList(BaseModel):
    deliveries: list[DeliveryOut]
    next_cursor: str | None = Field(
        description="Pass as `cursor` to get the next deliveries; null when there are no more."
    )


@router.get(
    "",
    summary="List webhook deliveries",
    description=(
        "The deliveries of the key's own jobs, or of every job for an admin key, newest first."
        " A job appears once it has finished, if it was submitted with a webhook. Requires `read`."
    ),
)
def list_deliveries(
    log: Annotated[WebhookLog, Depends(webhook_log)],
    key: Annotated[ApiKey, require_scope(Scope.READ)],
    job_id: Annotated[
        str | None, Query(pattern=JOB_ID_PATTERN, description="Only this job's delivery.")
    ] = None,
    status: Annotated[
        DeliveryStatus | None, Query(description="Only deliveries with this status.")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[
        str | None, Query(pattern=CURSOR_PATTERN, description="`next_cursor` of the previous page.")
    ] = None,
) -> DeliveryList:
    page = log.list(key, limit=limit, cursor=cursor, job_id=job_id, status=status)
    return DeliveryList(
        deliveries=[DeliveryOut.of(delivery) for delivery in page.deliveries],
        next_cursor=page.next_cursor,
    )
