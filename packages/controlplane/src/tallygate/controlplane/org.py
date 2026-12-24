"""`/org`: the organisation itself."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Response
from pydantic import Field

from tallygate.controlplane.errors import not_found
from tallygate.controlplane.models import ApiModel
from tallygate.controlplane.resources import IfMatch, expected_version, tag
from tallygate.controlplane.roles import Access, allow
from tallygate.store import records

router = APIRouter(prefix="/org", tags=["organisation"])


class Organization(ApiModel):
    id: UUID
    name: str
    slug: str
    version: int
    created_at: datetime
    updated_at: datetime


class OrganizationChange(ApiModel):
    name: Annotated[str, Field(min_length=1, max_length=200)]


def _organization(row: records.Organization) -> Organization:
    return Organization.model_validate(
        {
            "id": row.id,
            "name": row.name,
            "slug": row.slug,
            "version": row.version,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }
    )


@router.get("")
async def get_organization(
    access: Annotated[Access, allow("read", "org")], response: Response
) -> Organization:
    row = await access.scope.organization.get()
    if row is None:
        raise not_found()
    tag(response, row.version)
    return _organization(row)


@router.patch("")
async def update_organization(
    access: Annotated[Access, allow("write", "org")],
    change: OrganizationChange,
    response: Response,
    if_match: IfMatch = None,
) -> Organization:
    old = await access.scope.organization.get()
    if old is None:
        raise not_found()
    row = await access.scope.organization.update(
        {"name": change.name}, expected_version=expected_version(if_match)
    )
    before, after = _organization(old), _organization(row)
    await access.record(
        "update organisation",
        ("organization", row.id),
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
    )
    tag(response, row.version)
    return after
