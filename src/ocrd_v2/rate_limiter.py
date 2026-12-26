"""How many requests a client may send: token buckets in Redis or Valkey.

There is one bucket per API key, and one per address for requests without a valid key.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from time import monotonic
from typing import Any

import redis

from .client_address import client_network
from .errors import RateLimitedError
from .job_queue import connect_redis

_log = logging.getLogger(__name__)

_WAIT_SECONDS = 1.0
"""How long to wait, twice at most, for a server that does not answer. Requests wait too, so
it is short."""
_OUTAGE_SECONDS = 10.0
"""How long to let every request through after the server failed, before asking it again."""

_TAKE_TOKEN = """
-- KEYS[1]: the bucket. ARGV: how many tokens it holds and regains per minute, then the time
-- now, or nothing to use the server's clock, which all API processes share.
-- Takes a token, or returns how many seconds until there is one.
local capacity, now = tonumber(ARGV[1]), tonumber(ARGV[2])
if not now then
  local time = redis.call('TIME')
  now = tonumber(time[1]) + tonumber(time[2]) / 1000000
end
local per_second = capacity / 60
local tokens = capacity
local stored = redis.call('HMGET', KEYS[1], 'tokens', 'at')
if stored[1] then
  local elapsed = math.max(0, now - tonumber(stored[2]))  -- a clock can be set back
  tokens = math.min(capacity, tonumber(stored[1]) + elapsed * per_second)
end
local wait = 0
if tokens >= 1 then
  tokens = tokens - 1
else
  wait = (1 - tokens) / per_second
end
redis.call('HSET', KEYS[1],
  'tokens', string.format('%.17g', tokens), 'at', string.format('%.17g', now))
redis.call('EXPIRE', KEYS[1], 60)  -- by then the bucket is full, like one that does not exist
return string.format('%.17g', wait)
"""


class RateLimiter:
    """Counts requests across all API processes.

    A client can send a minute's worth of requests at once, and regains them evenly. While the
    server cannot be reached, requests are not limited: losing the limit for a while is
    better than losing the API.

    ``clock`` replaces the server's clock in tests.
    """

    def __init__(self, client: redis.Redis, *, clock: Callable[[], float] | None = None) -> None:
        self._take_token: Any = client.register_script(_TAKE_TOKEN)
        self._clock = clock
        self._ask_again_at = 0.0

    @classmethod
    def from_url(cls, url: str) -> RateLimiter:
        """A limiter on the server at ``url``. Connects on first use."""
        return cls(connect_redis(url, connect_seconds=_WAIT_SECONDS, reply_seconds=_WAIT_SECONDS))

    def check_key(self, key_id: str, requests_per_minute: int) -> None:
        """Count a request of the key; raises :class:`RateLimitedError` if it is one too many."""
        wait = self._take(key_id, requests_per_minute)
        if wait:
            raise RateLimitedError(
                f"This API key may send {requests_per_minute} requests per minute. Try again in"
                f" {wait} s, or ask an admin to raise the key's requests_per_minute limit.",
                retry_after=wait,
            )

    def check_address(self, address: str, requests_per_minute: int) -> None:
        """Count a request without a valid key from the client at ``address``.

        Raises :class:`RateLimitedError` if it is one too many.
        """
        wait = self._take(f"address:{client_network(address)}", requests_per_minute)
        if wait:
            raise RateLimitedError(
                f"Your address may send {requests_per_minute} requests per minute without a valid"
                f" API key. Try again in {wait} s, or send a valid key.",
                retry_after=wait,
            )

    def _take(self, bucket: str, requests_per_minute: int) -> int:
        """Take a token, or return after how many seconds there will be one."""
        if monotonic() < self._ask_again_at:
            return 0
        now = "" if self._clock is None else repr(self._clock())
        try:
            reply = self._take_token(keys=[f"ocrd:rate:{bucket}"], args=[requests_per_minute, now])
        except redis.RedisError as exc:
            self._ask_again_at = monotonic() + _OUTAGE_SECONDS
            _log.warning(
                "Request rates are not limited for %d seconds: Redis is unavailable: %s",
                _OUTAGE_SECONDS,
                exc,
            )
            return 0
        return math.ceil(float(reply))
