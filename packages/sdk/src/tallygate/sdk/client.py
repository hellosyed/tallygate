"""`AdminClient`: the generated operations, with an admin token and paging."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, Self

import httpx2

from tallygate.sdk.operations import Operations

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable
    from types import TracebackType
    from uuid import UUID

DEFAULT_TIMEOUT = 30.0
"""Seconds. The admin API answers quickly, so a long wait means something is wrong."""


class Page[Item](Protocol):
    @property
    def items(self) -> list[Item]: ...

    @property
    def next_cursor(self) -> UUID | None: ...


class ListMethod[Item](Protocol):
    """A method such as `list_teams`, which takes a `cursor` and returns one page."""

    def __call__(self, *, cursor: UUID | None = None) -> Awaitable[Page[Item]]: ...


class AdminClient(Operations):
    """The admin API, as an admin token sees it.

        async with AdminClient("https://tallygate.example.com", token) as admin:
            team = await admin.create_team(NewTeam(name="search", spec=TeamSpec()))
            async for key in admin.every(admin.list_keys):
                ...
            async for key in admin.every(partial(admin.list_keys, project_id=project.id)):
                ...

    Every method raises `AdminApiError` when the answer is not a success. Methods that change
    a resource take `if_match`, the `version` you last read: the change fails with 412 if
    someone changed it since.
    """

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(
            httpx2.AsyncClient(
                base_url=base_url,
                headers={"authorization": f"Bearer {token}"},
                timeout=timeout,
                transport=transport,
                follow_redirects=False,
            )
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        await self._http.aclose()

    async def every[Item](self, list_page: ListMethod[Item]) -> AsyncIterator[Item]:
        """Every item of a list, following `next_cursor` page by page.

        To filter, pass the filter with `functools.partial`:
        `admin.every(partial(admin.list_keys, project_id=project.id))`.
        """
        cursor: UUID | None = None
        while True:
            page = await list_page(cursor=cursor)
            for item in page.items:
                yield item
            if page.next_cursor is None:
                return
            cursor = page.next_cursor
