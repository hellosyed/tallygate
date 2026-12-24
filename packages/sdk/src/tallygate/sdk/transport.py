"""How a generated method becomes an HTTP request."""

from __future__ import annotations

from typing import TYPE_CHECKING, overload

from tallygate.sdk.errors import AdminApiError

if TYPE_CHECKING:
    from collections.abc import Mapping
    from uuid import UUID

    import httpx2
    from pydantic import BaseModel

type QueryValue = str | int | UUID | None


class Transport:
    """Sends requests with an `httpx2.AsyncClient` that knows the base URL and credentials."""

    def __init__(self, http: httpx2.AsyncClient) -> None:
        self._http = http

    @overload
    async def _call[Answer: BaseModel](
        self,
        method: str,
        path: str,
        answer: type[Answer],
        *,
        body: BaseModel | None = None,
        query: Mapping[str, QueryValue] | None = None,
        if_match: int | None = None,
    ) -> Answer: ...

    @overload
    async def _call(
        self,
        method: str,
        path: str,
        answer: None,
        *,
        body: BaseModel | None = None,
        query: Mapping[str, QueryValue] | None = None,
        if_match: int | None = None,
    ) -> None: ...

    async def _call[Answer: BaseModel](  # noqa: PLR0913  One for each part of a request.
        self,
        method: str,
        path: str,
        answer: type[Answer] | None,
        *,
        body: BaseModel | None = None,
        query: Mapping[str, QueryValue] | None = None,
        if_match: int | None = None,
    ) -> Answer | None:
        headers = {} if if_match is None else {"if-match": f'"{if_match}"'}
        params = {name: str(value) for name, value in (query or {}).items() if value is not None}
        # Only what the caller set. A PATCH leaves the rest as it is; a PUT replaces the spec,
        # so what is not set goes back to its default.
        sent = None if body is None else body.model_dump(mode="json", exclude_unset=True)
        response = await self._http.request(method, path, json=sent, params=params, headers=headers)
        # Anything but 2xx, redirects too: the client does not follow them, and a delete
        # answered with a 308 has not happened.
        if not response.is_success:
            raise AdminApiError.from_answer(response.status_code, response.content)
        if answer is None:
            return None
        # Later versions of the API may add fields, which this version does not need.
        return answer.model_validate_json(response.content, extra="ignore")
