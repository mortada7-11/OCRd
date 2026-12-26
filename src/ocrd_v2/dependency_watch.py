"""What a worker knows about its dependencies: the latest check, and when to make another."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from .telemetry.health import Dependency, Readiness, Report

_log = logging.getLogger(__name__)

_OUTAGE_SECONDS = 5.0
"""How often to check while something is unavailable."""
_CHECK_SECONDS = 15.0
"""How often to check while everything is available, besides whenever a caller asks for it."""
_POLL_SECONDS = 1.0
"""How often to look whether it is time for another check."""


class DependencyWatch:
    """Checks ``readiness`` for a worker, whose stages and background thread both need the answer.

    Without ``readiness`` nothing is ever reported, neither as available nor as unavailable.
    """

    def __init__(self, readiness: Readiness | None) -> None:
        self._readiness = readiness
        self._report = Report({}, frozenset())
        self._checked_at = time.monotonic()
        self._distrusted = True
        self._checking = threading.Lock()

    def check(self) -> Report:
        """What is available now.

        This is what the call found itself. :meth:`latest` may already know something newer,
        which says nothing about the error that made the caller ask.
        """
        if self._readiness is None:
            return self._report
        with self._checking:  # so that an older answer never replaces a newer one
            self._report = report = self._readiness.check()
            self._checked_at = time.monotonic()
        return report

    def is_down(self, dependency: Dependency) -> bool:
        """Whether a check that is made now finds ``dependency`` unavailable."""
        return dependency in self.check().unavailable

    def latest(self) -> Report:
        """What the last check found. Makes one, and waits for it, only after :meth:`distrust`.

        A check of something that hangs takes seconds, in which the stages that do not need it can
        go on, or the worker can stop. :meth:`running` makes the regular ones.
        """
        if self._distrusted:
            self._distrusted = False
            self.check()
        return self._report

    def distrust(self) -> None:
        """Let the next :meth:`latest` make a check, because an outage may have begun."""
        self._distrusted = True

    @contextmanager
    def running(self, on_report: Callable[[Report], None]) -> Iterator[None]:
        """Check regularly from a background thread while the block runs, and pass on every report."""
        if self._readiness is None:
            yield
            return
        done = threading.Event()
        thread = threading.Thread(
            target=self._watch, args=(done, on_report), name="watch-dependencies", daemon=True
        )
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join()

    def _watch(self, done: threading.Event, on_report: Callable[[Report], None]) -> None:
        while not done.wait(_POLL_SECONDS):
            wait = _CHECK_SECONDS if self._report.ready else _OUTAGE_SECONDS
            if time.monotonic() < self._checked_at + wait:
                continue
            try:
                on_report(self.check())
            except Exception:
                _log.warning("Could not check the dependencies or tell the waiting jobs", exc_info=True)
