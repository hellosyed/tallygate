"""Which addresses the gateway may connect to."""

from __future__ import annotations

import ipaddress

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tallygate.providers.addresses import ForbiddenAddressError, check_address

PUBLIC = ["1.1.1.1", "104.18.7.192", "172.32.0.1", "2606:4700::6812:7c0", "64:ff9b::1.1.1.1"]
PRIVATE = [
    "10.0.0.1",
    "172.16.0.1",
    "172.31.255.255",
    "192.168.1.1",
    "127.0.0.1",
    "127.8.8.8",
    "100.64.0.1",
    "::1",
    "fd12:3456:789a::1",
    "::ffff:10.0.0.1",
    "::ffff:127.0.0.1",
    "64:ff9b::10.0.0.1",
]
NEVER = [
    "169.254.169.254",  # Metadata on AWS, Azure, Google Cloud and others.
    "169.254.170.2",  # Credentials for AWS containers.
    "::ffff:169.254.169.254",
    "::ffff:a9fe:a9fe",
    "64:ff9b::169.254.169.254",
    "fd00:ec2::254",  # Metadata on AWS over IPv6.
    "fd20:ce::254",  # Metadata on Google Cloud over IPv6.
    "100.100.100.200",  # Metadata on Alibaba Cloud.
    "168.63.129.16",  # The host agent on Azure, which has a public address.
    "192.0.0.192",  # Metadata on Oracle Cloud.
    "fe80::1",
    "fe80::1%en0",
    "fec0::1",
    "0.0.0.0",  # noqa: S104  # Connects to this machine on Linux.
    "0.1.2.3",
    "::",
    "::127.0.0.1",  # An old way to write IPv4 inside IPv6.
    "224.0.0.1",
    "ff02::1",
    "255.255.255.255",
    "240.0.0.1",
    "198.18.0.1",
    "192.0.2.1",
    "2001:db8::1",
    "2002:7f00:1::",  # 6to4, which holds 127.0.0.1.
    "2001:0:7f00:1::",  # Teredo.
    "64:ff9b:1::a00:1",  # NAT64 for local use.
]


@pytest.mark.parametrize("address", PUBLIC)
@pytest.mark.parametrize("allow_private", [False, True])
def test_public_addresses_are_allowed(address: str, allow_private: bool) -> None:
    check_address(address, allow_private=allow_private)


@pytest.mark.parametrize("address", PRIVATE)
def test_private_addresses_need_permission(address: str) -> None:
    check_address(address, allow_private=True)
    with pytest.raises(ForbiddenAddressError):
        check_address(address, allow_private=False)


@pytest.mark.parametrize("address", NEVER)
@pytest.mark.parametrize("allow_private", [False, True])
def test_some_addresses_are_never_allowed(address: str, allow_private: bool) -> None:
    with pytest.raises(ForbiddenAddressError):
        check_address(address, allow_private=allow_private)


def allowed(address: str, *, allow_private: bool) -> bool:
    try:
        check_address(address, allow_private=allow_private)
    except ForbiddenAddressError:
        return False
    return True


@given(address=st.ip_addresses())
def test_nothing_passes_as_public_that_python_calls_private(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> None:
    """Hypothesis draws from the special ranges often. NAT64 is judged by what is inside it."""
    if allowed(str(address), allow_private=False) and address not in ipaddress.ip_network(
        "64:ff9b::/96"
    ):
        assert address.is_global
        assert not address.is_multicast


@given(address=st.ip_addresses(v=4), allow_private=st.booleans())
def test_ipv4_inside_ipv6_is_judged_as_ipv4(
    address: ipaddress.IPv4Address,
    allow_private: bool,
) -> None:
    expected = allowed(str(address), allow_private=allow_private)
    assert allowed(f"::ffff:{address}", allow_private=allow_private) == expected
    assert allowed(f"64:ff9b::{address}", allow_private=allow_private) == expected


def test_a_name_is_not_an_address() -> None:
    with pytest.raises(ForbiddenAddressError):
        check_address("localhost", allow_private=True)
