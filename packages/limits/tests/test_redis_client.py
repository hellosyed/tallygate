"""The Redis client when answers are late, which the limiter does not wait for."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from tallygate.limits.asks import Admitted, Slot
from tallygate.limits.redis_store import RedisStore, connect

from .conftest import asking

if TYPE_CHECKING:
    from .conftest import Shared

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


async def test_a_late_answer_is_not_given_to_the_next_request(
    redis_url: str, shared: Shared
) -> None:
    """Otherwise a request could be admitted with the answer that another one should have got."""
    async with connect(redis_url, max_connections=1) as client:
        store = RedisStore(client)
        full = Slot(key=shared.key("full"), limit=1)
        free = Slot(key=shared.key("free"), limit=100)
        assert isinstance(await store.admit(asking(full)), Admitted)
        for _ in range(5):
            await shared.client.client_pause(200)
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.05):
                    await store.admit(asking(free))
            # This one is refused. The late answer would say that it is admitted.
            assert not isinstance(await store.admit(asking(full)), Admitted)
