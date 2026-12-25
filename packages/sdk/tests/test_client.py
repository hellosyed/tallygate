"""The hand-written parts of the client, against a fake server."""

from __future__ import annotations

import json
from decimal import Decimal
from functools import partial
from uuid import UUID, uuid4

import httpx2
import pytest
from pydantic import TypeAdapter, ValidationError

from tallygate.core.money import Money
from tallygate.sdk import AdminApiError, AdminClient
from tallygate.sdk.base import Usd
from tallygate.sdk.models import BudgetSpec, NewTeam, Scope, TeamChange, TeamSpec

pytestmark = pytest.mark.anyio

USD = TypeAdapter(Usd)


@pytest.mark.parametrize(
    ("given", "micros"),
    [("0.15", 150_000), ("2500", 2_500_000_000), (3, 3_000_000), (Decimal("1.5"), 1_500_000)],
)
def test_dollars_are_read_without_floats(given: object, micros: int) -> None:
    assert USD.validate_python(given) == Money(micros)


@pytest.mark.parametrize("given", [0.1, "1e3", "-1", True, None])
def test_floats_and_nonsense_are_refused(given: object) -> None:
    with pytest.raises(ValidationError):
        USD.validate_python(given)


def test_dollars_are_sent_as_strings() -> None:
    spec = BudgetSpec(scope=Scope(team="search"), period="month", limit_usd=Money(25_500_000))
    sent = spec.model_dump(mode="json", exclude_unset=True)
    assert sent == {"scope": {"team": "search"}, "period": "month", "limitUsd": "25.5"}


class Server:
    """Answers with what each test sets, and keeps what was sent."""

    def __init__(self) -> None:
        self.sent: list[httpx2.Request] = []
        self.answers: list[httpx2.Response] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.sent.append(request)
        return self.answers.pop(0)


@pytest.fixture
def server() -> Server:
    return Server()


@pytest.fixture
async def admin(server: Server) -> AdminClient:
    return AdminClient(
        "https://tallygate.test", "tg-admin-test", transport=httpx2.MockTransport(server)
    )


def team(name: str) -> dict[str, object]:
    return {
        "id": str(uuid4()),
        "name": name,
        "version": 1,
        "createdAt": "2026-12-24T10:00:00Z",
        "updatedAt": "2026-12-24T10:00:00Z",
        "spec": {},
    }


async def test_a_change_sends_only_what_was_set(server: Server, admin: AdminClient) -> None:
    server.answers.append(httpx2.Response(200, json=team("search")))
    team_id = uuid4()
    async with admin:
        changed = await admin.update_team(
            team_id, TeamChange(spec=TeamSpec(display_name="Search")), if_match=3
        )
    request = server.sent[0]
    assert (request.method, request.url.path) == ("PUT", f"/admin/v1/teams/{team_id}")
    assert request.headers["authorization"] == "Bearer tg-admin-test"
    assert request.headers["if-match"] == '"3"'
    assert json.loads(request.content) == {"spec": {"displayName": "Search"}}
    assert changed.name == "search"


async def test_every_follows_the_cursor(server: Server, admin: AdminClient) -> None:
    cursor = uuid4()
    server.answers += [
        httpx2.Response(200, json={"items": [team("a"), team("b")], "nextCursor": str(cursor)}),
        httpx2.Response(200, json={"items": [team("c")], "nextCursor": None}),
    ]
    names = [found.name async for found in admin.every(admin.list_teams)]
    assert names == ["a", "b", "c"]
    assert "cursor" not in server.sent[0].url.params
    assert UUID(server.sent[1].url.params["cursor"]) == cursor


async def test_every_keeps_filters(server: Server, admin: AdminClient) -> None:
    project = uuid4()
    server.answers.append(httpx2.Response(200, json={"items": [], "nextCursor": None}))
    assert [key async for key in admin.every(partial(admin.list_keys, project_id=project))] == []
    assert server.sent[0].url.params["projectId"] == str(project)


def test_a_misspelt_argument_is_refused() -> None:
    with pytest.raises(ValidationError, match="description"):
        TeamSpec(description="Search")  # type: ignore[call-arg]
    assert TeamSpec(display_name="Search").model_dump(exclude_unset=True) == {
        "displayName": "Search"
    }


async def test_a_name_in_the_path_is_quoted(server: Server, admin: AdminClient) -> None:
    resolution = {
        "route": "a",
        "enabled": True,
        "strategy": "priority",
        "targets": [],
        "disabled": [],
        "retry": {},
        "timeouts": {},
    }
    server.answers.append(httpx2.Response(200, json=resolution))
    await admin.resolve_route("../keys?x=")
    assert server.sent[0].url.raw_path == b"/admin/v1/routes/..%2Fkeys%3Fx%3D/resolve"


async def test_a_redirected_delete_did_not_happen(server: Server, admin: AdminClient) -> None:
    server.answers.append(httpx2.Response(301, headers={"location": "https://other.test/"}))
    with pytest.raises(AdminApiError) as raised:
        await admin.delete_team(uuid4())
    assert raised.value.status == 301


async def test_answers_may_have_more_fields(server: Server, admin: AdminClient) -> None:
    later = team("search") | {"later": True}
    later["spec"] = {"later": True}
    server.answers.append(httpx2.Response(201, json=later))
    made = await admin.create_team(NewTeam(name="search", spec=TeamSpec()))
    assert made.name == "search"


@pytest.mark.parametrize(
    ("answer", "kind", "message"),
    [
        (
            httpx2.Response(409, json={"error": {"type": "conflict", "message": "in use"}}),
            "conflict",
            "in use",
        ),
        (httpx2.Response(502, text="<html>Bad gateway</html>"), "http_error", "<html>Bad gateway"),
        (httpx2.Response(500), "http_error", "no message"),
        (
            httpx2.Response(308, headers={"location": "https://elsewhere.test/"}),
            "http_error",
            "no message",
        ),
    ],
)
async def test_errors(
    server: Server, admin: AdminClient, answer: httpx2.Response, kind: str, message: str
) -> None:
    server.answers.append(answer)
    with pytest.raises(AdminApiError) as raised:
        await admin.get_team(uuid4())
    assert (raised.value.status, raised.value.type) == (answer.status_code, kind)
    assert raised.value.message.startswith(message)
