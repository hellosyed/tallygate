"""Telling gateways that the config changed, so that they poll at once (ADR 0021).

This is only a hint. A gateway that misses it polls within its usual interval, so a failure here
never fails the change that caused it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

import anyio
from fastapi import Request
from redis.exceptions import RedisError

from tallygate.config.snapshot import CHANNEL

if TYPE_CHECKING:
    from redis.asyncio import Redis

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 1.0


async def nobody() -> None:
    """For a control plane without Redis: gateways find changes by polling."""


@dataclass(frozen=True)
class RedisAnnouncer:
    client: Redis

    async def __call__(self) -> None:
        try:
            with anyio.fail_after(TIMEOUT_SECONDS):
                await self.client.publish(CHANNEL, "changed")
        except (RedisError, OSError, TimeoutError) as error:
            logger.warning(
                "cannot tell gateways about a change, so they find it by polling: %s",
                type(error).__name__,
            )


def changes_config(request: Request) -> None:
    """A dependency for the routers whose resources are in the snapshot."""
    request.state.changes_config = True


def changed_config(request: Request) -> bool:
    return request.method not in {"GET", "HEAD", "OPTIONS"} and bool(
        getattr(request.state, "changes_config", False)
    )
