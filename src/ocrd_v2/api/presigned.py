"""How the API returns presigned requests, for uploads and artifacts alike."""

from __future__ import annotations

from datetime import datetime

from fastapi import Response
from pydantic import BaseModel, Field

from ..storage import PresignedRequest


class PresignedRequestOut(BaseModel):
    """A request to make directly to storage, without the API key."""

    method: str
    url: str = Field(
        description="Whoever has this URL can use it until it expires, so keep it out of logs."
    )
    headers: dict[str, str] = Field(description="Headers to send, exactly as given.")
    expires_at: datetime = Field(
        description="When the URL stops working. A transfer that has started can still finish."
    )

    @classmethod
    def of(cls, request: PresignedRequest) -> PresignedRequestOut:
        return cls(
            method=request.method,
            url=request.url,
            headers=dict(request.headers),
            expires_at=request.expires_at,
        )


def uncached(response: Response, body: PresignedRequestOut) -> PresignedRequestOut:
    """``body``, after telling caches not to keep ``response``, because it holds a credential."""
    response.headers["Cache-Control"] = "no-store"
    return body
