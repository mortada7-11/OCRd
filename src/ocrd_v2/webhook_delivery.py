"""Delivering webhooks: signed HTTP requests to URLs that clients chose.

Requests are signed as the Standard Webhooks specification says
(https://www.standardwebhooks.com), so receivers can verify them with its libraries.

A client must not be able to use the service to reach internal hosts. Only public
addresses, and networks that the operator allows, are contacted. The address that was
checked is the one connected to, and redirects are not followed.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import logging
import os
import socket
import ssl
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from urllib.parse import SplitResult, urlsplit

import h11
from opentelemetry.trace import SpanKind

from .errors import ConfigurationError
from .job_records import signing_key
from .telemetry.logs import bound
from .telemetry.names import Attribute, Span
from .telemetry.tracing import Attributes, continued, mark_failed, span
from .webhooks import AttemptError, DueDelivery, Outcome, WebhookOutbox

_log = logging.getLogger(__name__)

REQUEST_SECONDS = 15.0
"""How long a receiver has to accept the connection and answer."""
_THREADS = 4
"""How many attempts one worker makes at once."""
_POLL_SECONDS = 2.0
_OUTAGE_SECONDS = 5.0
_STOP_SECONDS = REQUEST_SECONDS + 5
"""How long stopping waits for running attempts; a DNS lookup can take longer."""
_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")
_PUBLIC_IPV6 = ipaddress.IPv6Network("2000::/3")
"""The only range that public IPv6 addresses are assigned from."""
_AZURE_HOST = ipaddress.IPv4Address("168.63.129.16")
"""A public address that reaches the host's own services from inside Azure."""

IpAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IpNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


class _UnreachableError(Exception):
    """The receiver's host cannot or must not be contacted."""

    def __init__(self, error: AttemptError) -> None:
        super().__init__(error.value)
        self.error = error


class WebhookSender:
    """Makes the HTTP requests, to public addresses and those in ``allowed_networks``."""

    def __init__(
        self, *, allowed_networks: Sequence[IpNetwork] = (), timeout: float = REQUEST_SECONDS
    ) -> None:
        self._allowed_networks = tuple(allowed_networks)
        self._timeout = timeout
        self._tls = ssl.create_default_context()

    @classmethod
    def from_env(
        cls, environ: Mapping[str, str] | None = None, *, timeout: float = REQUEST_SECONDS
    ) -> WebhookSender:
        """A sender that may also contact ``OCRD_WEBHOOK_ALLOWED_NETWORKS``.

        Raises :class:`ConfigurationError` if that is not a comma-separated list of networks.
        """
        env = os.environ if environ is None else environ
        names = env.get("OCRD_WEBHOOK_ALLOWED_NETWORKS", "").split(",")
        try:
            networks = [ipaddress.ip_network(name.strip()) for name in names if name.strip()]
        except ValueError as exc:
            raise ConfigurationError(
                "OCRD_WEBHOOK_ALLOWED_NETWORKS must be a comma-separated list of networks, e.g."
                f" 10.0.0.0/8,192.168.1.5/32: {exc}"
            ) from None
        return cls(allowed_networks=networks, timeout=timeout)

    def send(self, delivery: DueDelivery) -> Outcome:
        """Make one attempt. Failures are outcomes, not exceptions."""
        url = urlsplit(delivery.webhook.url)
        deadline = _Deadline(self._timeout)
        http = h11.Connection(h11.CLIENT)
        try:
            with self._connect(url, deadline) as sock:
                sock.settimeout(deadline.remaining())
                sock.sendall(_request(http, url, delivery))
                status = _response_status(http, sock, deadline)
        except _UnreachableError as exc:
            return Outcome(None, exc.error)
        except TimeoutError:
            return Outcome(None, AttemptError.TIMED_OUT)
        except ssl.SSLError:
            return Outcome(None, AttemptError.TLS_FAILED)
        except h11.RemoteProtocolError:
            return Outcome(None, AttemptError.INVALID_RESPONSE)
        except OSError:
            return Outcome(None, AttemptError.CONNECTION_FAILED)
        return Outcome(status, None if 200 <= status < 300 else AttemptError.UNSUCCESSFUL_RESPONSE)

    def _connect(self, url: SplitResult, deadline: _Deadline) -> socket.socket:
        """A connection to the first permitted address of the URL's host that accepts one."""
        host = url.hostname
        assert host is not None, "checked when the job was submitted"
        port = url.port or (443 if url.scheme == "https" else 80)
        try:
            found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except (socket.gaierror, UnicodeError):  # the latter for names that DNS cannot hold
            raise _UnreachableError(AttemptError.HOST_NOT_FOUND) from None
        addresses = [str(sockaddr[0]) for *_, sockaddr in found]
        permitted = [address for address in addresses if self._permits(address)]
        if not permitted:
            raise _UnreachableError(AttemptError.ADDRESS_NOT_ALLOWED)
        for untried in range(len(permitted), 0, -1):
            # Each gets a share of the time, with one share left for the request.
            limit = deadline.remaining() / (untried + 1)
            try:
                sock = socket.create_connection((permitted[-untried], port), limit)
                break
            except OSError:
                if untried == 1:
                    raise
        if url.scheme != "https":
            return sock
        try:
            sock.settimeout(deadline.remaining())
            return self._tls.wrap_socket(sock, server_hostname=host)
        except BaseException:
            sock.close()
            raise

    def _permits(self, name: str) -> bool:
        address = _effective_address(ipaddress.ip_address(name))
        if any(address in network for network in self._allowed_networks):
            return True
        if isinstance(address, ipaddress.IPv6Address) and address not in _PUBLIC_IPV6:
            return False
        return address.is_global and not address.is_multicast and address != _AZURE_HOST


