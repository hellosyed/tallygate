"""A provider's URL is checked when it is saved, with the gateway's address rules."""

from __future__ import annotations

import anyio
import pytest

from tallygate.controlplane import upstreams
from tallygate.controlplane.errors import ApiError
from tallygate.controlplane.upstreams import check_upstream
from tallygate.core.addresses import resolve

pytestmark = pytest.mark.anyio

NAMES = {
    "public.test": ["2.2.2.2", "2001:4860::8"],
    "inside.test": ["10.1.2.3"],
    "both.test": ["2.2.2.2", "10.1.2.3"],
    "metadata.test": ["2.2.2.2", "169.254.169.254"],
}
LOOKED_UP: list[tuple[str, int]] = []


async def resolver(host: str, port: int) -> list[str]:
    LOOKED_UP.append((host, port))
    if host == "slow.test":
        await anyio.sleep(60)
    if host not in NAMES:
        raise OSError("no such name")
    return NAMES[host]


async def refused(url: str, *, allow_private: bool = False) -> str:
    with pytest.raises(ApiError) as caught:
        await check_upstream(url, allow_private=allow_private, resolver=resolver)
    assert (caught.value.status, caught.value.kind) == (422, "forbidden_address")
    return caught.value.message


@pytest.mark.parametrize(
    "url",
    [
        "https://public.test/v1",
        "http://2.2.2.2:8000",
        "https://[2001:4860::8]/v1",
        # The gateway checks again when it connects, so a name that does not resolve here is kept.
        "https://unknown.test",
        "https://slow.test",
    ],
)
async def test_allowed(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(upstreams, "LOOKUP_SECONDS", 0.05)
    await check_upstream(url, allow_private=False, resolver=resolver)


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("http://10.0.0.5:8000", "10.0.0.5 is private"),
        ("http://127.0.0.1", "127.0.0.1 is private"),
        ("http://[::ffff:10.0.0.5]", "is private"),
        ("https://inside.test", "inside.test leads to 10.1.2.3 is private"),
        ("https://both.test", "both.test leads to 10.1.2.3 is private"),
    ],
)
async def test_private_needs_permission(url: str, message: str) -> None:
    assert message in await refused(url)
    await check_upstream(url, allow_private=True, resolver=resolver)


@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/latest",
        "http://[fd00:ec2::254]",
        "http://0.0.0.0:8000",
        "https://metadata.test",
    ],
)
async def test_never(url: str) -> None:
    assert "is never a provider" in await refused(url, allow_private=True)


async def test_the_lookup_uses_the_urls_port() -> None:
    LOOKED_UP.clear()
    await check_upstream("https://public.test", allow_private=False, resolver=resolver)
    await check_upstream("http://public.test", allow_private=False, resolver=resolver)
    await check_upstream("http://public.test:8443", allow_private=False, resolver=resolver)
    assert LOOKED_UP == [("public.test", 443), ("public.test", 80), ("public.test", 8443)]


async def test_a_name_that_dns_cannot_hold_does_not_break_the_check() -> None:
    # The real lookup raises UnicodeError for it. Config validation refuses it before this.
    await check_upstream("https://api..provider.test", allow_private=False, resolver=resolve)
