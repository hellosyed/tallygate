"""`/users`: the people who can sign in. Organisation admins only."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

import anyio.to_thread
from fastapi import APIRouter, Response
from pydantic import Field, SecretStr

from tallygate.controlplane.context import ServicesDep
from tallygate.controlplane.errors import ApiError
from tallygate.controlplane.models import ApiModel
from tallygate.controlplane.pages import DEFAULT_LIMIT, Cursor, Limit, Page, paged
from tallygate.controlplane.resources import IfMatch, expected_version, found, tag
from tallygate.controlplane.roles import Access, allow
from tallygate.store import records

router = APIRouter(prefix="/users", tags=["users"])

Email = Annotated[str, Field(min_length=3, max_length=320, pattern=r"^[^@\s]+@[^@\s]+$")]
Password = Annotated[SecretStr, Field(min_length=12, max_length=1024)]
PersonName = Annotated[str, Field(min_length=1, max_length=200)]


class User(ApiModel):
    id: UUID
    email: str
    name: str
    org_admin: bool
    has_password: bool
    """Whether the user can sign in with a password."""
    disabled: bool
    locked: bool
    """Whether too many wrong passwords have locked the account for now."""
    version: int
    created_at: datetime
    updated_at: datetime


class UserPage(Page[User]):
    pass


class NewUser(ApiModel):
    email: Email
    name: PersonName
    password: Password | None = None
    """At least 12 characters. Without it, the user cannot sign in until one is set."""
    org_admin: bool = False


class UserChange(ApiModel):
    """Only the fields given change."""

    name: PersonName | None = None
    org_admin: bool | None = None
    disabled: bool | None = None
    """Disabling a user also ends their sessions."""
    password: Password | None = None
    """A new password. It ends the user's sessions and unlocks the account."""


def _user(row: records.User) -> User:
    now = datetime.now(UTC)
    return User.model_validate(
        {
            "id": row.id,
            "email": row.email,
            "name": row.name,
            "org_admin": row.is_org_admin,
            "has_password": row.password_hash is not None,
            "disabled": row.disabled_at is not None,
            "locked": row.locked_until is not None and row.locked_until > now,
            "version": row.version,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }
    )


async def _hash(services: ServicesDep, password: SecretStr) -> str:
    return await anyio.to_thread.run_sync(services.passwords.hash, password.get_secret_value())


@router.get("")
async def list_users(
    access: Annotated[Access, allow("read", "users")],
    cursor: Cursor = None,
    limit: Limit = DEFAULT_LIMIT,
) -> UserPage:
    rows = await access.scope.users.list(after=cursor, limit=limit)
    items, next_cursor = paged(rows, limit, _user, lambda row: row.id)
    return UserPage(items=items, next_cursor=next_cursor)


@router.post("", status_code=201)
async def create_user(
    access: Annotated[Access, allow("write", "users")],
    services: ServicesDep,
    new: NewUser,
    response: Response,
) -> User:
    password_hash = None if new.password is None else await _hash(services, new.password)
    row = await access.scope.users.add(
        records.User(
            id=services.ids.new(),
            email=new.email.lower(),
            name=new.name,
            password_hash=password_hash,
            is_org_admin=new.org_admin,
        )
    )
    user = _user(row)
    await access.record("create user", ("user", row.id), after=user.model_dump(mode="json"))
    tag(response, row.version)
    return user


@router.get("/{user_id}")
async def get_user(
    access: Annotated[Access, allow("read", "users")], user_id: UUID, response: Response
) -> User:
    row = await found(access.scope.users, user_id)
    tag(response, row.version)
    return _user(row)


@router.patch("/{user_id}")
async def update_user(
    access: Annotated[Access, allow("write", "users")],
    services: ServicesDep,
    user_id: UUID,
    change: UserChange,
    response: Response,
    if_match: IfMatch = None,
) -> User:
    old = await found(access.scope.users, user_id)
    yourself = access.caller.actor_type == "user" and access.caller.actor_id == user_id
    if yourself and (change.disabled or change.org_admin is False):
        raise ApiError(409, "conflict", "you cannot disable yourself or remove your own admin role")
    changes: dict[str, object] = {}
    if change.name is not None:
        changes["name"] = change.name
    if change.org_admin is not None:
        changes["is_org_admin"] = change.org_admin
    if change.disabled is not None and change.disabled != (old.disabled_at is not None):
        changes["disabled_at"] = datetime.now(UTC) if change.disabled else None
    if change.password is not None:
        changes |= {
            "password_hash": await _hash(services, change.password),
            "failed_logins": 0,
            "locked_until": None,
        }
    row = await access.scope.users.update(
        user_id, changes, expected_version=expected_version(if_match)
    )
    if change.password is not None or change.disabled:
        await access.scope.sessions.end_all(user_id)
    before, after = _user(old), _user(row)
    await access.record(
        "update user",
        ("user", user_id),
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json") | {"passwordChanged": change.password is not None},
    )
    tag(response, row.version)
    return after
