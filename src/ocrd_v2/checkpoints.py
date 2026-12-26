"""Checkpoints: what the engine returned for each page of a job, kept until the job ends.

A parse that is interrupted goes on from them. ADR 0009 says how they stay apart.
"""

from __future__ import annotations

import io
import logging
from collections.abc import Iterator

from pydantic import BaseModel, ValidationError

from .engine_port import EngineResult
from .errors import ObjectNotFoundError
from .storage import StorageBackend, checkpoint_key

_log = logging.getLogger(__name__)


class _Checkpoint(BaseModel):
    pipeline_version: str
    result: EngineResult


class JobCheckpoints:
    """The checkpoints of one job, as one attempt at parsing it reads and adds to them.

    Every attempt has keys of its own, so a worker that was replaced cannot overwrite what its
    replacement stored.
    """

    def __init__(
        self,
        storage: StorageBackend,
        job_id: str,
        *,
        attempt: int,
        pages_done: int,
        pipeline_version: str,
    ) -> None:
        self._storage = storage
        self._job_id = job_id
        self._attempt = attempt
        # The page after those that are done can have one too, if an attempt ended just before it
        # reported that page. A first attempt has none, and need not look.
        self._last = pages_done or -1
        """The highest index of a page that can have a checkpoint."""
        self._pipeline_version = pipeline_version

    def load(self, index: int) -> Iterator[EngineResult]:
        """The results of this pipeline version for the page, those of the last attempt first."""
        if index > self._last:
            return
        for attempt in range(self._attempt, 0, -1):
            try:
                with self._storage.get(self._key(attempt, index)) as stream:
                    checkpoint = _Checkpoint.model_validate_json(stream.read())
            except (ObjectNotFoundError, ValidationError):  # another release has another format
                continue
            if checkpoint.pipeline_version == self._pipeline_version:
                yield checkpoint.result

    def save(self, index: int, result: EngineResult) -> None:
        """Keep the page's result. If that fails, only a later attempt has to read it again."""
        checkpoint = _Checkpoint(pipeline_version=self._pipeline_version, result=result)
        content = io.BytesIO(checkpoint.model_dump_json().encode())
        try:
            self._storage.put(self._key(self._attempt, index), content)
        except Exception:
            _log.warning("Could not store a checkpoint of job %s", self._job_id, exc_info=True)
        else:
            self._last = max(self._last, index)

    def _key(self, attempt: int, index: int) -> str:
        return checkpoint_key(self._job_id, attempt=attempt, page=index)
