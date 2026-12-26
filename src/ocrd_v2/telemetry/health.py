"""Readiness: whether what a service depends on is available.

The API and the workers each check their own dependencies, with the checks in ``service_checks``.
A worker also uses the result itself, to leave jobs in the queue that it could only fail.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Collection, Mapping
from concurrent.futures import Future, wait
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from . import metrics

_log = logging.getLogger(__name__)

CHECK_SECONDS = 5.0
"""How long a dependency has to answer, not counting the time in which this process cannot run."""
_WAIT_SECONDS = 0.1
"""How long to wait for the answers at a time."""
_STUCK_SECONDS = 60.0
"""After how long a run is given up, because it may never end; those that end take less."""
_MAX_RUNS = 4
"""How many runs of one function there can be, counting those that were given up."""

LIVENESS_PATH = "/healthz"
READINESS_PATH = "/readyz"
METRICS_PATH = "/metrics"
PROBE_PATHS = frozenset({LIVENESS_PATH, READINESS_PATH, METRICS_PATH})
"""What orchestrators and Prometheus ask for all the time: neither limited, logged nor traced."""

ALIVE = {"status": "ok"}
"""The answer at :data:`LIVENESS_PATH`."""

type Details = Mapping[str, object]
type Check = Callable[[], Details | None]
"""Raises if the dependency is unavailable; may return details, such as versions."""


class Dependency(StrEnum):
    """What a service can depend on."""

    DATABASE = "database"
    QUEUE = "queue"
    """The Redis server, which also counts requests for the rate limits."""
    STORAGE = "storage"
    OFFICE_CONVERTER = "office_converter"
    ENGINE = "engine"


@dataclass(frozen=True, slots=True)
class Report:
    """What was available when readiness was checked."""

    available: Mapping[Dependency, Details]
    unavailable: frozenset[Dependency]
    optional: Mapping[Dependency, Details | None] = field(default_factory=dict)
    """What the process can do without. None if it is unavailable, which is no reason to wait."""

    @property
    def ready(self) -> bool:
        return not self.unavailable

    def as_json(self) -> dict[str, Any]:
        """The answer at :data:`READINESS_PATH`. The logs say what is wrong; this does not."""
        states: dict[str, dict[str, object]] = {
            name.value: {"status": "available", **details}
            for name, details in self.available.items()
        }
        states |= {name.value: {"status": "unavailable"} for name in sorted(self.unavailable)}
        for name, found in self.optional.items():
            status = "unavailable" if found is None else "available"
            states[name.value] = {"status": status, "optional": True, **(found or {})}
        return {"status": "ready" if self.ready else "unavailable", "dependencies": states}


class Readiness:
    """Checks dependencies, all at once, and logs when one becomes unavailable or recovers.

    The ``optional`` ones are only shown. They have no metric, because alerts depend on that.
    """

    def __init__(
        self,
        checks: Mapping[Dependency, Check],
        *,
        optional: Mapping[Dependency, Check] | None = None,
        timeout: float = CHECK_SECONDS,
    ) -> None:
        self._optional = frozenset(optional or {})
        every = {**checks, **(optional or {})}
        self._checks = {name: TimeLimited(check) for name, check in every.items()}
        self._timeout = timeout
        self._down: set[Dependency] = set()
        self._lock = threading.Lock()

    def check(self) -> Report:
        running = {name: check.start() for name, check in self._checks.items()}
        _wait_for(running.values(), self._timeout)
        available: dict[Dependency, Details] = {}
        unavailable = set()
        optional: dict[Dependency, Details | None] = {}
        for name, future in running.items():
            found: Details | None = None
            try:
                found = future.result(0) or {}
            except Exception as exc:
                self._note(name, exc)
            else:
                self._note(name, None)
            if name in self._optional:
                optional[name] = found
            elif found is None:
                unavailable.add(name)
            else:
                available[name] = found
        return Report(available, frozenset(unavailable), optional)

    def _note(self, name: Dependency, error: Exception | None) -> None:
        if name not in self._optional:
            metrics.dependency_checked(name.value, error is None)
        with self._lock:
            changed = (name in self._down) == (error is None)
            (self._down.discard if error is None else self._down.add)(name)
        if not changed:
            return
        fields = {"dependency": name.value}
        if error is None:
            _log.info("The %s is available again", name, extra=fields)
        elif name in self._optional:
            _log.warning(
                "The %s is unavailable; it is optional here", name, exc_info=error, extra=fields
            )
        elif isinstance(error, TimeoutError):
            _log.error("The %s did not answer in %g s", name, self._timeout, extra=fields)
        else:
            _log.error("The %s is unavailable", name, exc_info=error, extra=fields)


def _wait_for(runs: Collection[Future[Any]], seconds: float) -> None:
    """Wait until all ``runs`` have ended, but at most ``seconds`` in which this process can run.

    Paddle holds Python's global lock while a model runs, 8 seconds and more at a time. The answer of
    a dependency cannot be taken in meanwhile, so that time says nothing about the dependency.
    """
    while seconds > 0:
        turn = min(seconds, _WAIT_SECONDS)
        if not wait(runs, turn).not_done:
            return
        seconds -= turn  # and not the time that has passed, which is longer if the lock was held


class TimeLimited[T]:
    """Runs a function in the background, so that callers can stop waiting for it.

    A run is shared by everyone who asks before it ends. One that hangs is given up after a
    while and another is started, but only a few times: runs that hang do not pile up.
    """

    def __init__(self, function: Callable[[], T]) -> None:
        self._function = function
        self._lock = threading.Lock()
        self._runs: list[Future[T]] = []
        """The latest, and those before it that have not ended."""
        self._started = 0.0

    def start(self) -> Future[T]:
        with self._lock:
            now = time.monotonic()
            hung = [run for run in self._runs if not run.done()]
            if self._runs and not self._runs[-1].done():
                stuck = now - self._started > _STUCK_SECONDS
                if not stuck or len(hung) >= _MAX_RUNS:
                    return self._runs[-1]
            run: Future[T] = Future()
            self._runs, self._started = [*hung, run], now
            threading.Thread(target=self._run, args=(run,), daemon=True).start()
            return run

    def _run(self, future: Future[T]) -> None:
        try:
            future.set_result(self._function())
        except BaseException as exc:
            future.set_exception(exc)
