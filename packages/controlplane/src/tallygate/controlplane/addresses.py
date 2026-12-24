"""Where a request to the admin API came from (ADR 0018)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tallygate.core import addresses

if TYPE_CHECKING:
    from collections.abc import Sequence

    from fastapi import Request

    from tallygate.core.addresses import Address, Network


def client_address(request: Request, trusted: Sequence[Network]) -> Address | None:
    """The client's address: see `tallygate.core.addresses.client_address`."""
    peer = None if request.client is None else request.client.host
    return addresses.client_address(peer, request.headers.getlist("x-forwarded-for"), trusted)
