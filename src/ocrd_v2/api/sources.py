"""Source routes: delete (requires the ``parse`` scope). Finalizing an upload creates a source."""

from __future__ import annotations

from fastapi import APIRouter

from .errors import AUTH_RESPONSES, SOURCE_DELETE_RESPONSES
from .jobs import JobRetention, ParseKey

router = APIRouter(prefix="/v1/sources", tags=["uploads"], responses=AUTH_RESPONSES)


@router.delete(
    "/{source_id}",
    status_code=204,
    responses=SOURCE_DELETE_RESPONSES,
    summary="Delete a source without jobs",
    description=(
        "Deletes a document that was uploaded but has no jobs, so that it no longer counts"
        " against the key's storage quota. A source that has jobs is deleted with the last one."
        " Requires `parse`."
    ),
)
def delete_source(source_id: str, retention: JobRetention, key: ParseKey) -> None:
    retention.delete_source(key, source_id)
