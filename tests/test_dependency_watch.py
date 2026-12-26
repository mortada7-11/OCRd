"""Tests of what a worker knows about its dependencies, also while two threads check them."""

import sys
import threading
import time

import pytest

from ocrd_v2.dependency_watch import DependencyWatch
from ocrd_v2.telemetry.health import Dependency, Readiness, Report

ENGINE = Dependency.ENGINE


class Switch:
    """A dependency that is up or down, and counts how often it is checked."""

    def __init__(self, *, up: bool) -> None:
        self.up, self.checks = up, 0

    def check(self) -> None:
        self.checks += 1
        if not self.up:
            raise OSError("down")


def test_a_check_returns_what_it_found_itself():
    """Another thread can store a newer report before the caller looks at this one."""

    class FindsItsThread:
        def check(self) -> Report:
            return Report({ENGINE: {"thread": threading.get_ident()}}, frozenset())

    watch = DependencyWatch(FindsItsThread())
    foreign, done = [], threading.Event()

    def check_all_the_time() -> None:
        while not done.is_set():
            found = watch.check().available[ENGINE]["thread"]
            if found != threading.get_ident():
                foreign.append(found)

    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    threads = [threading.Thread(target=check_all_the_time) for _ in range(3)]
    try:
        for thread in threads:
            thread.start()
        done.wait(1)
    finally:
        done.set()
        for thread in threads:
            thread.join()
        sys.setswitchinterval(interval)

    assert foreign == []


def test_the_latest_report_is_used_until_there_is_a_reason_to_check():
    engine = Switch(up=True)
    watch = DependencyWatch(Readiness({ENGINE: engine.check}))
    assert watch.latest().ready  # nothing was known, so this checked
    engine.up = False

    assert watch.latest().ready
    assert engine.checks == 1

    watch.distrust()
    assert watch.latest().unavailable == {ENGINE}
    assert watch.latest().unavailable == {ENGINE}
    assert engine.checks == 2


@pytest.mark.parametrize("up", [True, False])
def test_whether_a_dependency_is_down_is_checked_every_time(up):
    engine = Switch(up=not up)
    watch = DependencyWatch(Readiness({ENGINE: engine.check}))
    watch.check()
    engine.up = up

    assert watch.is_down(ENGINE) is not up


def test_without_checks_nothing_is_down():
    watch = DependencyWatch(None)

    with watch.running(lambda report: pytest.fail("there is nothing to report")):
        assert watch.latest().ready
        assert not watch.is_down(ENGINE)


def test_reports_arrive_from_the_background_until_the_block_ends(look_often):
    engine = Switch(up=False)
    watch = DependencyWatch(Readiness({ENGINE: engine.check}))
    seen, back = [], threading.Event()

    def on_report(report: Report) -> None:
        seen.append(report.ready)
        if len(seen) == 1:
            engine.up = True
            raise RuntimeError("an error must not end the thread")
        if report.ready:
            back.set()

    with watch.running(on_report):
        assert back.wait(20)
    checks = engine.checks

    time.sleep(0.05)

    assert seen[0] is False
    assert engine.checks == checks
