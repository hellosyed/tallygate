"""Polling when the control plane says the config changed (ADR 0021)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import anyio
import pytest
from redis.asyncio import Redis

from tallygate.config.snapshot import CHANNEL
from tallygate.dataplane.snapshots import listen_for_changes

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


class Source:
    """Counts the polls it was asked for."""

    poll_seconds = 10.0

    def __init__(self) -> None:
        self.polls = 0

    def poll_now(self) -> None:
        self.polls += 1


@pytest.fixture
async def redis(redis_url: str) -> AsyncIterator[Redis]:
    client = Redis.from_url(redis_url)
    yield client
    await client.aclose()


async def until(check: Callable[[], bool], seconds: float = 10) -> None:
    with anyio.fail_after(seconds):
        while not check():  # noqa: ASYNC110
            await anyio.sleep(0.02)


async def test_polls_on_subscribing_on_each_message_and_after_reconnecting(
    redis: Redis, redis_url: str
) -> None:
    source = Source()
    listener = Redis.from_url(redis_url)
    async with anyio.create_task_group() as group:
        group.start_soon(listen_for_changes, listener, source)  # type: ignore[arg-type]
        # Subscribing polls: something may have changed while it was not listening. The
        # server has confirmed the subscription by then.
        await until(lambda: source.polls == 1)
        await redis.publish(CHANNEL, "changed")
        await until(lambda: source.polls == 2)

        # Redis drops the connection. Reconnecting and subscribing again polls again.
        await redis.client_kill_filter(_type="pubsub")
        await until(lambda: source.polls == 3)
        await redis.publish(CHANNEL, "changed")
        await until(lambda: source.polls == 4)
        group.cancel_scope.cancel()
    await listener.aclose()
