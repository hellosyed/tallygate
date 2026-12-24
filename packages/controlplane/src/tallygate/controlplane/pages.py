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
    """Subclass it with a name, such as `TeamPage(Page[Team])`, for a readable OpenAPI schema."""

    items: list[Item]
    next_cursor: UUID | None
    """Pass it as `cursor` for the next page. `null` on the last page."""


def paged[Row, Item: BaseModel](
    rows: Sequence[Row], limit: int, item: Callable[[Row], Item], row_id: Callable[[Row], UUID]
) -> tuple[list[Item], UUID | None]:
    """The items of a page of `rows`, which holds at most `limit` of them in id order, and the
    cursor of the next page."""
    more = len(rows) == limit
    return [item(row) for row in rows], row_id(rows[-1]) if more else None


def next_cursor[Row](rows: Sequence[Row], limit: int, row_id: Callable[[Row], UUID]) -> UUID | None:
    """The cursor of the page after `rows`, which holds at most `limit` of them in id order."""
    return row_id(rows[-1]) if len(rows) == limit else None
