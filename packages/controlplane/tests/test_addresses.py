"""Finding the client's address, with and without trusted proxies."""

from __future__ import annotations

from ipaddress import ip_address, ip_network

import pytest
from starlette.requests import Request

from tallygate.controlplane.addresses import client_address

PROXIES = [ip_network("10.0.0.0/8"), ip_network("fd00::/8")]


def request(peer: str | None, *forwarded: str) -> Request:
    headers = [(b"x-forwarded-for", value.encode()) for value in forwarded]
    scope = {
        "type": "http",
        "headers": headers,
        "client": None if peer is None else (peer, 1234),
    }
    return Request(scope)


@pytest.mark.parametrize(
    ("peer", "forwarded", "expected"),
    [
        # Nobody trusted: the header is ignored.
        ("198.51.100.1", ["203.0.113.9"], "198.51.100.1"),
        # A trusted proxy: the address it saw.
        ("10.0.0.2", ["203.0.113.9"], "203.0.113.9"),
        # The client wrote the left part; the proxy appended what it saw.
        ("10.0.0.2", ["6.6.6.6, 203.0.113.9"], "203.0.113.9"),
        # Two trusted proxies in a row.
        ("10.0.0.2", ["203.0.113.9, 10.1.1.1"], "203.0.113.9"),
        # The header in several lines.
        ("10.0.0.2", ["6.6.6.6", "203.0.113.9"], "203.0.113.9"),
        # Something that is not an address: stop at the last trusted hop.
        ("10.0.0.2", ["203.0.113.9, nonsense"], "10.0.0.2"),
        # Only trusted hops: the furthest one.
        ("10.0.0.2", ["10.3.3.3, 10.1.1.1"], "10.3.3.3"),
        ("10.0.0.2", [], "10.0.0.2"),
        ("fd00::1", ["2001:db8::7"], "2001:db8::7"),
    ],
)
def test_client_address(peer: str, forwarded: list[str], expected: str) -> None:
    assert client_address(request(peer, *forwarded), PROXIES) == ip_address(expected)


def test_without_a_peer_there_is_no_address() -> None:
    assert client_address(request(None, "203.0.113.9"), PROXIES) is None
    assert client_address(request("testclient"), PROXIES) is None
