"""The queue that tells workers which jobs are waiting, on Redis or Valkey.

The database is the record of every job. The queue only wakes workers up, so losing
an entry delays a job but never loses it: ``JobClaims.recover`` queues it again.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from enum import StrEnum
from typing import Any, Protocol
from urllib.parse import urlsplit

import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from .errors import ConfigurationError, QueueUnavailableError

_log = logging.getLogger(__name__)

POP_WAIT_SECONDS = 2.0
"""The longest that ``pop`` may be asked to wait."""
_CONNECT_SECONDS = 3.0
_REPLY_SECONDS = 5.0
"""How long to wait for a reply. Longer than :data:`POP_WAIT_SECONDS`, but short, because
submitting a job waits this long, twice, for a server that has stopped responding."""

_CHECK_KEY = "ocrd:check"
_CHECK_KEY_SECONDS = 60


class Stage(StrEnum):
    """A step of a job. Each has its own queue, and a worker role that takes from it."""

    INGEST = "ingest"
    PARSE = "parse"
    EXPORT = "export"


class JobQueue(Protocol):
    """First-in, first-out queues of job IDs, one per stage.

    Every method raises :class:`QueueUnavailableError` when the queue cannot be reached.
    """

    def push(self, stage: Stage, job_id: str) -> None:
        """Add a job to the end of the stage's queue."""
        ...

    def pop(self, stages: Sequence[Stage], *, wait_seconds: float = 0) -> tuple[Stage, str] | None:
        """Take the oldest job of the first stage that has one, waiting up to ``wait_seconds``.

        ``wait_seconds`` is at most :data:`POP_WAIT_SECONDS`.
        """
        ...

    def waiting(self, stage: Stage) -> set[str]:
        """The jobs in the stage's queue."""
        ...

    def depth(self, stage: Stage) -> int:
        """How many jobs are in the stage's queue."""
        ...

    def check(self) -> None:
        """Do nothing, unless jobs cannot be queued now."""
        ...


class RedisJobQueue:
    """A :class:`JobQueue` that keeps each stage's queue in a Redis or Valkey list."""

    def __init__(self, client: redis.Redis) -> None:
        self._redis: Any = client  # redis-py types replies as sync-or-async unions

    @classmethod
    def from_url(cls, url: str) -> RedisJobQueue:
        """A queue on the server at ``url``. Connects on first use."""
        client = connect_redis(url, connect_seconds=_CONNECT_SECONDS, reply_seconds=_REPLY_SECONDS)
        return cls(client)

    def push(self, stage: Stage, job_id: str) -> None:
        with _reporting_outages():
            self._redis.rpush(_list_name(stage), job_id)

    def pop(self, stages: Sequence[Stage], *, wait_seconds: float = 0) -> tuple[Stage, str] | None:
        with _reporting_outages():
            if wait_seconds > 0:
                names = {_list_name(stage).encode(): stage for stage in stages}
                reply = self._redis.blpop(list(names), timeout=wait_seconds)
                return None if reply is None else (names[reply[0]], reply[1].decode())
            for stage in stages:
                job_id = self._redis.lpop(_list_name(stage))
                if job_id is not None:
                    return stage, job_id.decode()
        return None

    def waiting(self, stage: Stage) -> set[str]:
        with _reporting_outages():
            return {job_id.decode() for job_id in self._redis.lrange(_list_name(stage), 0, -1)}

    def depth(self, stage: Stage) -> int:
        with _reporting_outages():
            return int(self._redis.llen(_list_name(stage)))

    def check(self) -> None:
        # A server that is out of memory, a replica or one that cannot save still answers reads.
        with _reporting_outages():
            self._redis.set(_CHECK_KEY, 1, ex=_CHECK_KEY_SECONDS)


def announce(queue: JobQueue, stage: Stage, job_id: str) -> None:
    """Queue a job that the database already records as waiting for ``stage``.

    An unreachable queue is only logged: a worker queues the job once it recovers.
    """
    try:
        queue.push(stage, job_id)
    except QueueUnavailableError as exc:
        _log.warning("Job %s is waiting for %s but could not be queued: %s", job_id, stage, exc)


def connect_redis(url: str, *, connect_seconds: float, reply_seconds: float) -> redis.Redis:
    """A client for the server at ``url``, which waits twice at most. Connects on first use.

    Raises :class:`ConfigurationError` if ``url`` is malformed.
    """
    try:
        if not _ends_password_early(url):
            return redis.Redis.from_url(
                url,
                socket_connect_timeout=connect_seconds,
                socket_timeout=reply_seconds,
                retry=Retry(NoBackoff(), 1),  # the server may have closed an idle connection
            )
    except ValueError:
        pass  # its message can quote a part of the password
    raise ConfigurationError(
        "OCRD_REDIS_URL is not a usable Redis URL, such as redis://:password@host:6379/0."
        " Percent-encode special characters in the password, for example / as %2F."
    )


def _ends_password_early(url: str) -> bool:
    """Whether a ``/``, ``?`` or ``#`` in the password cuts it off.

    What is before that is then taken for the host and the port, and what is after it for the path
    of a Unix socket. Errors name all of these.
    """
    parts = urlsplit(url)
    if parts.scheme == "unix":  # the path of the socket may have an @
        return ":" in parts.netloc and "@" not in parts.netloc
    before_options = parts.query.partition("=")[0]
    return "@" in parts.path + before_options + parts.fragment


def redis_url_from_env(environ: Mapping[str, str] | None = None) -> str:
    """``OCRD_REDIS_URL``; raises :class:`ConfigurationError` when it is unset."""
    env = os.environ if environ is None else environ
    url = env.get("OCRD_REDIS_URL", "").strip()
    if not url:
        raise ConfigurationError(
            "Set OCRD_REDIS_URL to the Redis or Valkey server, e.g. redis://localhost:6379/0."
        )
    return url


def _list_name(stage: Stage) -> str:
    return f"ocrd:jobs:{stage.value}"


@contextmanager
def _reporting_outages() -> Iterator[None]:
    try:
        yield
    except redis.RedisError as exc:
        raise QueueUnavailableError(f"The job queue is unavailable: {exc}") from exc
