"""Named, scoped API keys for the single-workspace service (ADR 0001).

A key is authenticated by its token, ``ocrd_<prefix>_<secret>``. The
12-hex-digit prefix is not secret: it is stored in clear to look the key up, is
safe to display and log, and stays the same for the key's whole life. Only the
SHA-256 of the whole token is stored, so a token is shown once, when it is
issued. Tokens carry 256 random bits, so a fast hash is enough; there is nothing
to brute-force.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import BigInteger, Column, Connection, Row, String, Table, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from .api_tokens import TOKEN
from .database import UtcDateTime, metadata
from .errors import ApiKeyConflictError, ApiKeyNotFoundError, InvalidApiKeyError, RevokedApiKeyError
from .key_limits import LIMIT_NAMES, KeyLimitPolicy, KeyLimits, LimitOverrides


class Scope(StrEnum):
    """What a key may do. ``admin`` implies every other scope and manages keys."""

    PARSE = "parse"
    READ = "read"
    DELETE = "delete"
    ADMIN = "admin"


BOOTSTRAP_KEY_NAME = "bootstrap-admin"

_log = logging.getLogger(__name__)

_KEY_ID = re.compile(r"key_[0-9a-f]{16}")
_ISSUE_ATTEMPTS = 5

api_keys_table = Table(
    "api_keys",
    metadata,
    Column("id", String(32), primary_key=True),
    Column("name", String(200), nullable=False),
    Column("prefix", String(12), nullable=False, unique=True),
    Column("secret_hash", String(64), nullable=False),
    Column("scopes", String(100), nullable=False),
    Column("created_at", UtcDateTime(), nullable=False),
    Column("rotated_at", UtcDateTime(), nullable=True),
    Column("revoked_at", UtcDateTime(), nullable=True),
    # The key's limit overrides; null where the default applies.
    *(Column(name, BigInteger(), nullable=True) for name in LIMIT_NAMES),
)


@dataclass(frozen=True, slots=True)
class ApiKey:
    """A stored API key, without its token."""

    id: str
    name: str
    prefix: str
    scopes: tuple[Scope, ...]
    created_at: datetime
    rotated_at: datetime | None
    revoked_at: datetime | None
    limit_overrides: LimitOverrides
    """What an admin set for this key: a value or None for every limit."""
    limits: KeyLimits
    """The limits that apply to the key."""

    @property
    def active(self) -> bool:
        return self.revoked_at is None

    def has_scope(self, scope: Scope) -> bool:
        """Whether this key may act with ``scope``; ``admin`` implies every scope."""
        return Scope.ADMIN in self.scopes or scope in self.scopes

    def can_access(self, owner_id: str) -> bool:
        """Whether this key may use what key ``owner_id`` owns: its own things, or any for ``admin``."""
        return self.id == owner_id or self.has_scope(Scope.ADMIN)


@dataclass(frozen=True, slots=True)
class IssuedKey:
    """A key together with its token, returned once when the key is created or rotated."""

    key: ApiKey
    token: str


def generate_token() -> str:
    """A fresh random API key token, ``ocrd_<prefix>_<secret>``."""
    return _token(secrets.token_hex(6))


class ApiKeyStore:
    """Issues, authenticates and manages API keys in the service database.

    ``policy`` decides the limits of each key.
    """

    def __init__(self, engine: Engine, policy: KeyLimitPolicy) -> None:
        self._engine = engine
        self._policy = policy

    @property
    def limit_policy(self) -> KeyLimitPolicy:
        """The defaults and maximums that decide the limits of every key."""
        return self._policy

    def authenticate(self, token: str) -> ApiKey:
        """The active key ``token`` belongs to.

        Raises :class:`InvalidApiKeyError`, or its subclass :class:`RevokedApiKeyError`.
        """
        match = TOKEN.fullmatch(token)
        if match is None:
            raise InvalidApiKeyError("The API key token is malformed.")
        prefix = match["prefix"]
        with self._engine.connect() as conn:
            row = _fetch_by_prefix(conn, prefix)
        if row is None or not hmac.compare_digest(row.secret_hash, _hash(token)):
            key_id = None if row is None else row.id
            raise InvalidApiKeyError(
                "The API key token is not recognised.", prefix=prefix, key_id=key_id
            )
        key = self._to_key(row)
        if not key.active:
            raise RevokedApiKeyError(
                "The API key has been revoked.", prefix=prefix, key_id=key.id
            )
        return key

    def seed_bootstrap(self, token: str) -> ApiKey | None:
        """Store ``token`` as an admin key named ``bootstrap-admin`` unless its prefix is stored.

        Seeding is idempotent and never brings a token back: a stored key with
        the same token is returned as it is, even if revoked. If the prefix is
        stored with a different secret (the bootstrap key was rotated), nothing
        is seeded, a warning is logged and None is returned. Raises ``ValueError``
        if ``token`` is not a token.
        """
        match = TOKEN.fullmatch(token)
        if match is None:
            raise ValueError("not an API key token")
        for attempt in range(2):
            try:
                with self._engine.begin() as conn:
                    return self._seed(conn, match["prefix"], token)
            except IntegrityError:  # another API replica seeded it first
                if attempt:
                    raise
        raise AssertionError("unreachable")

    def _seed(self, conn: Connection, prefix: str, token: str) -> ApiKey | None:
        row = _fetch_by_prefix(conn, prefix)
        if row is None:
            key = self._insert(conn, BOOTSTRAP_KEY_NAME, [Scope.ADMIN], token, {})
            target = {"target_key_id": key.id, "target_key_prefix": prefix}
            _log.info("Bootstrap admin key created", extra=target)
            return key
        if not hmac.compare_digest(row.secret_hash, _hash(token)):
            _log.warning(
                "Bootstrap admin key was not seeded: key %s (prefix %s) has been rotated since."
                " Unset OCRD_BOOTSTRAP_ADMIN_KEY, or set it to the key's current token.",
                row.id,
                prefix,
            )
            return None
        return self._to_key(row)

    def create(
        self, name: str, scopes: Iterable[Scope], limit_overrides: LimitOverrides | None = None
    ) -> IssuedKey:
        """Issue a new key. The returned token is not stored and cannot be shown again.

        Raises :class:`LimitAboveMaximumError`.
        """
        normalized = _normalized_scopes(scopes)
        overrides = limit_overrides or {}
        self._policy.check(overrides)
        for _ in range(_ISSUE_ATTEMPTS):
            token = generate_token()
            try:
                with self._engine.begin() as conn:
                    key = self._insert(conn, name, normalized, token, overrides)
                    return IssuedKey(key, token)
            except IntegrityError:  # prefix collision; vanishingly rare
                continue
        raise RuntimeError("could not allocate a unique API key prefix")

    def get(self, key_id: str) -> ApiKey:
        """The key with ``key_id``; raises :class:`ApiKeyNotFoundError` if there is none."""
        with self._engine.connect() as conn:
            return self._to_key(_fetch(conn, key_id))

    def list(self) -> list[ApiKey]:
        """Every key, including revoked ones, oldest first."""
        with self._engine.connect() as conn:
            rows = conn.execute(
                select(api_keys_table).order_by(api_keys_table.c.created_at, api_keys_table.c.id)
            ).all()
        return [self._to_key(row) for row in rows]

    def rotate(self, key_id: str) -> IssuedKey:
        """Replace a key's secret; its old token stops working at once.

        The key keeps its ID, prefix, name, scopes and jobs, so logs keyed by the
        prefix stay continuous. Revoked keys cannot be rotated.
        """
        with self._engine.begin() as conn:
            key = self._to_key(_fetch(conn, key_id, for_update=True))
            if not key.active:
                raise ApiKeyConflictError(
                    "cannot_rotate_revoked_key", f"API key {key_id!r} is revoked and cannot be rotated."
                )
            token = _token(key.prefix)
            now = _now()
            _update(conn, key_id, secret_hash=_hash(token), rotated_at=now)
        return IssuedKey(replace(key, rotated_at=now), token)

    def revoke(self, key_id: str) -> ApiKey:
        """Revoke a key: it stops authenticating at once. The key and its jobs are kept.

        Revoking a revoked key returns it unchanged. The last active admin key
        cannot be revoked, so the workspace always has a way to manage keys.
        """
        with self._engine.begin() as conn:
            active = self._lock_active_keys(conn)
            key = self._to_key(_fetch(conn, key_id, for_update=True))
            if not key.active:
                return key
            if Scope.ADMIN in key.scopes:
                _check_other_admin(active, key_id)
            now = _now()
            _update(conn, key_id, revoked_at=now)
        return replace(key, revoked_at=now)

    def update(
        self,
        key_id: str,
        *,
        name: str | None = None,
        scopes: Iterable[Scope] | None = None,
        limit_overrides: LimitOverrides | None = None,
    ) -> ApiKey:
        """Change a key's name, scopes or limits; the key's next request sees the change.

        ``limit_overrides`` changes only the limits it names. The last active admin key
        cannot lose the ``admin`` scope. Raises :class:`LimitAboveMaximumError`.
        """
        new_scopes = None if scopes is None else _normalized_scopes(scopes)
        new_overrides = limit_overrides or {}
        self._policy.check(new_overrides)
        # Only what changes: SQLite does not stop simultaneous updates from overlapping.
        changes: dict[str, object] = dict(new_overrides)
        if name is not None:
            changes["name"] = name
        if new_scopes is not None:
            changes["scopes"] = _encode_scopes(new_scopes)
        with self._engine.begin() as conn:
            active = self._lock_active_keys(conn)
            key = self._to_key(_fetch(conn, key_id, for_update=True))
            demoted = new_scopes is not None and Scope.ADMIN not in new_scopes
            if key.active and Scope.ADMIN in key.scopes and demoted:
                _check_other_admin(active, key_id)
            if changes:
                _update(conn, key_id, **changes)
            return self._to_key(_fetch(conn, key_id))

    def _insert(
        self,
        conn: Connection,
        name: str,
        scopes: Iterable[Scope],
        token: str,
        limit_overrides: LimitOverrides,
    ) -> ApiKey:
        match = TOKEN.fullmatch(token)
        assert match is not None, "tokens are generated or validated before insertion"
        overrides = {limit: limit_overrides.get(limit) for limit in LIMIT_NAMES}
        key = ApiKey(
            id=f"key_{secrets.token_hex(8)}",
            name=name,
            prefix=match["prefix"],
            scopes=_normalized_scopes(scopes),
            created_at=_now(),
            rotated_at=None,
            revoked_at=None,
            limit_overrides=overrides,
            limits=self._policy.limits_for(overrides),
        )
        conn.execute(
            api_keys_table.insert().values(
                id=key.id,
                name=key.name,
                prefix=key.prefix,
                secret_hash=_hash(token),
                scopes=_encode_scopes(key.scopes),
                created_at=key.created_at,
                **overrides,
            )
        )
        return key

    def _to_key(self, row: Row[tuple[object, ...]]) -> ApiKey:
        overrides: Mapping[str, int | None] = {name: getattr(row, name) for name in LIMIT_NAMES}
        return ApiKey(
            id=row.id,
            name=row.name,
            prefix=row.prefix,
            scopes=_decode_scopes(row.scopes),
            created_at=row.created_at,
            rotated_at=row.rotated_at,
            revoked_at=row.revoked_at,
            limit_overrides=overrides,
            limits=self._policy.limits_for(overrides),
        )

    def _lock_active_keys(self, conn: Connection) -> Sequence[ApiKey]:
        """Every active key, locked in ID order until the transaction ends.

        Revocations and scope changes take these locks first, in the same order, so
        on PostgreSQL concurrent ones neither deadlock nor both remove the last admin
        key. SQLite ignores the locks.
        """
        rows = conn.execute(
            select(api_keys_table)
            .where(api_keys_table.c.revoked_at.is_(None))
            .order_by(api_keys_table.c.id)
            .with_for_update()
        ).all()
        return [self._to_key(row) for row in rows]


def _token(prefix: str) -> str:
    return f"ocrd_{prefix}_{secrets.token_urlsafe(32)}"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


def _normalized_scopes(scopes: Iterable[Scope]) -> tuple[Scope, ...]:
    """``scopes`` deduplicated and sorted by name; at least one is required."""
    normalized = tuple(sorted({Scope(scope) for scope in scopes}, key=lambda scope: scope.value))
    if not normalized:
        raise ValueError("an API key needs at least one scope")
    return normalized


def _encode_scopes(scopes: Iterable[Scope]) -> str:
    return ",".join(scope.value for scope in _normalized_scopes(scopes))


def _decode_scopes(raw: str) -> tuple[Scope, ...]:
    return tuple(Scope(part) for part in raw.split(",") if part)


def _fetch_by_prefix(conn: Connection, prefix: str) -> Row[tuple[object, ...]] | None:
    return conn.execute(select(api_keys_table).where(api_keys_table.c.prefix == prefix)).first()


def _fetch(conn: Connection, key_id: str, *, for_update: bool = False) -> Row[tuple[object, ...]]:
    if _KEY_ID.fullmatch(key_id) is None:  # PostgreSQL refuses NUL in a query
        raise _key_not_found(key_id)
    query = select(api_keys_table).where(api_keys_table.c.id == key_id)
    row = conn.execute(query.with_for_update() if for_update else query).first()
    if row is None:
        raise _key_not_found(key_id)
    return row


def _key_not_found(key_id: str) -> ApiKeyNotFoundError:
    return ApiKeyNotFoundError(f"No API key has ID {key_id!r}.")


def lock_key(conn: Connection, key_id: str) -> None:
    """Make other transactions that lock this key wait until this one ends.

    This is an update that changes nothing, because SQLite ignores ``SELECT ... FOR UPDATE``.
    """
    _update(conn, key_id, id=key_id)


def _update(conn: Connection, key_id: str, **values: object) -> None:
    conn.execute(api_keys_table.update().where(api_keys_table.c.id == key_id).values(**values))


def _check_other_admin(active: Iterable[ApiKey], key_id: str) -> None:
    """Raise ``last_admin_key`` unless an active admin key other than ``key_id`` exists."""
    if not any(key.id != key_id and Scope.ADMIN in key.scopes for key in active):
        raise ApiKeyConflictError(
            "last_admin_key",
            "This is the last active admin key; create another admin key first.",
        )
