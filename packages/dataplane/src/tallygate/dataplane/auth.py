"""Gateway keys, checked against the snapshot's key index (ADR 0021).

The key is checked before the body is read, so that a caller without one costs little.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Literal

from tallygate.config import tokens
from tallygate.core.addresses import client_address
from tallygate.core.errors import AuthenticationError, PermissionDeniedError

if TYPE_CHECKING:
    from collections.abc import Sequence

    from starlette.requests import Request

    from tallygate.config.snapshot import SnapshotKey
    from tallygate.core.addresses import Network
    from tallygate.core.clock import Clock
    from tallygate.dataplane.runtime import Runtime

type Use = Literal["chat", "embeddings", "models:read"]

_NOBODY: Final = bytes(32)
"""Checked against when the prefix is unknown, so that an unknown key costs the same."""
_WRONG = "Incorrect API key provided. Send a gateway key as `Authorization: Bearer tg-live-...`."


@dataclass(frozen=True)
class Authenticator:
    pepper: tokens.Pepper = field(repr=False)
    trusted_proxies: Sequence[Network]
    clock: Clock

    def check(self, runtime: Runtime, request: Request, use: Use) -> SnapshotKey | None:
        """The caller's key, if it may do this. `None` when the runtime needs no keys."""
        if not runtime.authenticated:
            return None
        scheme, _, text = request.headers.get("authorization", "").partition(" ")
        found = tokens.parse("gateway key", text.strip()) if scheme.lower() == "bearer" else None
        key = None if found is None else runtime.keys.get(found[0])
        stored = _NOBODY if key is None else bytes.fromhex(key.secret_hmac)
        matches = self.pepper.matches("gateway key", "" if found is None else found[1], stored)
        if key is None or not matches:
            raise AuthenticationError(_WRONG)
        if key.expires_at is not None and key.expires_at <= self.clock.now():
            raise AuthenticationError("The API key has expired.")
        if use not in key.scopes:
            raise PermissionDeniedError(f"This key does not allow {use}.")
        if key.ip_allowlist:
            peer = None if request.client is None else request.client.host
            forwarded = request.headers.getlist("x-forwarded-for")
            address = client_address(peer, forwarded, self.trusted_proxies)
            if address is None or not any(
                address.version == network.version and address in network
                for network in key.ip_allowlist
            ):
                raise PermissionDeniedError("This key may not be used from this address.")
        return key


def may_use(key: SnapshotKey | None, alias: str) -> bool:
    return key is None or not key.allowed_routes or alias in key.allowed_routes


def check_route(key: SnapshotKey | None, alias: str) -> None:
    if not may_use(key, alias):
        raise PermissionDeniedError(f"This key may not use the model '{alias[:100]}'.")
