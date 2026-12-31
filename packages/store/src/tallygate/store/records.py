"""One record type per table that the control plane reads and writes.

A record has every column of its table except `org_id`, which comes from the repository that
reads or writes it. Columns that the database fills in, such as `version`, are `None` in a
record that is about to be added. A test checks that each record matches its table.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime  # noqa: TC003 # Dataclass fields are read at runtime.
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network
from typing import TYPE_CHECKING, Self
from uuid import UUID

from tallygate.store.schema import ORG_COLUMN

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sqlalchemy import RowMapping

type Json = dict[str, object]
"""A JSON object, as Postgres keeps it in a `jsonb` column."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Record:
    """A row of the store, without its organisation."""

    @classmethod
    def from_row(cls, row: RowMapping | Mapping[str, object]) -> Self:
        """A record from a row, or from a mapping of its column names to values."""
        values = dict(row)
        values.pop(ORG_COLUMN, None)
        return cls(**values)


def org_of(row: RowMapping) -> UUID:
    org = row[ORG_COLUMN]
    if not isinstance(org, UUID):
        raise TypeError(f"{ORG_COLUMN} is not a UUID")
    return org


@dataclass(frozen=True, slots=True, kw_only=True)
class Changes(Record):
    """What every editable row has. The database fills these in."""

    created_at: datetime | None = None
    updated_at: datetime | None = None
    version: int | None = None
    """Goes up by one with every change, for `If-Match`."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Organization(Changes):
    id: UUID
    name: str
    slug: str
    settings: Json = field(default_factory=dict[str, object])
    singleton: bool = True


@dataclass(frozen=True, slots=True, kw_only=True)
class User(Changes):
    id: UUID
    email: str
    """In lower case: addresses are unique regardless of case."""
    name: str
    password_hash: str | None = None
    oidc_subject: str | None = None
    is_org_admin: bool = False
    disabled_at: datetime | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class Team(Changes):
    id: UUID
    name: str
    display_name: str | None = None
    labels: Json = field(default_factory=dict[str, object])


@dataclass(frozen=True, slots=True, kw_only=True)
class Membership(Changes):
    team_id: UUID
    user_id: UUID
    role: str


@dataclass(frozen=True, slots=True, kw_only=True)
class Project(Changes):
    id: UUID
    team_id: UUID
    name: str
    display_name: str | None = None
    body_logging: str = "none"
    body_log_sample_rate: float = 1.0
    body_log_ttl_days: int = 30


@dataclass(frozen=True, slots=True, kw_only=True)
class ApiKey(Changes):
    id: UUID
    project_id: UUID
    name: str
    prefix: str
    secret_hmac: bytes
    """Never the secret: an HMAC of it, keyed with a pepper that is not in the database."""
    created_by: UUID | None = None
    scopes: list[str] = field(default_factory=list[str])
    allowed_routes: list[str] = field(default_factory=list[str])
    ip_allowlist: list[IPv4Network | IPv6Network] = field(
        default_factory=list[IPv4Network | IPv6Network]
    )
    expires_at: datetime | None = None
    revoked_at: datetime | None = None
    last_used_at: datetime | None = None
    rotated_from_id: UUID | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class AdminToken(Changes):
    id: UUID
    name: str
    prefix: str
    secret_hmac: bytes
    role: str
    team_id: UUID | None = None
    created_by: UUID | None = None
    expires_at: datetime | None = None
    revoked_at: datetime | None = None
    last_used_at: datetime | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class Session(Record):
    """A person signed in. The cookie holds the id and a secret; only HMACs are kept."""

    id: UUID
    user_id: UUID
    secret_hmac: bytes
    csrf_hmac: bytes
    expires_at: datetime
    created_at: datetime | None = None
    last_seen_at: datetime | None = None
    ended_at: datetime | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class Credential(Changes):
    id: UUID
    name: str
    ciphertext: bytes
    wrapped_dek: bytes
    kek_id: str
    kind: str = "api_key"
    rotated_at: datetime | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class Provider(Changes):
    id: UUID
    name: str
    type: str
    base_url: str | None = None
    credential_id: UUID | None = None
    settings: Json = field(default_factory=dict[str, object])


@dataclass(frozen=True, slots=True, kw_only=True)
class Deployment(Changes):
    """Prices are integer micro-dollars per million tokens, as in `tallygate.core.money`."""

    id: UUID
    name: str
    provider_id: UUID
    upstream_model: str
    capabilities: list[str]
    price_input_per_mtok: int
    price_output_per_mtok: int
    context_window: int | None = None
    max_output_tokens: int | None = None
    param_support: Json = field(default_factory=dict[str, object])
    price_cached_input_per_mtok: int | None = None
    price_cache_write_per_mtok: int | None = None
    price_cache_write_long_per_mtok: int | None = None
    price_audio_input_per_mtok: int | None = None
    price_audio_output_per_mtok: int | None = None
    price_per_request: int = 0
    price_long_context: Json | None = None
    price_service_tiers: Json = field(default_factory=dict[str, object])
    tags: list[str] = field(default_factory=list[str])
    enabled: bool = True


@dataclass(frozen=True, slots=True, kw_only=True)
class Route(Changes):
    id: UUID
    name: str
    strategy: str = "priority"
    retry: Json = field(default_factory=dict[str, object])
    timeouts: Json = field(default_factory=dict[str, object])
    cache: Json = field(default_factory=dict[str, object])
    enabled: bool = True


@dataclass(frozen=True, slots=True, kw_only=True)
class RouteTarget(Record):
    route_id: UUID
    deployment_id: UUID
    position: int
    priority: int = 1
    weight: int = 1
    overrides: Json = field(default_factory=dict[str, object])


@dataclass(frozen=True, slots=True, kw_only=True)
class Policy(Changes):
    id: UUID
    name: str
    plugin: str
    config: Json = field(default_factory=dict[str, object])
    run_order: int = 100


@dataclass(frozen=True, slots=True, kw_only=True)
class PolicyBinding(Record):
    policy_id: UUID
    scope_type: str
    scope_id: UUID
    enabled: bool = True


@dataclass(frozen=True, slots=True, kw_only=True)
class RateLimit(Changes):
    id: UUID
    name: str
    scope_type: str
    scope_id: UUID
    route_id: UUID | None = None
    requests_per_minute: int | None = None
    input_tokens_per_minute: int | None = None
    output_tokens_per_minute: int | None = None
    max_concurrent: int | None = None
    on_store_failure: str = "fail_open"


@dataclass(frozen=True, slots=True, kw_only=True)
class Budget(Changes):
    id: UUID
    name: str
    scope_type: str
    scope_id: UUID
    period: str
    limit_micros: int
    action: str = "block"
    alert_thresholds: list[int] = field(default_factory=lambda: [50, 80, 100])
    timezone: str = "UTC"
    temp_limit_micros: int | None = None
    temp_until: datetime | None = None
    on_store_failure: str = "fail_open"


@dataclass(frozen=True, slots=True, kw_only=True)
class SettledBudget:
    """What a budget has spent in one period, from usage that is settled."""

    budget_id: UUID
    period_start: datetime
    spent_micros: int


@dataclass(frozen=True, slots=True, kw_only=True)
class AuditEvent(Record):
    id: UUID
    actor_type: str
    action: str
    target_type: str
    actor_id: UUID | None = None
    target_id: str | None = None
    before: Json | None = None
    after: Json | None = None
    ip: IPv4Address | IPv6Address | None = None
    at: datetime | None = None
