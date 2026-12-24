"""Who may do what (ADR 0019).

`ROLES` says what each team role allows. Each endpoint declares one rule, as a dependency: an
`Allow`, `Anyone` or `Myself`. The tests list every endpoint from the app and fail when one has
no rule, then call each as every role and compare the answers with `ROLES`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from typing import Final, Literal, get_args
from uuid import UUID

from fastapi import Request, params
from pydantic import JsonValue

from tallygate.controlplane import audit
from tallygate.controlplane.context import Caller, Connection, Principal, ServicesDep
from tallygate.controlplane.errors import ApiError, forbidden, not_found
from tallygate.store.repositories import OrgScope

type Action = Literal["read", "write"]
type Kind = Literal[
    "org",
    "users",
    "teams",
    "members",
    "projects",
    "keys",
    "admin_tokens",
    "credentials",
    "providers",
    "deployments",
    "routes",
    "policies",
    "rate_limits",
    "budgets",
    "audit",
]
KINDS: Final[tuple[Kind, ...]] = get_args(Kind.__value__)

TEAM_KINDS: Final[frozenset[Kind]] = frozenset(
    {"teams", "members", "projects", "keys", "rate_limits", "budgets"}
)
"""Kinds that a team owns. Rate limits and budgets belong to a team when their scope is the team,
one of its projects or one of its keys; otherwise to the organisation."""
FILE_KINDS: Final[frozenset[Kind]] = frozenset(
    {
        "teams",
        "projects",
        "credentials",
        "providers",
        "deployments",
        "routes",
        "policies",
        "rate_limits",
        "budgets",
    }
)
"""Kinds that the config files hold in file mode (ADR 0022). The admin API only reads them then."""
CATALOGUE: Final[frozenset[Kind]] = frozenset({"providers", "deployments", "routes"})
"""What everyone signed in can read, to choose the routes a gateway key may use."""


def _read(*kinds: Kind) -> frozenset[tuple[Action, Kind]]:
    return frozenset(("read", kind) for kind in kinds)


def _manage(*kinds: Kind) -> frozenset[tuple[Action, Kind]]:
    return _read(*kinds) | frozenset(("write", kind) for kind in kinds)


ROLES: Final[Mapping[str, frozenset[tuple[Action, Kind]]]] = {
    "admin": _manage("teams", "members", "projects", "keys", "rate_limits", "budgets"),
    "member": _read("teams", "members", "projects") | _manage("keys"),
    "viewer": _read("teams", "members", "projects", "keys"),
    "billing": _read("teams", "budgets"),
}
"""What each role in a team allows on that team's resources. Organisation admins may do
everything; creating and deleting teams, and everything the organisation owns, is theirs only."""


def allowed(caller: Principal, action: Action, kind: Kind, team: UUID | None) -> bool | None:
    """`True` or `False`, or `None` when the resource is in a team the caller cannot see."""
    if caller.org_admin or (action == "read" and kind in CATALOGUE):
        return True
    if team is None or kind not in TEAM_KINDS:
        return False
    role = caller.role_in(team)
    if role is None:
        return None
    return (action, kind) in ROLES[role]


@dataclass
class Access:
    """What a handler may do, and the audit log of its request."""

    caller: Principal
    action: Action
    kind: Kind
    scope: OrgScope
    log: audit.Audit
    checked: bool = False
    events: int = field(default=0)
    from_files: bool = False
    """In file mode, for a kind the files hold: the caller may read it, and change it nowhere."""

    def check(self, team: UUID | None) -> None:
        """Raise 404 for a team the caller cannot see, and 403 for an action not allowed.

        `team` is the team that owns the resource, or `None` for the organisation.
        """
        self.checked = True
        verdict = allowed(self.caller, self.action, self.kind, team)
        if verdict is None:
            raise not_found()
        if not verdict:
            raise forbidden()
        if self.from_files and self.action == "write":
            raise ApiError(
                409,
                "managed_by_files",
                f"{self.kind.replace('_', ' ')} are set in the config files here, so change them"
                " there",
            )

    def visible_teams(self) -> frozenset[UUID] | None:
        """For a list: the teams whose resources the caller may see, or `None` for all."""
        self.checked = True
        if allowed(self.caller, self.action, self.kind, None):
            return None
        return frozenset(
            team for team in self.caller.teams if allowed(self.caller, self.action, self.kind, team)
        )

    async def record(
        self,
        action: str,
        target: audit.Target,
        *,
        before: dict[str, JsonValue] | None = None,
        after: dict[str, JsonValue] | None = None,
    ) -> None:
        self.events += 1
        await self.log.record(
            audit.actor_of(self.caller), action, target, before=before, after=after
        )


@dataclass(frozen=True)
class Allow:
    """The rule of an endpoint: `action` on resources of `kind`.

    For a kind the organisation owns, the check happens here. For a kind teams own, the handler
    calls `Access.check` with the owning team, or `Access.visible_teams` for a list; a request
    that does neither fails, so a forgotten check cannot pass silently.
    """

    action: Action
    kind: Kind

    async def __call__(
        self, caller: Caller, request: Request, opened: Connection, found: ServicesDep
    ) -> AsyncIterator[Access]:
        scope = OrgScope(opened, caller.org)
        access = Access(
            caller,
            self.action,
            self.kind,
            scope,
            audit.Audit.of(scope, found.ids, request),
            from_files=found.settings.config_dir is not None and self.kind in FILE_KINDS,
        )
        if self.kind not in TEAM_KINDS:
            access.check(None)
        yield access
        if not access.checked:
            raise RuntimeError(f"a handler for {self.kind} never checked the caller's team")
        if self.action == "write" and access.events != 1:
            raise RuntimeError(f"a change to {self.kind} wrote {access.events} audit events")


@dataclass(frozen=True)
class Anyone:
    """The rule of an endpoint that needs nobody signed in: signing in itself."""

    def __call__(self) -> None:
        return None


@dataclass(frozen=True)
class Myself:
    """The rule of an endpoint about the caller: anyone signed in."""

    def __call__(self, caller: Caller) -> Principal:
        return caller


type Rule = Allow | Anyone | Myself


def allow(action: Action, kind: Kind) -> params.Depends:
    """Use as `access: Annotated[Access, allow("write", "teams")]`.

    The check after the handler has to run before the answer is sent, hence the scope.
    """
    return params.Depends(Allow(action, kind), scope="function")
