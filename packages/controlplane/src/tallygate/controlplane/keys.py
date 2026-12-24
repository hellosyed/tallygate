"""`/keys`: the gateway keys that applications send with their requests.

A key's text is in the answer that creates it, and nowhere else: only an HMAC of its secret is
stored. Rotating a key makes a new one with the same settings, and keeps the old one working for
a while so that applications can switch.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from ipaddress import IPv4Network, IPv6Network, ip_network
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Response
from pydantic import AwareDatetime, Field, field_validator

from tallygate.config import tokens
from tallygate.config.types import Name
from tallygate.controlplane.context import ServicesDep
from tallygate.controlplane.errors import ApiError
from tallygate.controlplane.models import ApiModel
from tallygate.controlplane.pages import DEFAULT_LIMIT, Cursor, Limit, Page, paged
from tallygate.controlplane.projects import visible_project
from tallygate.controlplane.resources import IfMatch, expected_version, found, tag
from tallygate.controlplane.roles import Access, allow
from tallygate.store import records

router = APIRouter(prefix="/keys", tags=["keys"])

type KeyScope = Literal["chat", "embeddings", "models:read"]
ALL_KEY_SCOPES: tuple[KeyScope, ...] = ("chat", "embeddings", "models:read")
MAX_GRACE_HOURS = 24 * 30

Networks = Annotated[list[str], Field(max_length=100)]


def _networks(values: list[str]) -> list[str]:
    try:
        return [str(ip_network(value, strict=True)) for value in values]
    except ValueError as error:
        raise ValueError(
            "each entry must be an address or a network, such as 10.0.0.0/8"
        ) from error


class Key(ApiModel):
    id: UUID
    name: str
    prefix: str
    """The part of the key after `tg-live-` and before `_`, which identifies it in logs."""
    project_id: UUID
    scopes: list[KeyScope]
    allowed_routes: list[str]
    """The routes the key may use. Empty for every route."""
    ip_allowlist: list[str]
    """The addresses the key may be used from. Empty for anywhere."""
    expires_at: datetime | None
    revoked_at: datetime | None
    last_used_at: datetime | None
    rotated_from_id: UUID | None
    """The key that this one replaced."""
    created_by: UUID | None
    state: Literal["active", "expired", "revoked"]
    version: int
    created_at: datetime
    updated_at: datetime


class KeyPage(Page[Key]):
    pass


class IssuedKey(ApiModel):
    key: Key
    secret: str
    """The whole key, to send as `Authorization: Bearer ...`. It is not shown again."""


class KeySettings(ApiModel):
    scopes: Annotated[
        list[KeyScope], Field(min_length=1, default_factory=lambda: list(ALL_KEY_SCOPES))
    ]
    allowed_routes: Annotated[list[Name], Field(max_length=200, default_factory=list[Name])]
    """Names of routes. Empty for every route."""
    ip_allowlist: Annotated[list[str], Field(max_length=100, default_factory=list[str])]
    """Addresses or networks, such as `10.0.0.0/8`. Empty for anywhere."""
    expires_at: AwareDatetime | None = None

    @field_validator("ip_allowlist")
    @classmethod
    def _check_networks(cls, values: list[str]) -> list[str]:
        return _networks(values)


class NewKey(KeySettings):
    project_id: UUID
    name: Annotated[str, Field(min_length=1, max_length=200)]


class KeyChange(ApiModel):
    """Only the fields given change."""

    name: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    scopes: Annotated[list[KeyScope], Field(min_length=1)] | None = None
    allowed_routes: Annotated[list[Name], Field(max_length=200)] | None = None
    ip_allowlist: Networks | None = None
    expires_at: AwareDatetime | None = None

    @field_validator("ip_allowlist")
    @classmethod
    def _check_networks(cls, values: list[str] | None) -> list[str] | None:
        return None if values is None else _networks(values)


class Rotation(ApiModel):
    grace_hours: Annotated[int, Field(ge=0, le=MAX_GRACE_HOURS)] | None = None
    """How long the old key keeps working. The control plane's setting when left out."""


def key_of(row: records.ApiKey) -> Key:
    now = datetime.now(UTC)
    if row.revoked_at is not None:
        state = "revoked"
    elif row.expires_at is not None and row.expires_at <= now:
        state = "expired"
    else:
        state = "active"
    return Key.model_validate(
        {
            "id": row.id,
            "name": row.name,
            "prefix": row.prefix,
            "project_id": row.project_id,
            "scopes": row.scopes,
            "allowed_routes": row.allowed_routes,
            "ip_allowlist": [str(network) for network in row.ip_allowlist],
            "expires_at": row.expires_at,
            "revoked_at": row.revoked_at,
            "last_used_at": row.last_used_at,
            "rotated_from_id": row.rotated_from_id,
            "created_by": row.created_by,
            "state": state,
            "version": row.version,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }
    )


def _parsed(values: list[str]) -> list[IPv4Network | IPv6Network]:
    return [ip_network(value) for value in values]


async def _visible_key(access: Access, key_id: UUID) -> records.ApiKey:
    row = await found(access.scope.api_keys, key_id)
    await visible_project(access, row.project_id)
    return row


def _creator(access: Access) -> UUID | None:
    return access.caller.actor_id if access.caller.actor_type == "user" else None


