"""Per-key limits: what each API key may use, from environment settings and its overrides.
Also the limits of clients without one.

A key gets the default of each limit unless an admin overrides it, and never more than
the maximum. The maximums of upload size and pages per document are the service-wide
:class:`IngestLimits`, so a key's limit is never above what the service accepts.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, fields

from .errors import ConfigurationError, LimitAboveMaximumError
from .limits import GIB, IngestLimits, check_numbers, numbers_from_env
from .limits import env_name as ingest_env_name

ENV_PREFIX = "OCRD_KEY_"
ANONYMOUS_ENV_PREFIX = "OCRD_ANONYMOUS_"

LimitOverrides = Mapping[str, int | None]
"""Overrides by the name of a :class:`KeyLimits` field; None means the default applies."""


@dataclass(frozen=True, slots=True)
class KeyLimits:
    """One value for each per-key limit."""

    requests_per_minute: int
    """Requests a key may send at once; they become available again over a minute."""
    upload_bytes: int
    """Size of one uploaded file."""
    pages_per_document: int
    concurrent_jobs: int
    """Unfinished jobs, whether queued or running."""
    storage_bytes: int
    """Total size of the key's files on the server: uploads, sources and artifacts."""


LIMIT_NAMES = tuple(item.name for item in fields(KeyLimits))


@dataclass(frozen=True, slots=True)
class KeyLimitPolicy:
    """Decides which limits apply to a key."""

    defaults: KeyLimits
    maximums: KeyLimits

    def __post_init__(self) -> None:
        for name in LIMIT_NAMES:
            default, maximum = getattr(self.defaults, name), getattr(self.maximums, name)
            if default > maximum:
                raise ConfigurationError(
                    f"{_env_name(f'default_{name}')} is {default}, more than the maximum of"
                    f" {maximum} that {_maximum_setting(name)} allows."
                )

    def limits_for(self, overrides: LimitOverrides) -> KeyLimits:
        """The limits of a key with these overrides.

        An override above a maximum that was lowered since counts as the maximum.
        """
        values = {}
        for name in LIMIT_NAMES:
            override = overrides.get(name)
            values[name] = (
                getattr(self.defaults, name)
                if override is None
                else min(override, getattr(self.maximums, name))
            )
        return KeyLimits(**values)

    def check(self, overrides: LimitOverrides) -> None:
        """Raise :class:`LimitAboveMaximumError` if an override is above its maximum."""
        for name, override in overrides.items():
            maximum = getattr(self.maximums, name)
            if override is not None and override > maximum:
                raise LimitAboveMaximumError(
                    f"{name} can be at most {maximum}, the maximum set by"
                    f" {_maximum_setting(name)}; got {override}."
                )


@dataclass(frozen=True, slots=True)
class KeyLimitSettings:
    """The operator's defaults and maximums for every API key.

    Each field can be set from the environment variable ``OCRD_KEY_`` plus the field name
    in upper case, for example ``OCRD_KEY_MAX_CONCURRENT_JOBS``.
    """

    default_requests_per_minute: int = 600
    max_requests_per_minute: int = 6_000
    default_upload_bytes: int | None = None
    """None means the maximum, :attr:`IngestLimits.max_file_bytes`."""
    default_pages_per_document: int | None = None
    """None means the maximum, :attr:`IngestLimits.max_pages`."""
    default_concurrent_jobs: int = 20
    max_concurrent_jobs: int = 1_000
    default_storage_bytes: int = 10 * GIB
    max_storage_bytes: int = 1024 * GIB

    def __post_init__(self) -> None:
        check_numbers(self, _env_name)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> KeyLimitSettings:
        """Defaults overridden by the ``OCRD_KEY_*`` variables."""
        return cls(**numbers_from_env(cls, _env_name, os.environ if environ is None else environ))

    def policy(self, ingest: IngestLimits) -> KeyLimitPolicy:
        """The policy for a service with these ingestion limits.

        Raises :class:`ConfigurationError` if a default is above its maximum.
        """
        maximums = KeyLimits(
            requests_per_minute=self.max_requests_per_minute,
            upload_bytes=ingest.max_file_bytes,
            pages_per_document=ingest.max_pages,
            concurrent_jobs=self.max_concurrent_jobs,
            storage_bytes=self.max_storage_bytes,
        )
        defaults = KeyLimits(
            requests_per_minute=self.default_requests_per_minute,
            upload_bytes=self.default_upload_bytes or maximums.upload_bytes,
            pages_per_document=self.default_pages_per_document or maximums.pages_per_document,
            concurrent_jobs=self.default_concurrent_jobs,
            storage_bytes=self.default_storage_bytes,
        )
        return KeyLimitPolicy(defaults, maximums)


@dataclass(frozen=True, slots=True)
class AnonymousLimits:
    """The operator's limits for clients without a valid API key.

    Each field can be set from the environment variable ``OCRD_ANONYMOUS_`` plus the field
    name in upper case.
    """

    requests_per_minute: int = 60
    """Requests from one client address."""

    def __post_init__(self) -> None:
        check_numbers(self, _anonymous_env_name)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> AnonymousLimits:
        """Defaults overridden by the ``OCRD_ANONYMOUS_*`` variables."""
        env = os.environ if environ is None else environ
        return cls(**numbers_from_env(cls, _anonymous_env_name, env))


def _env_name(field_name: str) -> str:
    return ENV_PREFIX + field_name.upper()


def _anonymous_env_name(field_name: str) -> str:
    return ANONYMOUS_ENV_PREFIX + field_name.upper()


def _maximum_setting(name: str) -> str:
    """The environment variable that sets the maximum of the limit ``name``."""
    ingest = {"upload_bytes": "max_file_bytes", "pages_per_document": "max_pages"}
    return ingest_env_name(ingest[name]) if name in ingest else _env_name(f"max_{name}")
