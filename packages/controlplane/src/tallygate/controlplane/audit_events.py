"""`GET /audit-events`: what has changed, and who changed it."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter
from pydantic import JsonValue

from tallygate.controlplane.models import ApiModel
from tallygate.controlplane.pages import DEFAULT_LIMIT, Cursor, Limit, Page, page
from tallygate.controlplane.roles import Access, allow
from tallygate.store import records

router = APIRouter(prefix="/audit-events", tags=["audit"])


class AuditEvent(ApiModel):
    id: UUID
    at: datetime
    actor_type: Literal["user", "admin_token", "system"]
    actor_id: UUID | None
    action: str
    target_type: str
    target_id: str | None
    before: dict[str, JsonValue] | None
    after: dict[str, JsonValue] | None
    ip: str | None


def _event(row: records.AuditEvent) -> AuditEvent:
    return AuditEvent.model_validate(
        {
            "id": row.id,
            "at": row.at,
            "actor_type": row.actor_type,
            "actor_id": row.actor_id,
            "action": row.action,
            "target_type": row.target_type,
            "target_id": row.target_id,
            "before": row.before,
            "after": row.after,
            "ip": None if row.ip is None else str(row.ip),
        }
    )


@router.get("")
async def list_audit_events(
    access: Annotated[Access, allow("read", "audit")],
    cursor: Cursor = None,
    limit: Limit = DEFAULT_LIMIT,
) -> Page[AuditEvent]:
    """Oldest first."""
    rows = await access.scope.audit_log.list(after=cursor, limit=limit)
    return page(rows, limit, _event, lambda row: row.id)
