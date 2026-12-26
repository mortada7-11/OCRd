"""FastAPI application factory and settings."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta

from fastapi import FastAPI

from .. import __version__
from ..api_keys import ApiKeyStore
from ..api_tokens import is_token
from ..database import Clock, database_url_from_env, open_database, utc_now
from ..errors import ConfigurationError
from ..job_queue import JobQueue, RedisJobQueue, redis_url_from_env
from ..jobs import JobService, check_storage_quota
from ..key_limits import AnonymousLimits, KeyLimitSettings
from ..limits import IngestLimits
from ..rate_limiter import RateLimiter
from ..retention import Retention
from ..secret_settings import secret_from_env
from ..storage import (
    MAX_RETENTION_DAYS,
    StorageBackend,
    StorageSettings,
    open_storage,
    storage_settings_from_env,
)
from ..telemetry.health import Readiness
from ..telemetry.instrumented import InstrumentedStorage
from ..telemetry.request_telemetry import RequestTelemetry
from ..telemetry.service_checks import service_checks
from ..uploads import UploadService
from ..webhooks import WebhookLog
from . import admin_keys, health, jobs, sources, uploads, webhooks
from .auth import IdentifyCaller
from .docs import install_docs
from .errors import install_error_handlers, unexpected_error_response


@dataclass(frozen=True, slots=True)
class ApiSettings:
    """API service configuration; :meth:`from_env` reads it from ``OCRD_*`` variables.

    The URLs and the bootstrap key can hold secrets, so the ``repr`` omits them.
    """

    database_url: str = field(repr=False)
    """SQLAlchemy URL of the metadata database (``OCRD_DATABASE_URL``)."""
    redis_url: str = field(repr=False)
    """URL of the Redis or Valkey server for the job queue and request rates (``OCRD_REDIS_URL``)."""
    storage: StorageSettings
    """Where documents and artifacts are kept: the local driver's directory, created if missing,
    or an :class:`~ocrd_v2.s3_storage.S3Settings` (``OCRD_STORAGE_BACKEND``)."""
    bootstrap_admin_key: str | None = field(default=None, repr=False)
    """Admin API key token seeded at startup (``OCRD_BOOTSTRAP_ADMIN_KEY`` or
    ``OCRD_BOOTSTRAP_ADMIN_KEY_FILE``); see ``ocrd-v2 keys token``."""
    limits: IngestLimits = field(default_factory=IngestLimits)
    """Limits on uploaded files (the ``OCRD_MAX_*`` variables)."""
    key_limits: KeyLimitSettings = field(default_factory=KeyLimitSettings)
    """Default and maximum limits of an API key (the ``OCRD_KEY_*`` variables)."""
    anonymous_limits: AnonymousLimits = field(default_factory=AnonymousLimits)
    """Limits of clients without a valid API key (the ``OCRD_ANONYMOUS_*`` variables)."""
    cache_ttl_days: int = MAX_RETENTION_DAYS
    """How long documents, jobs and artifacts are kept (``CACHE_TTL_DAYS``)."""

    def __post_init__(self) -> None:
        if self.bootstrap_admin_key is not None and not is_token(self.bootstrap_admin_key):
            raise ConfigurationError(
                "OCRD_BOOTSTRAP_ADMIN_KEY is not an API key token; generate one with"
                " `ocrd-v2 keys token`."
            )
        if self.cache_ttl_days not in range(1, MAX_RETENTION_DAYS + 1):
            raise _invalid_cache_ttl(self.cache_ttl_days)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> ApiSettings:
        env = os.environ if environ is None else environ
        return cls(
            database_url=database_url_from_env(env),
            redis_url=redis_url_from_env(env),
            storage=storage_settings_from_env(env),
            bootstrap_admin_key=secret_from_env(env, "OCRD_BOOTSTRAP_ADMIN_KEY").strip() or None,
            limits=IngestLimits.from_env(env),
            key_limits=KeyLimitSettings.from_env(env),
            anonymous_limits=AnonymousLimits.from_env(env),
            cache_ttl_days=_cache_ttl_days_from_env(env),
        )


def _cache_ttl_days_from_env(env: Mapping[str, str]) -> int:
    value = env.get("CACHE_TTL_DAYS", "").strip()
    try:
        return int(value) if value else MAX_RETENTION_DAYS
    except ValueError:
        raise _invalid_cache_ttl(value) from None


def _invalid_cache_ttl(value: object) -> ConfigurationError:
    return ConfigurationError(
        f"CACHE_TTL_DAYS must be a whole number of days from 1 to {MAX_RETENTION_DAYS},"
        f" got {value!r}"
    )


def create_app(
    settings: ApiSettings,
    *,
    storage: StorageBackend | None = None,
    queue: JobQueue | None = None,
    rate_limiter: RateLimiter | None = None,
    clock: Clock = utc_now,
) -> FastAPI:
    """The API application: opens the database and storage, and seeds the bootstrap admin key.

    ``storage`` replaces the driver that ``settings.storage`` describes;
    ``queue`` and ``rate_limiter`` replace the default ones at ``settings.redis_url``.
    ``clock`` decides what has expired.
    """
    policy = settings.key_limits.policy(settings.limits)
    engine = open_database(settings.database_url)
    store = ApiKeyStore(engine, policy)
    try:
        if storage is None:
            storage = open_storage(settings.storage)
        storage = InstrumentedStorage(storage)
        if queue is None:
            queue = RedisJobQueue.from_url(settings.redis_url)
        if rate_limiter is None:
            rate_limiter = RateLimiter.from_url(settings.redis_url)
        if settings.bootstrap_admin_key:
            store.seed_bootstrap(settings.bootstrap_admin_key)
    except BaseException:
        engine.dispose()
        raise

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        yield
        engine.dispose()

    app = FastAPI(
        title="OCRd",
        version=__version__,
        description=(
            "Self-hosted document parsing service. Authenticate with an API key token as"
            " `Authorization: Bearer <token>`."
        ),
        lifespan=lifespan,
        docs_url=None,  # install_docs takes its place
        redoc_url=None,
        # FastAPI's own telemetry records paths, addresses and exception messages, which can
        # quote a document. RequestTelemetry takes its place.
        telemetry={"tracing": False, "metrics": False, "logs": False, "auto_configure": False},
    )
    app.state.key_store = store
    app.state.rate_limiter = rate_limiter
    ttl = timedelta(days=settings.cache_ttl_days)
    app.state.jobs = JobService(engine, storage, queue, ttl=ttl, clock=clock)
    app.state.uploads = UploadService(
        engine, storage, settings.limits, check_storage_quota, ttl=ttl, clock=clock
    )
    app.state.retention = Retention(engine, storage, clock=clock)
    app.add_middleware(IdentifyCaller, anonymous_limits=settings.anonymous_limits)
    # The last one added runs first.
    app.add_middleware(RequestTelemetry, unexpected_error=unexpected_error_response)
    app.state.webhook_log = WebhookLog(engine, clock=clock)
    app.state.readiness = Readiness(service_checks(engine, queue, storage))
    app.state.metrics = health.api_metrics(queue)
    install_error_handlers(app)
    install_docs(app)
    app.include_router(health.router)
    app.include_router(admin_keys.router)
    app.include_router(admin_keys.limits_router)
    app.include_router(uploads.router)
    app.include_router(sources.router)
    app.include_router(jobs.router)
    app.include_router(webhooks.router)
    return app
