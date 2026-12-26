"""What an operator sees of the services' telemetry, for the tests; the fixtures are in
``conftest.py``."""

import json
import socket
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from prometheus_client.openmetrics.parser import text_string_to_metric_families


def entries(lines: list[str], **fields) -> list[dict]:
    """The log entries that have these fields."""
    parsed = [json.loads(line) for line in lines]
    return [entry for entry in parsed if fields.items() <= entry.items()]


def scrape(client) -> str:
    response = client.get("/metrics")
    assert response.status_code == 200, response.text
    return response.text


def samples(exposition: str) -> dict[tuple[str, frozenset], float]:
    return {
        (sample.name, frozenset(sample.labels.items())): sample.value
        for family in text_string_to_metric_families(exposition)
        for sample in family.samples
    }


class Meter:
    """How much samples have grown since the meter was made: metrics outlive one test."""

    def __init__(self, client) -> None:
        self._client = client
        self._before = samples(scrape(client))

    def __call__(self, name: str, **labels: str) -> float:
        """The growth of all samples of ``name`` that have ``labels``."""

        def total(values) -> float:
            return sum(
                value
                for (sample, sample_labels), value in values.items()
                if sample == name and labels.items() <= dict(sample_labels).items()
            )

        return total(samples(scrape(self._client))) - total(self._before)


def named(spans, name: str) -> list:
    return [span for span in spans.get_finished_spans() if span.name == name]


def fetch(url: str) -> tuple[int, str, str]:
    """The status, content type and body at ``url``."""
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            return response.status, response.headers["Content-Type"], response.read().decode()
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, exc.headers["Content-Type"], exc.read().decode()


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Collector:
    """An OTLP/HTTP collector that keeps what it receives."""

    def __init__(self) -> None:
        self.received: dict[str, list[bytes]] = {"/v1/traces": [], "/v1/logs": []}
        collector = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                collector.received[self.path].append(body)
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.endpoint = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