class WebhookDeliverer:
    """Delivers webhooks when they are due."""

    def __init__(self, outbox: WebhookOutbox, sender: WebhookSender) -> None:
        self._outbox = outbox
        self._sender = sender
        self._stopping = threading.Event()

    @contextmanager
    def running(self) -> Iterator[None]:
        """Deliver from background threads while the block runs.

        Leaving the block waits for the attempts that are being made, for a limited time.
        """
        threads = [
            threading.Thread(target=self._run, name=f"webhooks-{number}", daemon=True)
            for number in range(1, _THREADS + 1)
        ]
        for thread in threads:
            thread.start()
        try:
            yield
        finally:
            self._stopping.set()
            until = time.monotonic() + _STOP_SECONDS
            for thread in threads:
                thread.join(max(0.0, until - time.monotonic()))

    def run_pending(self) -> None:
        """Make the attempts that are due now, then return: :meth:`running` for tests."""
        while self._deliver_next():
            pass

    def _run(self) -> None:
        while not self._stopping.is_set():
            try:
                if not self._deliver_next():
                    self._stopping.wait(_POLL_SECONDS)
            except Exception:
                _log.exception("Webhooks could not be delivered; trying again")
                self._stopping.wait(_OUTAGE_SECONDS)

    def _deliver_next(self) -> bool:
        """Make the next attempt that is due; False if none is."""
        delivery = self._outbox.claim_due()
        if delivery is None:
            return False
        # Neither the span nor the log has the URL, because applications put tokens in URLs.
        attributes: Attributes = {
            Attribute.JOB_ID: delivery.job_id,
            Attribute.ATTEMPT: delivery.attempt,
        }
        parent = continued(delivery.traceparent)
        with (
            bound(
                job_id=delivery.job_id,
                key_prefix=delivery.key_prefix,
                delivery_id=delivery.id,
                attempt=delivery.attempt,
            ),
            span(Span.WEBHOOK_ATTEMPT, attributes, parent=parent, kind=SpanKind.CLIENT) as current,
        ):
            outcome = self._sender.send(delivery)
            current.set_attribute(Attribute.OUTCOME, outcome.error or "delivered")
            if outcome.error is not None:
                mark_failed(current, outcome.error)
                _log.warning(
                    "Webhook %s for job %s: attempt %d failed: %s (HTTP status %s)",
                    delivery.id,
                    delivery.job_id,
                    delivery.attempt,
                    outcome.error,
                    outcome.response_status,
                )
            self._outbox.record(delivery, outcome)
        return True


class _Deadline:
    """A time limit on several socket operations together."""

    def __init__(self, seconds: float) -> None:
        self._at = time.monotonic() + seconds

    def remaining(self) -> float:
        """The seconds left; raises ``TimeoutError`` when there are none."""
        seconds = self._at - time.monotonic()
        if seconds <= 0:
            raise TimeoutError
        return seconds


def _effective_address(address: IpAddress) -> IpAddress:
    """The IPv4 address that an IPv6 address stands for, if it does."""
    if isinstance(address, ipaddress.IPv6Address):
        if address in _NAT64:
            return ipaddress.IPv4Address(address.packed[-4:])
        return address.ipv4_mapped or address.sixtofour or address
    return address


def _request(http: h11.Connection, url: SplitResult, delivery: DueDelivery) -> bytes:
    timestamp = int(delivery.started_at.timestamp())
    headers = [
        ("Host", url.netloc),
        ("User-Agent", "OCRd-V2"),
        ("Content-Type", "application/json"),
        ("Content-Length", str(len(delivery.body))),
        ("Connection", "close"),
        ("webhook-id", delivery.id),
        ("webhook-timestamp", str(timestamp)),
        ("webhook-signature", _signature(delivery, timestamp)),
    ]
    target = (url.path or "/") + (f"?{url.query}" if url.query else "")
    head = http.send(h11.Request(method="POST", target=target, headers=headers))
    body = http.send(h11.Data(data=delivery.body))
    http.send(h11.EndOfMessage())
    return (head or b"") + (body or b"")


def _signature(delivery: DueDelivery, timestamp: int) -> str:
    """The ``webhook-signature`` header: version 1, HMAC-SHA256."""
    signed = f"{delivery.id}.{timestamp}.".encode() + delivery.body
    digest = hmac.new(signing_key(delivery.webhook.secret), signed, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode()


def _response_status(http: h11.Connection, sock: socket.socket, deadline: _Deadline) -> int:
    """The status of the final response. Its body is not read."""
    while not isinstance(event := http.next_event(), h11.Response):
        if event is h11.NEED_DATA:
            sock.settimeout(deadline.remaining())
            http.receive_data(sock.recv(4096))
    return event.status_code
