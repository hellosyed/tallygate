"""`/teams` and their members.

Only organisation admins create and delete teams. A team's own admins may change it and its
members.
"""

from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Response

from tallygate.config.documents import TeamSpec
from tallygate.controlplane.context import ServicesDep
from tallygate.controlplane.errors import not_found
from tallygate.controlplane.models import ApiModel
from tallygate.controlplane.pages import DEFAULT_LIMIT, Cursor, Limit, Page, paged
from tallygate.controlplane.resources import (
    IfMatch,
    NewResource,
    Resource,
    ResourceChange,
    expected_version,
    found,
    stored,
    tag,
)
from tallygate.controlplane.roles import Access, allow
from tallygate.controlplane.scopes import refuse_if_in_use
from tallygate.store import records

router = APIRouter(prefix="/teams", tags=["teams"])


class Team(Resource[TeamSpec]):
    """A group of people who share projects, budgets and limits."""


class TeamPage(Page[Team]):
    pass


class NewTeam(NewResource[TeamSpec]):
    pass


class TeamChange(ResourceChange[TeamSpec]):
    pass


class Member(ApiModel):
    user_id: UUID
    name: str
    email: str
    role: Literal["admin", "member", "viewer", "billing"]
    version: int


class MemberList(ApiModel):
    items: list[Member]


class MemberRole(ApiModel):
    role: Literal["admin", "member", "viewer", "billing"]


def team_of(row: records.Team) -> Team:
    spec = TeamSpec.model_validate({"displayName": row.display_name, "labels": row.labels})
    return Team.model_validate({**stored(row), "name": row.name, "spec": spec})


def team_columns(spec: TeamSpec) -> dict[str, object]:
    return {"display_name": spec.display_name, "labels": dict(spec.labels)}


@router.get("")
async def list_teams(
    access: Annotated[Access, allow("read", "teams")],
    cursor: Cursor = None,
    limit: Limit = DEFAULT_LIMIT,
) -> TeamPage:
    """The teams you can see."""
    visible = access.visible_teams()
    among = {} if visible is None else {"id": visible}
    rows = await access.scope.teams.list(after=cursor, limit=limit, among=among)
    items, next_cursor = paged(rows, limit, team_of, lambda row: row.id)
    return TeamPage(items=items, next_cursor=next_cursor)


@router.post("", status_code=201)
async def create_team(
    access: Annotated[Access, allow("write", "teams")],
    services: ServicesDep,
    new: NewTeam,
    response: Response,
) -> Team:
    access.check(None)
    row = await access.scope.teams.add(
        records.Team(
            id=services.ids.new(),
            name=new.name,
            display_name=new.spec.display_name,
            labels=dict(new.spec.labels),
        )
    )
    team = team_of(row)
    await access.record("create team", ("team", row.id), after=team.model_dump(mode="json"))
    tag(response, row.version)
    return team


@router.get("/{team_id}")
async def get_team(
    access: Annotated[Access, allow("read", "teams")], team_id: UUID, response: Response
) -> Team:
    row = await found(access.scope.teams, team_id)
    access.check(row.id)
    tag(response, row.version)
    return team_of(row)


@router.put("/{team_id}")
async def update_team(
    access: Annotated[Access, allow("write", "teams")],
    team_id: UUID,
    change: TeamChange,
    response: Response,
    if_match: IfMatch = None,
) -> Team:
    old = await found(access.scope.teams, team_id)
    access.check(old.id)
    row = await access.scope.teams.update(
        team_id, team_columns(change.spec), expected_version=expected_version(if_match)
    )
    before, after = team_of(old), team_of(row)
    await access.record(
        "update team",
        ("team", team_id),
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
    )
    tag(response, row.version)
    return after


@router.delete("/{team_id}", status_code=204)
async def delete_team(
    access: Annotated[Access, allow("write", "teams")], team_id: UUID, if_match: IfMatch = None
) -> None:
    """Only a team without projects, and without limits, budgets or policies that apply to it,
    can be deleted. Its members and admin tokens go with it."""
    access.check(None)
    old = await found(access.scope.teams, team_id)
    await refuse_if_in_use(access.scope, "team", team_id)
    await access.scope.teams.delete(team_id, expected_version=expected_version(if_match))
    await access.record(
        "delete team", ("team", team_id), before=team_of(old).model_dump(mode="json")
    )


async def _team_for_members(access: Access, team_id: UUID) -> records.Team:
    team = await found(access.scope.teams, team_id)
    access.check(team.id)
    return team


def _member(membership: records.Membership, user: records.User) -> Member:
    return Member.model_validate(
        {
            "user_id": user.id,
            "name": user.name,
            "email": user.email,
            "role": membership.role,
            "version": membership.version,
        }
    )


@router.get("/{team_id}/members")
async def list_members(
    access: Annotated[Access, allow("read", "members")], team_id: UUID
) -> MemberList:
    await _team_for_members(access, team_id)
    memberships = await access.scope.memberships.list(team_id=team_id)
    users = {user.id: user for user in await access.scope.users.in_team(team_id)}
    return MemberList(items=[_member(m, users[m.user_id]) for m in memberships])


@router.put("/{team_id}/members/{user_id}")
async def set_member(
    access: Annotated[Access, allow("write", "members")],
    team_id: UUID,
    user_id: UUID,
    change: MemberRole,
) -> Member:
    """Add a user to the team, or change their role in it."""
    await _team_for_members(access, team_id)
    user = await access.scope.users.get(user_id)
    if user is None:
        raise not_found("user")
    old = await access.scope.memberships.get(team_id, user_id)
    if old is None:
        row = await access.scope.memberships.add(
            records.Membership(team_id=team_id, user_id=user_id, role=change.role)
        )
    else:
        row = await access.scope.memberships.set_role(team_id, user_id, change.role)
    before = None if old is None else _member(old, user).model_dump(mode="json")
    after = _member(row, user)
    await access.record(
        "add member" if old is None else "change member",
        ("team", team_id),
        before=before,
        after=after.model_dump(mode="json"),
    )
    return after


@router.delete("/{team_id}/members/{user_id}", status_code=204)
async def remove_member(
    access: Annotated[Access, allow("write", "members")], team_id: UUID, user_id: UUID
) -> None:
    await _team_for_members(access, team_id)
    old = await access.scope.memberships.get(team_id, user_id)
    user = await access.scope.users.get(user_id)
    if old is None or user is None:
        raise not_found("member")
    await access.scope.memberships.remove(team_id, user_id)
    await access.record(
        "remove member", ("team", team_id), before=_member(old, user).model_dump(mode="json")
    )
