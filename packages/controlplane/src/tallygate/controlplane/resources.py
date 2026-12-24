"""What every named resource of the admin API has in common.

A resource is `{id, name, version, createdAt, updatedAt, spec}`, where `spec` is the spec of the
config document of the same kind: it refers to other resources by name, as documents do. Its
`version` is also its `ETag`, and a change sent with `If-Match` is made only if nobody changed
the resource first.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Final, Protocol
from uuid import UUID

from fastapi import Header, Response
from pydantic import BaseModel

from tallygate.config.types import Name
from tallygate.controlplane.errors import ApiError, not_found
from tallygate.controlplane.models import ApiModel
from tallygate.controlplane.roles import Access
from tallygate.store import records
from tallygate.store.repositories import Repository

PRECONDITION_FAILED: Final = 412


class Resource[Spec: BaseModel](ApiModel):
    id: UUID
    name: str
    version: int
    created_at: datetime
    updated_at: datetime
    spec: Spec


class NewResource[Spec: BaseModel](ApiModel):
    name: Name
    """Lower-case letters, digits, dashes and dots. It cannot be changed later."""
    spec: Spec


class ResourceChange[Spec: BaseModel](ApiModel):
    spec: Spec
    """The whole new spec, which replaces the old one."""


class Versioned(Protocol):
    @property
    def id(self) -> UUID: ...
    @property
    def version(self) -> int | None: ...
    @property
    def created_at(self) -> datetime | None: ...
    @property
    def updated_at(self) -> datetime | None: ...


def stored(row: Versioned) -> dict[str, object]:
    """The fields that every stored row has, for a `Resource`."""
    return {
        "id": row.id,
        "version": row.version,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


IfMatch = Annotated[
    str | None,
    Header(description="The `ETag` you last read. The change fails with 412 if it is old."),
]


def expected_version(if_match: str | None) -> int | None:
    """The version that `If-Match` names, or `None` when there is no such header."""
    if if_match is None or if_match.strip() == "*":
        return None
    text = if_match.strip().removeprefix("W/").strip('"')
    if not text.isdigit():
        raise ApiError(PRECONDITION_FAILED, "version_conflict", "If-Match names no version")
    return int(text)


def tag(response: Response, version: int | None) -> None:
    if version is not None:
        response.headers["etag"] = f'"{version}"'


async def named[Record: records.Record](
    repository: Repository[Record], name: str, *, kind: str
) -> Record:
    """The row called `name`, or a 422 that says which name is unknown."""
    found = await repository.list(where={"name": name}, limit=1)
    if not found:
        raise ApiError(422, "invalid_request", f"there is no {kind} called {name!r}")
    return found[0]


async def found[Record: records.Record](repository: Repository[Record], row_id: UUID) -> Record:
    row = await repository.get(row_id)
    if row is None:
        raise not_found()
    return row


async def team_named(access: Access, name: str) -> records.Team:
    """The team called `name`, after checking the caller's role in it.

    An unknown name answers 422 to an organisation admin, who can see every team. Anyone else
    gets the 404 of a team they cannot see, so a name does not tell them whether it exists.
    """
    teams = await access.scope.teams.list(where={"name": name}, limit=1)
    if not teams:
        if access.caller.org_admin:
            raise ApiError(422, "invalid_request", f"there is no team called {name!r}")
        raise not_found()
    access.check(teams[0].id)
    return teams[0]
