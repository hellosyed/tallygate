"""Which addresses the gateway may connect to.

An administrator chooses provider URLs, and DNS chooses what they lead to. Without a check,
either could point the gateway at a cloud metadata service or a database (ADR 0003). The
gateway checks every address it connects to, and the control plane checks a provider's URL
when it is saved, with the same rules.

The ranges are listed here instead of asking `ipaddress`, whose answers have changed between
patch releases of Python.
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Awaitable, Callable, Sequence
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address

type Resolver = Callable[[str, int], Awaitable[list[str]]]
"""Turns a host name into addresses, best first."""


async def resolve(host: str, port: int) -> list[str]:
    """Ask the operating system."""
    loop = asyncio.get_running_loop()
    found = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(address[0]) for *_, address in found))


_PRIVATE_V4 = [
    IPv4Network("10.0.0.0/8"),
    IPv4Network("100.64.0.0/10"),  # Carrier-grade NAT, and pods in some clusters.
    IPv4Network("127.0.0.0/8"),
    IPv4Network("172.16.0.0/12"),
    IPv4Network("192.168.0.0/16"),
]
_NEVER_V4 = [
    IPv4Network("0.0.0.0/8"),
    IPv4Network("100.100.100.200/32"),  # Metadata on Alibaba Cloud.
    IPv4Network("168.63.129.16/32"),  # The host agent on Azure. A public address.
    IPv4Network("169.254.0.0/16"),  # Link-local, with metadata on most clouds.
    IPv4Network("192.0.0.0/24"),  # Protocol assignments, with metadata on Oracle Cloud.
    IPv4Network("192.0.2.0/24"),  # Documentation.
    IPv4Network("192.88.99.0/24"),  # Relays from IPv6, which are gone.
    IPv4Network("198.18.0.0/15"),  # Benchmarks.
    IPv4Network("198.51.100.0/24"),  # Documentation.
    IPv4Network("203.0.113.0/24"),  # Documentation.
    IPv4Network("224.0.0.0/3"),  # Multicast, reserved and broadcast.
]
_PRIVATE_V6 = [IPv6Network("::1/128"), IPv6Network("fc00::/7")]
_PUBLIC_V6 = IPv6Network("2000::/3")
_NEVER_V6 = [
    IPv6Network("2001::/23"),  # Protocol assignments, with Teredo.
    IPv6Network("2001:db8::/32"),  # Documentation.
    IPv6Network("2002::/16"),  # 6to4, which can hold any IPv4 address.
    IPv6Network("3fff::/20"),  # Documentation.
    IPv6Network("fd00:ec2::254/128"),  # Metadata on AWS.
    IPv6Network("fd20:ce::254/128"),  # Metadata on Google Cloud.
]
_NAT64 = IPv6Network("64:ff9b::/96")


class ForbiddenAddressError(Exception):
    """The gateway must not connect to this address."""


def check_address(address: str, *, allow_private: bool) -> None:
    """Raise `ForbiddenAddressError` unless the gateway may connect to an address.

    `allow_private` is for model servers on the same network. It never opens link-local and
    metadata addresses.
    """
    try:
        ip = _unwrap(ip_address(address))
    except ValueError as error:
        raise ForbiddenAddressError(f"{address!r} is not an IP address") from error
    if isinstance(ip, IPv4Address):
        never = any(ip in network for network in _NEVER_V4)
        private = any(ip in network for network in _PRIVATE_V4)
        public = not private
    else:
        never = any(ip in network for network in _NEVER_V6)
        private = any(ip in network for network in _PRIVATE_V6)
        public = ip in _PUBLIC_V6
    if never or not (public or private):
        raise ForbiddenAddressError(f"{address} is never a provider")
    if private and not allow_private:
        raise ForbiddenAddressError(f"{address} is private")


def _unwrap(ip: IPv4Address | IPv6Address) -> IPv4Address | IPv6Address:
    """The IPv4 address that a connection would really go to, if there is one inside."""
    if isinstance(ip, IPv6Address):
        if ip.ipv4_mapped is not None:
            return ip.ipv4_mapped
        if ip in _NAT64:
            return IPv4Address(int(ip) & 0xFFFF_FFFF)
    return ip


type Address = IPv4Address | IPv6Address
type Network = IPv4Network | IPv6Network


def client_address(
    peer: str | None, forwarded: Sequence[str], trusted: Sequence[Network]
) -> Address | None:
    """The address of a client, from the peer's address and its `X-Forwarded-For` headers.

    It is the peer's address, unless the peer is one of the `trusted` proxies. Then
    `X-Forwarded-For` is read from the right, past the trusted proxies, to the first address
    that is not one: everything to the left of it could have been written by the client.
    """
    if peer is None:
        return None
    found = _parse(peer)
    if found is None or not _trusted(found, trusted):
        return found
    hops = [hop for value in forwarded for hop in value.split(",")]
    for hop in reversed(hops):
        address = _parse(hop)
        if address is None:
            # Something the proxies did not write: stop at the last address they vouch for.
            return found
        found = address
        if not _trusted(address, trusted):
            return address
    return found


def _parse(text: str) -> Address | None:
    try:
        return ip_address(text.strip())
    except ValueError:
        return None


def _trusted(address: Address, trusted: Sequence[Network]) -> bool:
    return any(address.version == network.version and address in network for network in trusted)
