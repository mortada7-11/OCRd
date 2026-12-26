"""Engine-port test doubles shared by several test files."""

from ocrd_v2 import EngineRequest, EngineResult, EngineUnavailableError, FixtureEngine
from ocrd_v2.telemetry.health import Dependency, Readiness


class WidthRecorder:
    """Engine that notes the width of each page it reads, to tell documents apart."""

    def __init__(self) -> None:
        self.widths: list[int] = []

    def parse(self, request: EngineRequest) -> EngineResult:
        self.widths += [page.width for page in request.pages]
        return FixtureEngine().parse(request)


class RecordingEngine:
    """Engine-port spy: records which page indices reach OCR, then delegates."""

    version = FixtureEngine.version

    def __init__(self, inner=None) -> None:
        self.inner = inner or FixtureEngine()
        self.seen_pages: list[int] = []

    def parse(self, request: EngineRequest) -> EngineResult:
        self.seen_pages.extend(page.index for page in request.pages)
        return self.inner.parse(request)


class GoesDown:
    """The fixture engine on a server that stops when it is asked for the page at index ``page``."""

    def __init__(self, page: int | None = 0) -> None:
        self.page = page
        self.up = True
        self.calls = 0

    def check(self) -> None:
        if not self.up:
            raise EngineUnavailableError("vLLM at http://10.0.0.7:8118 is down")

    def parse(self, request: EngineRequest) -> EngineResult:
        self.calls += 1
        if self.page == request.pages[0].index:
            self.up = False
        self.check()
        return FixtureEngine().parse(request)

    def restart(self) -> None:
        """Start the server again, for good."""
        self.page, self.up = None, True

    @property
    def readiness(self) -> Readiness:
        return Readiness({Dependency.ENGINE: self.check})


def stays_down(worker, clock, *, minutes: int) -> None:
    """Let time pass while ``worker`` looks at what is down every minute."""
    for _ in range(minutes):
        clock.advance(minutes=1)
        worker.run_pending()


class WatchingEngine:
    """Calls ``on_page`` with the page index before the fixture engine reads each page."""

    def __init__(self, on_page) -> None:
        self.on_page = on_page

    def parse(self, request):
        self.on_page(request.pages[0].index)
        return FixtureEngine().parse(request)
