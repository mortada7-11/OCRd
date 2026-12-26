"""The form of an API key's token, for the API and for the services that only pass tokens on."""

from __future__ import annotations

import re

TOKEN_PATTERN = r"ocrd_(?P<prefix>[0-9a-f]{12})_(?P<secret>[A-Za-z0-9_-]{43})"
TOKEN = re.compile(TOKEN_PATTERN)


def is_token(value: str) -> bool:
    """Whether ``value`` has the form of an API key token."""
    return TOKEN.fullmatch(value) is not None
