"""`tallygate fake-provider`"""

from __future__ import annotations

import uvicorn

from tallygate.testing.fake_provider.app import FakeProvider


def fake_provider(host: str = "127.0.0.1", port: int = 9090) -> None:
    """Run a provider that costs nothing and fails on request, for tests and demos."""
    uvicorn.run(FakeProvider(), host=host, port=port, access_log=False)
