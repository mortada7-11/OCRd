"""Admin API for managing API keys and reading what their limits can be.

Every route requires the ``admin`` scope.
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from ..api_keys import ApiKey, ApiKeyStore, IssuedKey, Scope
from .auth import key_store, require_scope
from .errors import AUTH_RESPONSES, KEY_CONFLICT, KEY_NOT_FOUND, LIMIT_ABOVE_MAXIMUM

_log = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/admin/keys", tags=["admin: API keys"], responses=AUTH_RESPONSES)
limits_router = APIRouter(
    prefix="/v1/admin/key-limits", tags=["admin: API keys"], responses=AUTH_RESPONSES
)

Store = Annotated[ApiKeyStore, Depends(key_store)]


class KeyLimitsOut(BaseModel):
    """One value for each per-key limit."""

    requests_per_minute: int = Field(
        description="Requests a key may send at once; they become available again over a minute."
    )
    upload_bytes: int = Field(description="Size of one uploaded file.")
    pages_per_document: int
    concurrent_jobs: int = Field(description="Unfinished jobs, whether queued or running.")
    storage_bytes: int = Field(
        description="Total size of a key's files on the server: uploads, sources and artifacts."
    )


class KeyLimitBounds(BaseModel):
    """What the operator set for the limits of every key."""

    defaults: KeyLimitsOut = Field(description="What applies to a key without an override.")
    maximums: KeyLimitsOut = Field(description="The highest override that a key can have.")


Override = Annotated[int | None, Field(ge=1)]


class LimitOverridesBody(BaseModel):
    """Limits set for one key. Null means the service's default applies."""

    model_config = ConfigDict(extra="forbid")

    requests_per_minute: Override = None
    upload_bytes: Override = None
    pages_per_document: Override = None
    concurrent_jobs: Override = None
    storage_bytes: Override = None


class ApiKeyOut(BaseModel):
    """An API key's metadata. Its token is never returned after it is issued."""

    id: str = Field(description="Stable key ID.")
    name: str
    prefix: str = Field(
        description="Non-secret token prefix, safe to display and log; unchanged by rotation."
    )
    scopes: list[Scope]
    created_at: datetime
    rotated_at: datetime | None
    revoked_at: datetime | None = Field(
        description="When the key was revoked; revoked keys cannot authenticate."
    )
    limits: KeyLimitsOut = Field(description="The limits that apply to the key.")
    limit_overrides: LimitOverridesBody

    @classmethod
    def of(cls, key: ApiKey) -> ApiKeyOut:
        return cls(
            id=key.id,
            name=key.name,
            prefix=key.prefix,
            scopes=list(key.scopes),
            created_at=key.created_at,
            rotated_at=key.rotated_at,
            revoked_at=key.revoked_at,
            limits=KeyLimitsOut(**asdict(key.limits)),
            limit_overrides=LimitOverridesBody(**key.limit_overrides),
        )


class ApiKeyList(BaseModel):
    keys: list[ApiKeyOut]


class IssuedKeyOut(BaseModel):
    """A key and its token. The token is shown only in this response; store it now."""

    key: ApiKeyOut
    token: str = Field(
        description="`ocrd_<prefix>_<secret>`, sent as `Authorization: Bearer <token>`."
    )

    @classmethod
    def of(cls, issued: IssuedKey) -> IssuedKeyOut:
        return cls(key=ApiKeyOut.of(issued.key), token=issued.token)


Name = Annotated[str, Field(min_length=1, max_length=200, pattern=r"\S")]
Scopes = Annotated[list[Scope], Field(min_length=1)]


