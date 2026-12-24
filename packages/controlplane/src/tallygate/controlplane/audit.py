"""Writing the audit log, in the same transaction as the change it records (ADR 0019)."""

from __future__ import annotations

from dataclasses import dataclass
from ipaddress import IPv4Address, IPv6Address, ip_address
from typing import Literal
from uuid import UUID

from fastapi import Request
from pydantic import JsonValue

from tallygate.controlplane.context import Principal
from tallygate.core.ids import IdGenerator
from tallygate.store import records
from tallygate.store.repositories import OrgScope

type Actor = tuple[Literal["user", "admin_token", "system"], UUID | None]


def client_address(request: Request) -> IPv4Address | IPv6Address | None:
    """The address the request came from, if it is one. Proxies are not trusted."""
    if request.client is None:
        return None
    try:
        return ip_address(request.client.host)
    except ValueError:
        return None


def actor_of(caller: Principal) -> Actor:
    return caller.actor_type, caller.actor_id


type Target = tuple[str, UUID | str | None]
"""The kind of resource and its id."""


@dataclass(frozen=True)
class Audit:
    """Writes the audit log of one request, in its transaction."""

    scope: OrgScope
    ids: IdGenerator
    request: Request

    async def record(
        self,
        actor: Actor,
        action: str,
        target: Target,
        *,
        before: dict[str, JsonValue] | None = None,
        after: dict[str, JsonValue] | None = None,
    ) -> None:
        """Add one event. `before` and `after` are what the API shows, so hold no secrets."""
        actor_type, actor_id = actor
        target_type, target_id = target
        await self.scope.audit_log.add(
            records.AuditEvent(
                id=self.ids.new(),
                actor_type=actor_type,
                actor_id=actor_id,
                action=action,
                target_type=target_type,
                target_id=None if target_id is None else str(target_id),
                before=None if before is None else dict[str, object](before),
                after=None if after is None else dict[str, object](after),
                ip=client_address(self.request),
            )
        )
