"""`tallygate migrate`, `tallygate bootstrap`, and the admin API built from settings."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import anyio.to_thread
import httpx2
import pytest

from tallygate.config.crypto import generate_key
from tallygate.config.signing import InternalSecrets, generate_internal_secret
from tallygate.config.snapshot import read_signed
from tallygate.config.tokens import generate_pepper
from tallygate.controlplane import command
from tallygate.controlplane.internal import SIGNATURE_HEADER, SNAPSHOT_PATH
from tallygate.controlplane.settings import ControlplaneSettings

from .conftest import BASE_URL

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.ext.asyncio import AsyncEngine

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


@pytest.fixture
def environment(empty_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> AsyncEngine:
    url = empty_engine.url.render_as_string(hide_password=False)
    monkeypatch.setenv("TALLYGATE_CONTROLPLANE_DATABASE_URL", url)
    monkeypatch.setenv("TALLYGATE_PEPPER", generate_pepper())
    monkeypatch.setenv("TALLYGATE_KEK", generate_key())
    monkeypatch.setenv("TALLYGATE_INTERNAL_SECRET", generate_internal_secret())
    return empty_engine


async def run(function: Callable[[], None]) -> int:
    """Run a command as the shell would, in a thread with its own event loop."""
    try:
        await anyio.to_thread.run_sync(function)
    except SystemExit as exit_:
        return int(exit_.code or 0)
    return 0


async def test_migrate_then_bootstrap_once(
    environment: AsyncEngine, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await run(command.migrate) == 0
    assert await run(command.migrate) == 0
    assert capsys.readouterr().out.count("up to date") == 2
    internal = command.build_internal_app(ControlplaneSettings(), environment)
    keys = InternalSecrets.load(ControlplaneSettings().internal_secret)
    token = {"authorization": f"Bearer {keys.token()}"}
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=internal), base_url=BASE_URL
    ) as client:
        assert (await client.get(SNAPSHOT_PATH, headers=token)).status_code == 503

    assert await run(lambda: command.bootstrap("Root@Example.com", name="Root")) == 0
    printed = capsys.readouterr().out
    found = re.search(r"Password, shown only now: (\S+)", printed)
    assert found is not None
    password = found.group(1)
    assert len(password) == 24

    app = command.build_app(ControlplaneSettings(), environment)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url=BASE_URL
    ) as client:
        answer = await client.post(
            "/admin/v1/auth/login", json={"email": "root@example.com", "password": password}
        )
        assert answer.status_code == 200, answer.text
        assert answer.json()["orgAdmin"] is True
        cookie = answer.headers["set-cookie"].split(";")[0]
        events = await client.get("/admin/v1/audit-events", headers={"cookie": cookie})
        assert [event["action"] for event in events.json()["items"]] == ["bootstrap", "sign in"]

    # Read in a read-only REPEATABLE READ transaction, and versioned in another.
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=internal), base_url=BASE_URL
    ) as client:
        answer = await client.get(SNAPSHOT_PATH, headers=token)
        assert answer.status_code == 200, answer.text
        assert read_signed(answer.content, answer.headers[SIGNATURE_HEADER], keys).version == 1

    assert await run(lambda: command.bootstrap("other@example.com")) == 2
    again = capsys.readouterr()
    assert "has an organisation already" in again.err
    assert "Password" not in again.out


@pytest.mark.parametrize(
    ("email", "slug", "message"),
    [
        ("not-an-address", "default", "is not an email address"),
        ("a@example.com", "Not A Slug", "The slug can have"),
    ],
)
async def test_bootstrap_checks_what_it_is_given(
    environment: AsyncEngine,
    capsys: pytest.CaptureFixture[str],
    email: str,
    slug: str,
    message: str,
) -> None:
    assert await run(lambda: command.bootstrap(email, slug=slug)) == 2
    assert message in capsys.readouterr().err


async def test_missing_settings_are_named(
    environment: AsyncEngine,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TALLYGATE_PEPPER")
    with pytest.raises(SystemExit):
        command.build_app(ControlplaneSettings(), environment)
    assert "TALLYGATE_PEPPER" in capsys.readouterr().err

    monkeypatch.delenv("TALLYGATE_CONTROLPLANE_DATABASE_URL")
    assert await run(command.migrate) == 2
    assert "TALLYGATE_CONTROLPLANE_DATABASE_URL" in capsys.readouterr().err