class CreateKey(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name = Field(description="A label for the application or agent using the key.")
    scopes: Scopes = Field(description="`parse`, `read`, `delete` and/or `admin`.")
    limit_overrides: LimitOverridesBody = Field(
        default=LimitOverridesBody(), description="Limits that differ from the service's defaults."
    )


class UpdateKey(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name | None = Field(default=None, description="A new label for the key.")
    scopes: Scopes | None = Field(default=None, description="Replaces the key's scopes.")
    limit_overrides: LimitOverridesBody = Field(
        default=LimitOverridesBody(),
        description="Changes only the limits it names; null brings back the default.",
    )


AdminKey = Annotated[ApiKey, require_scope(Scope.ADMIN)]


def _log_change(message: str, key: ApiKey, **fields: object) -> None:
    """Log what the calling admin did to ``key``. Not its name, which can be a person's."""
    target = {"target_key_id": key.id, "target_key_prefix": key.prefix}
    _log.info(message, extra={**target, **fields})


@router.get(
    "",
    summary="List API keys",
    description="Every key, including revoked ones, oldest first. Requires `admin`.",
)
def list_keys(store: Store, _: AdminKey) -> ApiKeyList:
    return ApiKeyList(keys=[ApiKeyOut.of(key) for key in store.list()])


@router.post(
    "",
    status_code=201,
    responses=LIMIT_ABOVE_MAXIMUM,
    summary="Create an API key",
    description=(
        "Issues a new key. Its token is returned only in this response. A limit can be at most"
        " the service's maximum (422). Requires `admin`."
    ),
)
def create_key(body: CreateKey, store: Store, _: AdminKey) -> IssuedKeyOut:
    overrides = body.limit_overrides.model_dump(exclude_unset=True)
    issued = store.create(body.name, body.scopes, overrides)
    _log_change("API key created", issued.key, scopes=issued.key.scopes)
    return IssuedKeyOut.of(issued)


@router.get(
    "/{key_id}",
    responses=KEY_NOT_FOUND,
    summary="Inspect an API key",
    description="A key's metadata, without its token. Requires `admin`.",
)
def get_key(key_id: str, store: Store, _: AdminKey) -> ApiKeyOut:
    return ApiKeyOut.of(store.get(key_id))


@router.patch(
    "/{key_id}",
    responses=KEY_NOT_FOUND | KEY_CONFLICT | LIMIT_ABOVE_MAXIMUM,
    summary="Rename an API key or change its scopes or limits",
    description=(
        "Changes apply to the key's next request. The last active admin key cannot lose"
        " the `admin` scope (409). A limit can be at most the service's maximum (422)."
        " Requires `admin`."
    ),
)
def update_key(key_id: str, body: UpdateKey, store: Store, _: AdminKey) -> ApiKeyOut:
    overrides = body.limit_overrides.model_dump(exclude_unset=True)
    key = store.update(key_id, name=body.name, scopes=body.scopes, limit_overrides=overrides)
    _log_change("API key updated", key, scopes=key.scopes, changed=sorted(body.model_fields_set))
    return ApiKeyOut.of(key)


@router.post(
    "/{key_id}/rotate",
    responses=KEY_NOT_FOUND | KEY_CONFLICT,
    summary="Rotate an API key",
    description=(
        "Issues a new token with a new secret; the old token stops working immediately."
        " The key keeps its ID, prefix, name, scopes and jobs. The new token is returned"
        " only in this response. Revoked keys cannot be rotated (409). Requires `admin`."
    ),
)
def rotate_key(key_id: str, store: Store, _: AdminKey) -> IssuedKeyOut:
    issued = store.rotate(key_id)
    _log_change("API key rotated", issued.key)
    return IssuedKeyOut.of(issued)


@router.post(
    "/{key_id}/revoke",
    responses=KEY_NOT_FOUND | KEY_CONFLICT,
    summary="Revoke an API key",
    description=(
        "The key stops authenticating immediately. Keys are never deleted: the key record"
        " and the jobs it owns are kept until they expire normally. Revoking a revoked key"
        " returns it unchanged. The last active admin key cannot be revoked (409)."
        " Requires `admin`."
    ),
)
def revoke_key(key_id: str, store: Store, _: AdminKey) -> ApiKeyOut:
    key = store.revoke(key_id)
    _log_change("API key revoked", key)
    return ApiKeyOut.of(key)


@limits_router.get(
    "",
    summary="Show the default and maximum of each key limit",
    description=(
        "The service-wide values that the operator configured. A key's own `limits` show what"
        " applies to it. Requires `admin`."
    ),
)
def get_key_limits(store: Store, _: AdminKey) -> KeyLimitBounds:
    policy = store.limit_policy
    return KeyLimitBounds(
        defaults=KeyLimitsOut(**asdict(policy.defaults)),
        maximums=KeyLimitsOut(**asdict(policy.maximums)),
    )
