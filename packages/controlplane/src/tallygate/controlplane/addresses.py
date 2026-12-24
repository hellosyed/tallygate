"""Where a request came from (ADR 0018)."""

from __future__ import annotations

from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

    from fastapi import Request

type Address = IPv4Address | IPv6Address
type Network = IPv4Network | IPv6Network


def _parse(text: str) -> Address | None:
    try:
        return ip_address(text.strip())
    except ValueError:
        return None


def client_address(request: Request, trusted: Sequence[Network]) -> Address | None:
    """The client's address.

    It is the address the request came from, unless that is one of the `trusted` proxies. Then
    `X-Forwarded-For` is read from the right, past the trusted proxies, to the first address
    that is not one: everything to the left of it could have been written by the client.
    """
    if request.client is None:
        return None
    found = _parse(request.client.host)
    if found is None or not _trusted(found, trusted):
        return found
    hops = [hop for value in request.headers.getlist("x-forwarded-for") for hop in value.split(",")]
    for hop in reversed(hops):
        address = _parse(hop)
        if address is None:
            # Something the proxies did not write: stop at the last address they vouch for.
            return found
        found = address
        if not _trusted(address, trusted):
            return address
    return found


def _trusted(address: Address, trusted: Sequence[Network]) -> bool:
    return any(address.version == network.version and address in network for network in trusted)
