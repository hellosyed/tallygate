"""Telling gateways about changes: only committed ones, and never failing them (ADR 0021)."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from typing import TYPE_CHECKING, cast

import pytest
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError

from tallygate.config.snapshot import CHANNEL
from tallygate.controlplane.announce import RedisAnnouncer

from .test_resources import V1, sign_in

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    import httpx2

    from tallygate.controlplane.context import Services

    from .conftest import World


class Calls:
    def __init__(self) -> None:
        self.count = 0

    async def __call__(self) -> None:
        self.count += 1


@pytest.fixture
def announced() -> Calls:
    return Calls()


@pytest.fixture
def services(services: Services, announced: Calls) -> Services:
    return dataclasses.replace(services, announce=announced)


@pytest.mark.integration
@pytest.mark.anyio
async def test_only_committed_changes_to_the_snapshot(
    client: httpx2.AsyncClient, world: World, announced: Calls
) -> None:
    # Signing in writes too, but nothing that is in the snapshot.
    admin = await sign_in(client, world.admin.email, world.password)
    assert announced.count == 0
    made = await client.post(f"{V1}/teams", headers=admin, json={"name": "ml", "spec": {}})
    assert made.status_code == 201
    assert announced.count == 1
    await client.get(f"{V1}/teams", headers=admin)
    assert announced.count == 1
    clash = await client.post(f"{V1}/teams", headers=admin, json={"name": "ml", "spec": {}})
    assert clash.status_code == 409
    assert announced.count == 1


class Failing:
    def __init__(self, error: BaseException | None) -> None:
        self.error = error

    async def publish(self, channel: str, message: str) -> int:
        if self.error is None:
            await asyncio.sleep(10)
            return 0
        raise self.error


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error", [RedisConnectionError("refused"), OSError("unreachable"), None], ids=str
)
async def test_a_failure_is_only_logged(
    error: BaseException | None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    announcer = RedisAnnouncer(cast("Redis", Failing(error)))
    await announcer()
    assert "they find it by polling" in caplog.text


@pytest.fixture
async def redis(redis_url: str) -> AsyncIterator[Redis]:
    client = Redis.from_url(redis_url)
    yield client
    await client.aclose()


@pytest.mark.integration
@pytest.mark.anyio
async def test_publishes_on_the_channel(redis: Redis) -> None:
    async with redis.pubsub() as pubsub:
        await pubsub.subscribe(CHANNEL)
        confirmed = await pubsub.get_message(timeout=5)
        assert confirmed is not None
        assert confirmed["type"] == "subscribe"
        await RedisAnnouncer(redis)()
        message = await pubsub.get_message(timeout=5)
        assert message is not None
        assert (message["type"], message["channel"]) == ("message", CHANNEL.encode())
