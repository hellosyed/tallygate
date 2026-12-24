"""`/admin-tokens`: tokens for scripts and CI to call the admin API. Organisation admins only.

A token's text is in the answer that creates it, and nowhere else: only an HMAC of its secret is
stored.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from fastapi import APIRouter, Response
from pydantic import AwareDatetime, Field, model_validator

from tallygate.config import tokens
from tallygate.config.types import Name
from tallygate.controlplane.context import ServicesDep
from tallygate.controlplane.models import ApiModel
from tallygate.controlplane.pages import DEFAULT_LIMIT, Cursor, Limit, Page, paged
from tallygate.controlplane.resources import found, named, tag
from tallygate.controlplane.roles import Access, allow
from tallygate.store import records

router = APIRouter(prefix="/admin-tokens", tags=["admin tokens"])

type TokenRole = Literal["org_admin", "admin", "member", "viewer", "billing"]


class AdminToken(ApiModel):
    id: UUID
    name: str
    prefix: str
    role: TokenRole
    team_id: UUID | None
    expires_at: datetime | None
    revoked_at: datetime | None
    created_by: UUID | None
    state: Literal["active", "expired", "revoked"]
    version: int
    created_at: datetime
    updated_at: datetime


class AdminTokenPage(Page[AdminToken]):
    pass


class IssuedAdminToken(ApiModel):
    token: AdminToken
    secret: str
    """The whole token, to send as `Authorization: Bearer ...`. It is not shown again."""


class NewAdminToken(ApiModel):
    name: Annotated[str, Field(min_length=1, max_length=200)]
    role: TokenRole
    team: Name | None = None
    """The team the role is in. Needed for every role but `org_admin`, which has none."""
    expires_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def _team_matches_role(self) -> Self:
        if (self.role == "org_admin") != (self.team is None):
            raise ValueError("org_admin has no team, and every other role needs one")
        return self


def token_of(row: records.AdminToken) -> AdminToken:
    if row.revoked_at is not None:
        state = "revoked"
    elif row.expires_at is not None and row.expires_at <= datetime.now(UTC):
        state = "expired"
    else:
        state = "active"
    return AdminToken.model_validate(
        {
            "id": row.id,
            "name": row.name,
            "prefix": row.prefix,
            "role": row.role,
            "team_id": row.team_id,
            "expires_at": row.expires_at,
            "revoked_at": row.revoked_at,
            "created_by": row.created_by,
            "state": state,
            "version": row.version,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }
    )


@router.get("")
async def list_admin_tokens(
    access: Annotated[Access, allow("read", "admin_tokens")],
    cursor: Cursor = None,
    limit: Limit = DEFAULT_LIMIT,
) -> AdminTokenPage:
    rows = await access.scope.admin_tokens.list(after=cursor, limit=limit)
    items, next_cursor = paged(rows, limit, token_of, lambda row: row.id)
    return AdminTokenPage(items=items, next_cursor=next_cursor)


@router.post("", status_code=201)
async def create_admin_token(
    access: Annotated[Access, allow("write", "admin_tokens")],
    services: ServicesDep,
    new: NewAdminToken,
    response: Response,
) -> IssuedAdminToken:
    """The answer holds the token's text, which is not shown again."""
    team = None if new.team is None else await named(access.scope.teams, new.team, kind="team")
    issued = tokens.issue("admin token")
    row = await access.scope.admin_tokens.add(
        records.AdminToken(
            id=services.ids.new(),
            name=new.name,
            prefix=issued.prefix,
            secret_hmac=services.pepper.digest("admin token", issued.secret),
            role=new.role,
            team_id=None if team is None else team.id,
            created_by=access.caller.actor_id if access.caller.actor_type == "user" else None,
            expires_at=new.expires_at,
        )
    )
    token = token_of(row)
    await access.record(
        "create admin token", ("admin_token", row.id), after=token.model_dump(mode="json")
    )
    tag(response, row.version)
    response.headers["cache-control"] = "no-store"
    return IssuedAdminToken(token=token, secret=issued.text)


@router.get("/{token_id}")
async def get_admin_token(
    access: Annotated[Access, allow("read", "admin_tokens")], token_id: UUID, response: Response
) -> AdminToken:
    row = await found(access.scope.admin_tokens, token_id)
    tag(response, row.version)
    return token_of(row)


@router.post("/{token_id}/revoke")
async def revoke_admin_token(
    access: Annotated[Access, allow("write", "admin_tokens")], token_id: UUID, response: Response
) -> AdminToken:
    """The token stops working at once."""
    old = await found(access.scope.admin_tokens, token_id)
    revoked_at = old.revoked_at or datetime.now(UTC)
    row = await access.scope.admin_tokens.update(token_id, {"revoked_at": revoked_at})
    before, after = token_of(old), token_of(row)
    await access.record(
        "revoke admin token",
        ("admin_token", token_id),
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
    )
    tag(response, row.version)
    return after
