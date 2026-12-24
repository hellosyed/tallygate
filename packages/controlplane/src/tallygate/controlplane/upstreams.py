"""Checking a provider's URL when it is saved (ADR 0003)."""

from __future__ import annotations

from ipaddress import ip_address
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import anyio

from tallygate.controlplane.errors import ApiError
from tallygate.core.addresses import ForbiddenAddressError, check_address

if TYPE_CHECKING:
    from tallygate.core.addresses import Resolver

LOOKUP_SECONDS = 2.0
"""How long a lookup may take before the URL is saved without it."""


async def check_upstream(url: str, *, allow_private: bool, resolver: Resolver) -> None:
    """Refuse a URL whose host is, or leads to, an address the gateway would refuse.

    The gateway checks again whenever it connects, because DNS can change. So a name that
    cannot be looked up from here is saved: the gateway may see it differently.
    """
    parts = urlsplit(url)
    host = parts.hostname
    if host is None:
        raise ApiError(422, "invalid_url", "the URL has no host")
    if _is_literal(host):
        addresses = [host]
    else:
        port = parts.port or (443 if parts.scheme == "https" else 80)
        addresses = []
        with anyio.move_on_after(LOOKUP_SECONDS):
            try:
                addresses = await resolver(host, port)
            except (OSError, UnicodeError):
                # Not found, or a name that DNS cannot hold. The gateway refuses it too.
                addresses = []
    for address in addresses:
        try:
            check_address(address, allow_private=allow_private)
        except ForbiddenAddressError as error:
            where = "" if address == host else f"{host} leads to "
            raise ApiError(
                422, "forbidden_address", f"the gateway would refuse it: {where}{error}"
            ) from None


def _is_literal(host: str) -> bool:
    try:
        ip_address(host)
    except ValueError:
        return False
    return True
