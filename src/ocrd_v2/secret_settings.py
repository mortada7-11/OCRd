"""Secrets from the environment, or from files that the environment names."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from .errors import ConfigurationError


def secret_from_env(environ: Mapping[str, str], name: str) -> str:
    """The value of ``name``, or the content of the file that ``<name>_FILE`` names.

    A file keeps a secret out of ``docker inspect`` and the process environment. The line break
    at its end is not part of the secret. Without either variable, the secret is empty.
    """
    value = environ.get(name, "")
    path = environ.get(f"{name}_FILE", "").strip()
    if not path:
        return value
    if value.strip():
        raise ConfigurationError(f"Set {name} or {name}_FILE, not both.")
    try:
        return Path(path).read_text(encoding="utf-8").rstrip("\r\n")
    except (OSError, UnicodeDecodeError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) else "it is not text"
        raise ConfigurationError(f"{name}_FILE names {path}, which cannot be read: {reason}.") from None
