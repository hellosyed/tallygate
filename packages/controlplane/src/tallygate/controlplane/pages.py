"""Cursor pagination: `?cursor=&limit=`, with `nextCursor` in every page."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Annotated, Final
from uuid import UUID

from fastapi import Query
from pydantic import BaseModel

from tallygate.controlplane.models import ApiModel

DEFAULT_LIMIT: Final = 100
MAX_LIMIT: Final = 500

Cursor = Annotated[UUID | None, Query(description="The `nextCursor` of the previous page.")]
Limit = Annotated[int, Query(ge=1, le=MAX_LIMIT, description="The most items in the page.")]


class Page[Item: BaseModel](ApiModel):
    items: list[Item]
    next_cursor: UUID | None
    """Pass it as `cursor` for the next page. `null` on the last page."""


def page[Row, Item: BaseModel](
    rows: Sequence[Row], limit: int, item: Callable[[Row], Item], row_id: Callable[[Row], UUID]
) -> Page[Item]:
    """A page of `rows`, which holds at most `limit` of them in id order."""
    more = len(rows) == limit
    return Page[Item](
        items=[item(row) for row in rows], next_cursor=row_id(rows[-1]) if more else None
    )
