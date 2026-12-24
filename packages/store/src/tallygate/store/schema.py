"""Every Postgres table, as the newest migration leaves it.

ADR 0016 explains the shapes. Migrations are the history and this module is the present: a
test checks that the two agree.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Double,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    PrimaryKeyConstraint,
    Table,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, CIDR, INET, JSONB, UUID

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sqlalchemy.sql.base import ReadOnlyColumnCollection
    from sqlalchemy.sql.elements import KeyedColumnElement
    from sqlalchemy.sql.selectable import FromClause

    # SQLAlchemy 2.1 makes these generic, with `Any` as the default.
    type StoreTable = Table[ReadOnlyColumnCollection[str, Column[object]]]
    type Source = FromClause[ReadOnlyColumnCollection[str, KeyedColumnElement[object]]]

metadata = MetaData(
    naming_convention={
        "pk": "pk_%(table_name)s",
        "uq": "uq_%(table_name)s_%(column_0_N_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
        "fk": "fk_%(table_name)s_%(column_0_N_name)s",
        "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    }
)

ORG_COLUMN = "org_id"
"""The column that says which organisation a row belongs to. `organizations` uses `id`."""

ROLES = ("admin", "member", "viewer", "billing")
"""Roles in a team. Organisation admins are a flag on the user, not a role in a team."""
SCOPE_TYPES = ("org", "team", "project", "route", "key")
CAPABILITIES = ("chat", "tools", "vision", "embeddings", "json_schema")
ON_STORE_FAILURE = ("fail_open", "fail_closed")


def _one_of(column: str, values: Iterable[str]) -> str:
    listed = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({listed})"


def _id() -> Column[object]:
    return Column("id", UUID(as_uuid=True), primary_key=True)


def _org() -> Column[object]:
    return Column(ORG_COLUMN, UUID(as_uuid=True), nullable=False)


def _org_reference() -> ForeignKeyConstraint:
    return ForeignKeyConstraint([ORG_COLUMN], ["organizations.id"])


def _reference(column: str, table: str, *, ondelete: str | None = None) -> ForeignKeyConstraint:
    """A reference within one organisation: `(org_id, column)` to `table (org_id, id)`."""
    return ForeignKeyConstraint(
        [ORG_COLUMN, column], [f"{table}.{ORG_COLUMN}", f"{table}.id"], ondelete=ondelete
    )


def _referable() -> UniqueConstraint:
    """What `_reference` points at."""
    return UniqueConstraint(ORG_COLUMN, "id")


def _named() -> tuple[Column[object], UniqueConstraint, CheckConstraint]:
    """A name that is unique in its organisation, as config documents refer to it."""
    return (
        Column("name", Text, nullable=False),
        UniqueConstraint(ORG_COLUMN, "name"),
        CheckConstraint(
            r"name ~ '^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$' AND length(name) <= 63", "name"
        ),
    )


def _changes() -> tuple[Column[object], Column[object], Column[object]]:
    """When a row was made and last changed, and its version for `If-Match`."""
    return (
        Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
        Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
        Column("version", Integer, nullable=False, server_default=text("1")),
    )


def _not_negative(*columns: str) -> CheckConstraint:
    condition = " AND ".join(f"({column} IS NULL OR {column} >= 0)" for column in columns)
    return CheckConstraint(condition, "not_negative")


def _positive(*columns: str) -> CheckConstraint:
    condition = " AND ".join(f"({column} IS NULL OR {column} > 0)" for column in columns)
    return CheckConstraint(condition, "positive")


def _scope() -> tuple[Column[object], Column[object], CheckConstraint]:
    """What a limit, budget or policy applies to. Not a foreign key: it can be one of several
    tables, and for `org` it is the organisation's id."""
    return (
        Column("scope_type", Text, nullable=False),
        Column("scope_id", UUID(as_uuid=True), nullable=False),
        CheckConstraint(_one_of("scope_type", SCOPE_TYPES), "scope_type"),
    )


def _on_store_failure() -> tuple[Column[object], CheckConstraint]:
    return (
        Column("on_store_failure", Text, nullable=False, server_default="fail_open"),
        CheckConstraint(_one_of("on_store_failure", ON_STORE_FAILURE), "on_store_failure"),
    )