async def _issue(
    access: Access, services: ServicesDep, template: records.ApiKey
) -> tuple[records.ApiKey, tokens.Issued]:
    """A new key with the settings of `template`, whose own id, prefix and secret are unused."""
    issued = tokens.issue("gateway key")
    row = await access.scope.api_keys.add(
        records.ApiKey(
            id=services.ids.new(),
            project_id=template.project_id,
            name=template.name,
            prefix=issued.prefix,
            secret_hmac=services.pepper.digest("gateway key", issued.secret),
            created_by=_creator(access),
            scopes=template.scopes,
            allowed_routes=template.allowed_routes,
            ip_allowlist=template.ip_allowlist,
            expires_at=template.expires_at,
            rotated_from_id=template.rotated_from_id,
        )
    )
    return row, issued


@router.get("")
async def list_keys(
    access: Annotated[Access, allow("read", "keys")],
    project_id: Annotated[UUID | None, Query(alias="projectId")] = None,
    cursor: Cursor = None,
    limit: Limit = DEFAULT_LIMIT,
) -> KeyPage:
    """The keys you can see, of one project or of all."""
    visible = access.visible_teams()
    if project_id is not None:
        await visible_project(access, project_id)
        rows = await access.scope.api_keys.list(
            after=cursor, limit=limit, where={"project_id": project_id}
        )
    elif visible is not None:
        rows = await access.scope.api_keys.in_teams(visible, after=cursor, limit=limit)
    else:
        rows = await access.scope.api_keys.list(after=cursor, limit=limit)
    items, next_cursor = paged(rows, limit, key_of, lambda row: row.id)
    return KeyPage(items=items, next_cursor=next_cursor)


@router.post("", status_code=201)
async def create_key(
    access: Annotated[Access, allow("write", "keys")],
    services: ServicesDep,
    new: NewKey,
    response: Response,
) -> IssuedKey:
    """The answer holds the key's text, which is not shown again."""
    await visible_project(access, new.project_id)
    template = records.ApiKey(
        id=services.ids.new(),
        project_id=new.project_id,
        name=new.name,
        prefix="",
        secret_hmac=b"",
        scopes=list(new.scopes),
        allowed_routes=list(new.allowed_routes),
        ip_allowlist=_parsed(new.ip_allowlist),
        expires_at=new.expires_at,
    )
    row, issued = await _issue(access, services, template)
    key = key_of(row)
    await access.record("create key", ("api_key", row.id), after=key.model_dump(mode="json"))
    tag(response, row.version)
    response.headers["cache-control"] = "no-store"
    return IssuedKey(key=key, secret=issued.text)


@router.get("/{key_id}")
async def get_key(
    access: Annotated[Access, allow("read", "keys")], key_id: UUID, response: Response
) -> Key:
    row = await _visible_key(access, key_id)
    tag(response, row.version)
    return key_of(row)


@router.patch("/{key_id}")
async def update_key(
    access: Annotated[Access, allow("write", "keys")],
    key_id: UUID,
    change: KeyChange,
    response: Response,
    if_match: IfMatch = None,
) -> Key:
    old = await _visible_key(access, key_id)
    changes: dict[str, object] = {}
    for field in change.model_fields_set:
        value = getattr(change, field)
        if value is None and field != "expires_at":
            continue  # Only the expiry can be taken away.
        changes[field] = _parsed(value) if field == "ip_allowlist" else value
    row = await access.scope.api_keys.update(
        key_id, changes, expected_version=expected_version(if_match)
    )
    before, after = key_of(old), key_of(row)
    await access.record(
        "update key",
        ("api_key", key_id),
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
    )
    tag(response, row.version)
    return after


@router.post("/{key_id}/revoke")
async def revoke_key(
    access: Annotated[Access, allow("write", "keys")], key_id: UUID, response: Response
) -> Key:
    """The key stops working at once. Revoking it again changes nothing more."""
    old = await _visible_key(access, key_id)
    revoked_at = old.revoked_at or datetime.now(UTC)
    row = await access.scope.api_keys.update(key_id, {"revoked_at": revoked_at})
    before, after = key_of(old), key_of(row)
    await access.record(
        "revoke key",
        ("api_key", key_id),
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
    )
    tag(response, row.version)
    return after


@router.post("/{key_id}/rotate", status_code=201)
async def rotate_key(
    access: Annotated[Access, allow("write", "keys")],
    services: ServicesDep,
    key_id: UUID,
    rotation: Rotation,
    response: Response,
) -> IssuedKey:
    """A new key with the same settings, expiry included. The old one keeps working for the
    grace period, or until it expires if that is sooner. Only an active key that has not been
    rotated yet can be rotated."""
    old = await _visible_key(access, key_id)
    if key_of(old).state != "active":
        raise ApiError(409, "conflict", f"the key is {key_of(old).state}, so it cannot be rotated")
    if await access.scope.api_keys.list(where={"rotated_from_id": key_id}, limit=1):
        raise ApiError(409, "conflict", "the key has been rotated already; rotate its successor")
    grace = (
        services.settings.key_rotation
        if rotation.grace_hours is None
        else timedelta(hours=rotation.grace_hours)
    )
    ends = datetime.now(UTC) + grace
    if old.expires_at is not None and old.expires_at < ends:
        ends = old.expires_at
    else:
        await access.scope.api_keys.update(key_id, {"expires_at": ends})
    template = replace(old, rotated_from_id=old.id)
    row, issued = await _issue(access, services, template)
    key = key_of(row)
    await access.record(
        "rotate key",
        ("api_key", key_id),
        before=key_of(old).model_dump(mode="json"),
        after=key.model_dump(mode="json") | {"oldKeyExpiresAt": ends.isoformat()},
    )
    tag(response, row.version)
    response.headers["cache-control"] = "no-store"
    return IssuedKey(key=key, secret=issued.text)
