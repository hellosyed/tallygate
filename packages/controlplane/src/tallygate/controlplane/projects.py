"""`/projects`: applications, each owned by one team. Gateway keys belong to a project."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Response

from tallygate.config.documents import ProjectSpec
from tallygate.controlplane.context import ServicesDep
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
    team_named,
)
from tallygate.controlplane.roles import Access, allow
from tallygate.controlplane.scopes import refuse_if_in_use
from tallygate.store import records
from tallygate.store.repositories import OrgScope

router = APIRouter(prefix="/projects", tags=["projects"])


class Project(Resource[ProjectSpec]):
    """An application. Gateway keys belong to a project."""


class ProjectPage(Page[Project]):
    pass


class NewProject(NewResource[ProjectSpec]):
    pass


class ProjectChange(ResourceChange[ProjectSpec]):
    pass


def project_of(row: records.Project, team_name: str) -> Project:
    spec = ProjectSpec.model_validate(
        {
            "team": team_name,
            "displayName": row.display_name,
            "bodyLogging": {
                "mode": row.body_logging,
                "sampleRate": row.body_log_sample_rate,
                "ttlDays": row.body_log_ttl_days,
            },
        }
    )
    return Project.model_validate({**stored(row), "name": row.name, "spec": spec})


def project_columns(spec: ProjectSpec, team: records.Team) -> dict[str, object]:
    return {
        "team_id": team.id,
        "display_name": spec.display_name,
        "body_logging": spec.body_logging.mode,
        "body_log_sample_rate": spec.body_logging.sample_rate,
        "body_log_ttl_days": spec.body_logging.ttl_days,
    }


async def _team_names(scope: OrgScope, team_ids: set[UUID]) -> dict[UUID, str]:
    teams = await scope.teams.list(among={"id": team_ids}, limit=500)
    return {team.id: team.name for team in teams}


async def visible_project(access: Access, project_id: UUID) -> tuple[records.Project, str]:
    """The project and the name of its team, after checking the caller's role in that team."""
    row = await found(access.scope.projects, project_id)
    access.check(row.team_id)
    team = await found(access.scope.teams, row.team_id)
    return row, team.name


@router.get("")
async def list_projects(
    access: Annotated[Access, allow("read", "projects")],
    team_id: Annotated[UUID | None, Query(alias="teamId")] = None,
    cursor: Cursor = None,
    limit: Limit = DEFAULT_LIMIT,
) -> ProjectPage:
    """The projects you can see, of one team or of all."""
    visible = access.visible_teams()
    among: dict[str, set[UUID]] = {}
    if visible is not None:
        among["team_id"] = set(visible)
    if team_id is not None:
        among["team_id"] = among.get("team_id", {team_id}) & {team_id}
    rows = await access.scope.projects.list(after=cursor, limit=limit, among=among)
    names = await _team_names(access.scope, {row.team_id for row in rows})
    items, next_cursor = paged(
        rows, limit, lambda row: project_of(row, names[row.team_id]), lambda row: row.id
    )
    return ProjectPage(items=items, next_cursor=next_cursor)


@router.post("", status_code=201)
async def create_project(
    access: Annotated[Access, allow("write", "projects")],
    services: ServicesDep,
    new: NewProject,
    response: Response,
) -> Project:
    team = await team_named(access, new.spec.team)
    row = await access.scope.projects.add(
        records.Project(
            id=services.ids.new(),
            team_id=team.id,
            name=new.name,
            display_name=new.spec.display_name,
            body_logging=new.spec.body_logging.mode,
            body_log_sample_rate=new.spec.body_logging.sample_rate,
            body_log_ttl_days=new.spec.body_logging.ttl_days,
        )
    )
    project = project_of(row, team.name)
    await access.record(
        "create project", ("project", row.id), after=project.model_dump(mode="json")
    )
    tag(response, row.version)
    return project


@router.get("/{project_id}")
async def get_project(
    access: Annotated[Access, allow("read", "projects")], project_id: UUID, response: Response
) -> Project:
    row, team_name = await visible_project(access, project_id)
    tag(response, row.version)
    return project_of(row, team_name)


@router.put("/{project_id}")
async def update_project(
    access: Annotated[Access, allow("write", "projects")],
    project_id: UUID,
    change: ProjectChange,
    response: Response,
    if_match: IfMatch = None,
) -> Project:
    """Moving a project to another team needs the right role in both teams."""
    old, old_team = await visible_project(access, project_id)
    team = await team_named(access, change.spec.team)
    row = await access.scope.projects.update(
        project_id, project_columns(change.spec, team), expected_version=expected_version(if_match)
    )
    before, after = project_of(old, old_team), project_of(row, team.name)
    await access.record(
        "update project",
        ("project", project_id),
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
    )
    tag(response, row.version)
    return after


@router.delete("/{project_id}", status_code=204)
async def delete_project(
    access: Annotated[Access, allow("write", "projects")],
    project_id: UUID,
    if_match: IfMatch = None,
) -> None:
    """Only a project without gateway keys, and without limits, budgets or policies that apply
    to it, can be deleted."""
    old, team_name = await visible_project(access, project_id)
    await refuse_if_in_use(access.scope, "project", project_id)
    await access.scope.projects.delete(project_id, expected_version=expected_version(if_match))
    await access.record(
        "delete project",
        ("project", project_id),
        before=project_of(old, team_name).model_dump(mode="json"),
    )