_NULLABLE_JSON = JSONB(none_as_null=True)
"""Python's `None` is SQL `NULL` here, not the JSON value `null`."""


def _text_array() -> ARRAY[str]:
    return ARRAY(Text, dimensions=1)


organizations = Table(
    "organizations",
    metadata,
    _id(),
    Column("name", Text, nullable=False),
    Column("slug", Text, nullable=False, unique=True),
    Column("settings", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    # One organisation per installation: the only value allowed here is true, once.
    Column("singleton", Boolean, nullable=False, unique=True, server_default=text("true")),
    CheckConstraint("singleton", "singleton"),
    *_changes(),
)

users = Table(
    "users",
    metadata,
    _id(),
    _org(),
    Column("email", Text, nullable=False, unique=True),
    Column("name", Text, nullable=False),
    Column("password_hash", Text),
    Column("oidc_subject", Text),
    Column("is_org_admin", Boolean, nullable=False, server_default=text("false")),
    Column("disabled_at", DateTime(timezone=True)),
    # Wrong passwords since the last good one.
    *_changes(),
    _org_reference(),
    _referable(),
    # Unique regardless of case, without an index on an expression.
    CheckConstraint("email = lower(email) AND email LIKE '%_@_%'", "email"),
)

teams = Table(
    "teams",
    metadata,
    _id(),
    _org(),
    *_named(),
    Column("display_name", Text),
    Column("labels", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    *_changes(),
    _org_reference(),
    _referable(),
)

memberships = Table(
    "memberships",
    metadata,
    _org(),
    Column("user_id", UUID(as_uuid=True), nullable=False),
    Column("team_id", UUID(as_uuid=True), nullable=False),
    Column("role", Text, nullable=False),
    *_changes(),
    PrimaryKeyConstraint("team_id", "user_id"),
    _reference("user_id", "users", ondelete="CASCADE"),
    _reference("team_id", "teams", ondelete="CASCADE"),
    CheckConstraint(_one_of("role", ROLES), "role"),
)

projects = Table(
    "projects",
    metadata,
    _id(),
    _org(),
    Column("team_id", UUID(as_uuid=True), nullable=False),
    *_named(),
    Column("display_name", Text),
    Column("body_logging", Text, nullable=False, server_default="none"),
    Column("body_log_sample_rate", Double, nullable=False, server_default=text("1")),
    Column("body_log_ttl_days", Integer, nullable=False, server_default=text("30")),
    *_changes(),
    _org_reference(),
    _referable(),
    _reference("team_id", "teams"),
    CheckConstraint(
        _one_of("body_logging", ("none", "metadata", "redacted", "full")), "body_logging"
    ),
    CheckConstraint("body_log_sample_rate BETWEEN 0 AND 1", "body_log_sample_rate"),
    _positive("body_log_ttl_days"),
)

api_keys = Table(
    "api_keys",
    metadata,
    _id(),
    _org(),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("created_by", UUID(as_uuid=True)),
    Column("name", Text, nullable=False),
    # Unique in the whole installation: requests are matched to their key by it.
    Column("prefix", Text, nullable=False, unique=True),
    Column("secret_hmac", LargeBinary, nullable=False),
    Column("scopes", _text_array(), nullable=False, server_default=text("'{}'")),
    Column("allowed_routes", _text_array(), nullable=False, server_default=text("'{}'")),
    Column("ip_allowlist", ARRAY(CIDR, dimensions=1), nullable=False, server_default=text("'{}'")),
    Column("expires_at", DateTime(timezone=True)),
    Column("revoked_at", DateTime(timezone=True)),
    Column("last_used_at", DateTime(timezone=True)),
    Column("rotated_from_id", UUID(as_uuid=True)),
    *_changes(),
    _org_reference(),
    _referable(),
    _reference("project_id", "projects"),
    _reference("created_by", "users", ondelete="SET NULL (created_by)"),
    _reference("rotated_from_id", "api_keys", ondelete="SET NULL (rotated_from_id)"),
    CheckConstraint("prefix ~ '^[A-Za-z0-9]{8}$'", "prefix"),
    CheckConstraint("octet_length(secret_hmac) = 32", "secret_hmac"),
)

admin_tokens = Table(
    "admin_tokens",
    metadata,
    _id(),
    _org(),
    Column("name", Text, nullable=False),
    Column("prefix", Text, nullable=False, unique=True),
    Column("secret_hmac", LargeBinary, nullable=False),
    Column("role", Text, nullable=False),
    Column("team_id", UUID(as_uuid=True)),
    Column("created_by", UUID(as_uuid=True)),
    Column("expires_at", DateTime(timezone=True)),
    Column("revoked_at", DateTime(timezone=True)),
    Column("last_used_at", DateTime(timezone=True)),
    *_changes(),
    _org_reference(),
    _referable(),
    _reference("team_id", "teams", ondelete="CASCADE"),
    _reference("created_by", "users", ondelete="SET NULL (created_by)"),
    CheckConstraint("prefix ~ '^[A-Za-z0-9]{8}$'", "prefix"),
    CheckConstraint("octet_length(secret_hmac) = 32", "secret_hmac"),
    # An organisation admin token belongs to no team. Every other role belongs to one.
    CheckConstraint(
        "(role = 'org_admin' AND team_id IS NULL)"
        f" OR ({_one_of('role', ROLES)} AND team_id IS NOT NULL)",
        "role",
    ),
)

sessions = Table(
    "sessions",
    metadata,
    _id(),
    _org(),
    Column("user_id", UUID(as_uuid=True), nullable=False),
    Column("secret_hmac", LargeBinary, nullable=False),
    Column("csrf_hmac", LargeBinary, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("last_seen_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("ended_at", DateTime(timezone=True)),
    _org_reference(),
    _reference("user_id", "users", ondelete="CASCADE"),
    CheckConstraint(
        "octet_length(secret_hmac) = 32 AND octet_length(csrf_hmac) = 32", "hmac_length"
    ),
)
"""Signed-in people. Only HMACs of the cookie's secret and of the CSRF token are kept."""

sign_in_attempts = Table(
    "sign_in_attempts",
    metadata,
    _org(),
    Column("key_hmac", LargeBinary, nullable=False),
    Column("failures", Integer, nullable=False),
    Column("next_attempt_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint(ORG_COLUMN, "key_hmac"),
    _org_reference(),
    CheckConstraint("octet_length(key_hmac) = 32", "key_length"),
    _not_negative("failures"),
    Index("ix_sign_in_attempts_org_id_updated_at", ORG_COLUMN, "updated_at"),
)
"""Failed sign-ins, counted for an email and address together, and for an address alone
(ADR 0018). Keys are HMACs, so neither emails nor addresses are kept here."""

credentials = Table(
    "credentials",
    metadata,
    _id(),
    _org(),
    *_named(),
    Column("kind", Text, nullable=False, server_default="api_key"),
    # ADR 0017. Never the secret itself.
    Column("ciphertext", LargeBinary, nullable=False),
    Column("wrapped_dek", LargeBinary, nullable=False),
    Column("kek_id", Text, nullable=False),
    Column("rotated_at", DateTime(timezone=True)),
    *_changes(),
    _org_reference(),
    _referable(),
)

providers = Table(
    "providers",
    metadata,
    _id(),
    _org(),
    *_named(),
    Column("type", Text, nullable=False),
    Column("base_url", Text),
    Column("credential_id", UUID(as_uuid=True)),
    Column("settings", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    *_changes(),
    _org_reference(),
    _referable(),
    _reference("credential_id", "credentials"),
    CheckConstraint("type ~ '^[a-z][a-z0-9_]*$'", "type"),
)

_PRICES = (
    "price_input_per_mtok",
    "price_output_per_mtok",
    "price_cached_input_per_mtok",
    "price_cache_write_per_mtok",
    "price_cache_write_long_per_mtok",
    "price_audio_input_per_mtok",
    "price_audio_output_per_mtok",
    "price_per_request",
)

deployments = Table(
    "deployments",
    metadata,
    _id(),
    _org(),
    *_named(),
    Column("provider_id", UUID(as_uuid=True), nullable=False),
    Column("upstream_model", Text, nullable=False),
    Column("capabilities", _text_array(), nullable=False),
    Column("context_window", Integer),
    Column("max_output_tokens", Integer),
    Column("param_support", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    # Micro-dollars per million tokens, and micro-dollars per request: ADRs 0006 and 0015.
    Column("price_input_per_mtok", BigInteger, nullable=False),
    Column("price_output_per_mtok", BigInteger, nullable=False),
    Column("price_cached_input_per_mtok", BigInteger),
    Column("price_cache_write_per_mtok", BigInteger),
    Column("price_cache_write_long_per_mtok", BigInteger),
    Column("price_audio_input_per_mtok", BigInteger),
    Column("price_audio_output_per_mtok", BigInteger),
    Column("price_per_request", BigInteger, nullable=False, server_default=text("0")),
    # The threshold and the prices above it, in micro-dollars, or null.
    Column("price_long_context", _NULLABLE_JSON),
    Column("price_service_tiers", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("tags", _text_array(), nullable=False, server_default=text("'{}'")),
    Column("enabled", Boolean, nullable=False, server_default=text("true")),
    *_changes(),
    _org_reference(),
    _referable(),
    _reference("provider_id", "providers"),
    _not_negative(*_PRICES),
    _positive("context_window", "max_output_tokens"),
    CheckConstraint(
        "cardinality(capabilities) > 0"
        f" AND capabilities <@ ARRAY[{', '.join(map(repr, CAPABILITIES))}]::text[]",
        "capabilities",
    ),
    # Budgets reserve the most an answer can cost, so a chat model needs an output limit.
    CheckConstraint(
        "NOT ('chat' = ANY (capabilities)) OR max_output_tokens IS NOT NULL", "chat_output_limit"
    ),
)

routes = Table(
    "routes",
    metadata,
    _id(),
    _org(),
    *_named(),
    Column("strategy", Text, nullable=False, server_default="priority"),
    Column("retry", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("timeouts", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("cache", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("enabled", Boolean, nullable=False, server_default=text("true")),
    *_changes(),
    _org_reference(),
    _referable(),
    CheckConstraint(_one_of("strategy", ("priority", "weighted")), "strategy"),
)

route_targets = Table(
    "route_targets",
    metadata,
    _org(),
    Column("route_id", UUID(as_uuid=True), nullable=False),
    Column("deployment_id", UUID(as_uuid=True), nullable=False),
    # Where the target is listed. Equal priorities go in this order.
    Column("position", Integer, nullable=False),
    Column("priority", Integer, nullable=False, server_default=text("1")),
    Column("weight", Integer, nullable=False, server_default=text("1")),
    Column("overrides", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    PrimaryKeyConstraint("route_id", "deployment_id"),
    UniqueConstraint("route_id", "position"),
    _reference("route_id", "routes", ondelete="CASCADE"),
    _reference("deployment_id", "deployments"),
    _positive("priority", "weight"),
    _not_negative("position"),
)

policies = Table(
    "policies",
    metadata,
    _id(),
    _org(),
    *_named(),
    Column("plugin", Text, nullable=False),
    Column("config", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("run_order", Integer, nullable=False, server_default=text("100")),
    *_changes(),
    _org_reference(),
    _referable(),
)

policy_bindings = Table(
    "policy_bindings",
    metadata,
    _org(),
    Column("policy_id", UUID(as_uuid=True), nullable=False),
    *_scope(),
    Column("enabled", Boolean, nullable=False, server_default=text("true")),
    PrimaryKeyConstraint("policy_id", "scope_type", "scope_id"),
    _reference("policy_id", "policies", ondelete="CASCADE"),
)

rate_limits = Table(
    "rate_limits",
    metadata,
    _id(),
    _org(),
    *_named(),
    *_scope(),
    Column("route_id", UUID(as_uuid=True)),
    Column("requests_per_minute", Integer),
    Column("input_tokens_per_minute", Integer),
    Column("output_tokens_per_minute", Integer),
    Column("max_concurrent", Integer),
    *_on_store_failure(),
    *_changes(),
    _org_reference(),
    _referable(),
    _reference("route_id", "routes", ondelete="CASCADE"),
    _positive(
        "requests_per_minute",
        "input_tokens_per_minute",
        "output_tokens_per_minute",
        "max_concurrent",
    ),
    CheckConstraint(
        "num_nonnulls(requests_per_minute, input_tokens_per_minute, output_tokens_per_minute,"
        " max_concurrent) > 0",
        "limits_something",
    ),
)

budgets = Table(
    "budgets",
    metadata,
    _id(),
    _org(),
    *_named(),
    *_scope(),
    Column("period", Text, nullable=False),
    Column("limit_micros", BigInteger, nullable=False),
    Column("action", Text, nullable=False, server_default="block"),
    Column(
        "alert_thresholds",
        ARRAY(Integer, dimensions=1),
        nullable=False,
        server_default=text("'{50,80,100}'"),
    ),
    Column("timezone", Text, nullable=False, server_default="UTC"),
    Column("temp_limit_micros", BigInteger),
    Column("temp_until", DateTime(timezone=True)),
    *_on_store_failure(),
    *_changes(),
    _org_reference(),
    _referable(),
    CheckConstraint(_one_of("period", ("day", "week", "month")), "period"),
    CheckConstraint(_one_of("action", ("block", "alert")), "action"),
    _not_negative("limit_micros", "temp_limit_micros"),
    CheckConstraint("(temp_limit_micros IS NULL) = (temp_until IS NULL)", "temporary_limit"),
    CheckConstraint(
        "alert_thresholds <@ ARRAY[" + ", ".join(map(str, range(1, 101))) + "]", "alert_thresholds"
    ),
)

budget_ledger = Table(
    "budget_ledger",
    metadata,
    _org(),
    Column("budget_id", UUID(as_uuid=True), nullable=False),
    Column("period_start", DateTime(timezone=True), nullable=False),
    Column("spent_micros", BigInteger, nullable=False, server_default=text("0")),
    Column("request_count", BigInteger, nullable=False, server_default=text("0")),
    # The last usage event settled. For information only: `settled_batches` is what makes
    # settling safe to repeat.
    Column("settled_through", Text),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint("budget_id", "period_start"),
    _reference("budget_id", "budgets", ondelete="CASCADE"),
    _not_negative("spent_micros", "request_count"),
)

settled_batches = Table(
    "settled_batches",
    metadata,
    _org(),
    Column("batch_id", Text, nullable=False),
    Column("settled_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint(ORG_COLUMN, "batch_id"),
    _org_reference(),
)

alert_sinks = Table(
    "alert_sinks",
    metadata,
    _id(),
    _org(),
    *_named(),
    Column("type", Text, nullable=False),
    # Where the address is, never the address itself.
    Column("config", JSONB, nullable=False),
    *_changes(),
    _org_reference(),
    _referable(),
    CheckConstraint(_one_of("type", ("slack", "webhook", "email")), "type"),
)

alert_events = Table(
    "alert_events",
    metadata,
    _id(),
    _org(),
    Column("budget_id", UUID(as_uuid=True), nullable=False),
    Column("period_start", DateTime(timezone=True), nullable=False),
    Column("threshold", Integer, nullable=False),
    Column("fired_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # An alert fires once per threshold and period.
    UniqueConstraint("budget_id", "period_start", "threshold"),
    _reference("budget_id", "budgets", ondelete="CASCADE"),
    CheckConstraint("threshold BETWEEN 1 AND 100", "threshold"),
)

config_versions = Table(
    "config_versions",
    metadata,
    _org(),
    Column("version", BigInteger, nullable=False),
    Column("snapshot_sha256", LargeBinary, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("created_by", UUID(as_uuid=True)),
    Column("change_summary", Text, nullable=False, server_default=""),
    PrimaryKeyConstraint(ORG_COLUMN, "version"),
    _org_reference(),
    _reference("created_by", "users", ondelete="SET NULL (created_by)"),
    _positive("version"),
    CheckConstraint("octet_length(snapshot_sha256) = 32", "snapshot_sha256"),
)

audit_events = Table(
    "audit_events",
    metadata,
    _id(),
    _org(),
    Column("actor_type", Text, nullable=False),
    Column("actor_id", UUID(as_uuid=True)),
    Column("action", Text, nullable=False),
    Column("target_type", Text, nullable=False),
    Column("target_id", Text),
    Column("before", _NULLABLE_JSON),
    Column("after", _NULLABLE_JSON),
    Column("ip", INET),
    Column("at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # No reference to the actor: the record outlives users and tokens.
    _org_reference(),
    CheckConstraint(_one_of("actor_type", ("user", "admin_token", "system")), "actor_type"),
)

AUDIT_TABLE = audit_events.name
"""Insert-only, enforced by triggers that the first migration creates."""
