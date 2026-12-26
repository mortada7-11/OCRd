"""The small HTTP server through which a worker shows its health, readiness and metrics."""

from __future__ import annotations

import json
import os
import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ..errors import ConfigurationError
from . import metrics
from .health import ALIVE, LIVENESS_PATH, METRICS_PATH, READINESS_PATH, Readiness

_JSON = "application/json"
_REQUEST_SECONDS = 10.0


@contextmanager
def serving_health(readiness: Readiness, host: str, port: int) -> Iterator[int]:
    """Serve while the block runs, on the port that is yielded: a free one if ``port`` is 0.

    Raises :class:`ConfigurationError` if the address cannot be used.
    """

    class Handler(BaseHTTPRequestHandler):
        timeout = _REQUEST_SECONDS

        def do_GET(self) -> None:
            path = self.path.partition("?")[0]
            if path == LIVENESS_PATH:
                self._answer(200, _JSON, json.dumps(ALIVE).encode())
            elif path == READINESS_PATH:
                report = readiness.check()
                body = json.dumps(report.as_json()).encode()
                self._answer(200 if report.ready else 503, _JSON, body)
            elif path == METRICS_PATH:
                self._answer(200, metrics.CONTENT_TYPE, metrics.exposition())
            else:
                self._answer(404, _JSON, b'{"status": "not found"}')

        def _answer(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass  # it would write plain text to stderr

    try:
        server = _Server((host, port), Handler)
    except (OSError, OverflowError) as exc:
        raise ConfigurationError(
            f"The worker cannot serve its health and metrics on {host} port {port}: {exc}. Choose"
            " another address with --http-host and --http-port; each worker on a host needs its"
            " own port."
        ) from None
    thread = threading.Thread(target=server.serve_forever, name="worker-http", daemon=True)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows this would let two workers share a port, and only one would be reached.
    allow_reuse_address = os.name == "posix"

    def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler]) -> None:
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(address, handler)

    def server_bind(self) -> None:
        if self.address_family == socket.AF_INET6:  # "::" then takes IPv4 connections too
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()

    def handle_error(self, request: object, client_address: object) -> None:
        pass  # a client that hung up; the default prints a traceback with its address
