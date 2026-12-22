"""Create every table of the first release, and make the audit log insert-only.

Drafted by Alembic from `tallygate.store.schema`, then read and completed by hand: the
triggers below are not something it can draft.

Revision: 0001
Follows: nothing
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "organizations",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column(
            "settings",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("singleton", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.CheckConstraint("singleton", name=op.f("ck_organizations_singleton")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_organizations")),
        sa.UniqueConstraint("singleton", name=op.f("uq_organizations_singleton")),
        sa.UniqueConstraint("slug", name=op.f("uq_organizations_slug")),
    )
    op.create_table(
        "alert_sinks",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("config", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.CheckConstraint(
            "name ~ '^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$' AND length(name) <= 63",
            name=op.f("ck_alert_sinks_name"),
        ),
        sa.CheckConstraint(
            "type IN ('slack', 'webhook', 'email')", name=op.f("ck_alert_sinks_type")
        ),
        sa.ForeignKeyConstraint(
            ["org_id"], ["organizations.id"], name=op.f("fk_alert_sinks_org_id")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_alert_sinks")),
        sa.UniqueConstraint("org_id", "id", name=op.f("uq_alert_sinks_org_id_id")),
        sa.UniqueConstraint("org_id", "name", name=op.f("uq_alert_sinks_org_id_name")),
    )
    op.create_table(
        "audit_events",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("actor_type", sa.Text(), nullable=False),
        sa.Column("actor_id", sa.UUID(), nullable=True),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("target_type", sa.Text(), nullable=False),
        sa.Column("target_id", sa.Text(), nullable=True),
        sa.Column("before", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("after", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("ip", postgresql.INET(), nullable=True),
        sa.Column(
            "at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint(
            "actor_type IN ('user', 'admin_token', 'system')",
            name=op.f("ck_audit_events_actor_type"),
        ),
        sa.ForeignKeyConstraint(
            ["org_id"], ["organizations.id"], name=op.f("fk_audit_events_org_id")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_events")),
    )
    op.create_table(
        "budgets",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("scope_type", sa.Text(), nullable=False),
        sa.Column("scope_id", sa.UUID(), nullable=False),
        sa.Column("period", sa.Text(), nullable=False),
        sa.Column("limit_micros", sa.BigInteger(), nullable=False),
        sa.Column("action", sa.Text(), server_default="block", nullable=False),
        sa.Column(
            "alert_thresholds",
            postgresql.ARRAY(sa.Integer(), dimensions=1),
            server_default=sa.text("'{50,80,100}'"),
            nullable=False,
        ),
        sa.Column("timezone", sa.Text(), server_default="UTC", nullable=False),
        sa.Column("temp_limit_micros", sa.BigInteger(), nullable=True),
        sa.Column("temp_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("on_store_failure", sa.Text(), server_default="fail_open", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.CheckConstraint("action IN ('block', 'alert')", name=op.f("ck_budgets_action")),
        sa.CheckConstraint(
            "name ~ '^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$' AND length(name) <= 63",
            name=op.f("ck_budgets_name"),
        ),
        sa.CheckConstraint(
            "on_store_failure IN ('fail_open', 'fail_closed')",
            name=op.f("ck_budgets_on_store_failure"),
        ),
        sa.CheckConstraint("period IN ('day', 'week', 'month')", name=op.f("ck_budgets_period")),
        sa.CheckConstraint(
            "scope_type IN ('org', 'team', 'project', 'route', 'key')",
            name=op.f("ck_budgets_scope_type"),
        ),
        sa.CheckConstraint(
            "(limit_micros IS NULL OR limit_micros >= 0) AND (temp_limit_micros IS NULL OR temp_limit_micros >= 0)",
            name=op.f("ck_budgets_not_negative"),
        ),
        sa.CheckConstraint(
            "(temp_limit_micros IS NULL) = (temp_until IS NULL)",
            name=op.f("ck_budgets_temporary_limit"),
        ),
        sa.CheckConstraint(
            "alert_thresholds <@ ARRAY[1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36, 37, 38, 39, 40, 41, 42, 43, 44, 45, 46, 47, 48, 49, 50, 51, 52, 53, 54, 55, 56, 57, 58, 59, 60, 61, 62, 63, 64, 65, 66, 67, 68, 69, 70, 71, 72, 73, 74, 75, 76, 77, 78, 79, 80, 81, 82, 83, 84, 85, 86, 87, 88, 89, 90, 91, 92, 93, 94, 95, 96, 97, 98, 99, 100]",
            name=op.f("ck_budgets_alert_thresholds"),
        ),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], name=op.f("fk_budgets_org_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_budgets")),
        sa.UniqueConstraint("org_id", "id", name=op.f("uq_budgets_org_id_id")),
        sa.UniqueConstraint("org_id", "name", name=op.f("uq_budgets_org_id_name")),
    )
    op.create_table(
        "credentials",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), server_default="api_key", nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("wrapped_dek", sa.LargeBinary(), nullable=False),
        sa.Column("kek_id", sa.Text(), nullable=False),
        sa.Column("rotated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.CheckConstraint(
            "name ~ '^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$' AND length(name) <= 63",
            name=op.f("ck_credentials_name"),
        ),
        sa.ForeignKeyConstraint(
            ["org_id"], ["organizations.id"], name=op.f("fk_credentials_org_id")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_credentials")),
        sa.UniqueConstraint("org_id", "id", name=op.f("uq_credentials_org_id_id")),
        sa.UniqueConstraint("org_id", "name", name=op.f("uq_credentials_org_id_name")),
    )
    op.create_table(
        "policies",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("plugin", sa.Text(), nullable=False),
        sa.Column(
            "config",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("run_order", sa.Integer(), server_default=sa.text("100"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.CheckConstraint(
            "name ~ '^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$' AND length(name) <= 63",
            name=op.f("ck_policies_name"),
        ),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], name=op.f("fk_policies_org_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_policies")),
        sa.UniqueConstraint("org_id", "id", name=op.f("uq_policies_org_id_id")),
        sa.UniqueConstraint("org_id", "name", name=op.f("uq_policies_org_id_name")),
    )
    op.create_table(
        "routes",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("strategy", sa.Text(), server_default="priority", nullable=False),
        sa.Column(
            "retry",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "timeouts",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "cache",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.CheckConstraint(
            "name ~ '^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$' AND length(name) <= 63",
            name=op.f("ck_routes_name"),
        ),
        sa.CheckConstraint("strategy IN ('priority', 'weighted')", name=op.f("ck_routes_strategy")),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], name=op.f("fk_routes_org_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_routes")),
        sa.UniqueConstraint("org_id", "id", name=op.f("uq_routes_org_id_id")),
        sa.UniqueConstraint("org_id", "name", name=op.f("uq_routes_org_id_name")),
    )
    op.create_table(
        "settled_batches",
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("batch_id", sa.Text(), nullable=False),
        sa.Column(
            "settled_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["org_id"], ["organizations.id"], name=op.f("fk_settled_batches_org_id")
        ),
        sa.PrimaryKeyConstraint("org_id", "batch_id", name=op.f("pk_settled_batches")),
    )
    op.create_table(
        "teams",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=True),
        sa.Column(
            "labels",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.CheckConstraint(
            "name ~ '^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$' AND length(name) <= 63",
            name=op.f("ck_teams_name"),
        ),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], name=op.f("fk_teams_org_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_teams")),
        sa.UniqueConstraint("org_id", "id", name=op.f("uq_teams_org_id_id")),
        sa.UniqueConstraint("org_id", "name", name=op.f("uq_teams_org_id_name")),
    )
    op.create_table(
        "users",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=True),
        sa.Column("oidc_subject", sa.Text(), nullable=True),
        sa.Column("is_org_admin", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("disabled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.CheckConstraint(
            "email = lower(email) AND email LIKE '%_@_%'", name=op.f("ck_users_email")
        ),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], name=op.f("fk_users_org_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_users")),
        sa.UniqueConstraint("email", name=op.f("uq_users_email")),
        sa.UniqueConstraint("org_id", "id", name=op.f("uq_users_org_id_id")),
    )
    op.create_table(
        "admin_tokens",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("prefix", sa.Text(), nullable=False),
        sa.Column("secret_hmac", sa.LargeBinary(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("team_id", sa.UUID(), nullable=True),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.CheckConstraint(
            "(role = 'org_admin' AND team_id IS NULL) OR (role IN ('admin', 'member', 'viewer', 'billing') AND team_id IS NOT NULL)",
            name=op.f("ck_admin_tokens_role"),
        ),
        sa.CheckConstraint("prefix ~ '^[A-Za-z0-9]{8}$'", name=op.f("ck_admin_tokens_prefix")),
        sa.CheckConstraint(
            "octet_length(secret_hmac) = 32", name=op.f("ck_admin_tokens_secret_hmac")
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "created_by"],
            ["users.org_id", "users.id"],
            name=op.f("fk_admin_tokens_org_id_created_by"),
            ondelete="SET NULL (created_by)",
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "team_id"],
            ["teams.org_id", "teams.id"],
            name=op.f("fk_admin_tokens_org_id_team_id"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["org_id"], ["organizations.id"], name=op.f("fk_admin_tokens_org_id")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_admin_tokens")),
        sa.UniqueConstraint("org_id", "id", name=op.f("uq_admin_tokens_org_id_id")),
        sa.UniqueConstraint("prefix", name=op.f("uq_admin_tokens_prefix")),
    )
    op.create_table(
        "alert_events",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("budget_id", sa.UUID(), nullable=False),
        sa.Column("period_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("threshold", sa.Integer(), nullable=False),
        sa.Column(
            "fired_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint("threshold BETWEEN 1 AND 100", name=op.f("ck_alert_events_threshold")),
        sa.ForeignKeyConstraint(
            ["org_id", "budget_id"],
            ["budgets.org_id", "budgets.id"],
            name=op.f("fk_alert_events_org_id_budget_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_alert_events")),
        sa.UniqueConstraint(
            "budget_id",
            "period_start",
            "threshold",
            name=op.f("uq_alert_events_budget_id_period_start_threshold"),
        ),
    )
    op.create_table(
        "budget_ledger",
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("budget_id", sa.UUID(), nullable=False),
        sa.Column("period_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("spent_micros", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("request_count", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("settled_through", sa.Text(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(spent_micros IS NULL OR spent_micros >= 0) AND (request_count IS NULL OR request_count >= 0)",
            name=op.f("ck_budget_ledger_not_negative"),
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "budget_id"],
            ["budgets.org_id", "budgets.id"],
            name=op.f("fk_budget_ledger_org_id_budget_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("budget_id", "period_start", name=op.f("pk_budget_ledger")),
    )
    op.create_table(
        "config_versions",
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.Column("snapshot_sha256", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("change_summary", sa.Text(), server_default="", nullable=False),
        sa.CheckConstraint(
            "(version IS NULL OR version > 0)", name=op.f("ck_config_versions_positive")
        ),
        sa.CheckConstraint(
            "octet_length(snapshot_sha256) = 32", name=op.f("ck_config_versions_snapshot_sha256")
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "created_by"],
            ["users.org_id", "users.id"],
            name=op.f("fk_config_versions_org_id_created_by"),
            ondelete="SET NULL (created_by)",
        ),
        sa.ForeignKeyConstraint(
            ["org_id"], ["organizations.id"], name=op.f("fk_config_versions_org_id")
        ),
        sa.PrimaryKeyConstraint("org_id", "version", name=op.f("pk_config_versions")),
    )
    op.create_table(
        "memberships",
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("team_id", sa.UUID(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.CheckConstraint(
            "role IN ('admin', 'member', 'viewer', 'billing')", name=op.f("ck_memberships_role")
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "team_id"],
            ["teams.org_id", "teams.id"],
            name=op.f("fk_memberships_org_id_team_id"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "user_id"],
            ["users.org_id", "users.id"],
            name=op.f("fk_memberships_org_id_user_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("team_id", "user_id", name=op.f("pk_memberships")),
    )
    op.create_table(
        "policy_bindings",
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("policy_id", sa.UUID(), nullable=False),
        sa.Column("scope_type", sa.Text(), nullable=False),
        sa.Column("scope_id", sa.UUID(), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.CheckConstraint(
            "scope_type IN ('org', 'team', 'project', 'route', 'key')",
            name=op.f("ck_policy_bindings_scope_type"),
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "policy_id"],
            ["policies.org_id", "policies.id"],
            name=op.f("fk_policy_bindings_org_id_policy_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "policy_id", "scope_type", "scope_id", name=op.f("pk_policy_bindings")
        ),
    )
    op.create_table(
        "projects",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("team_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=True),
        sa.Column("body_logging", sa.Text(), server_default="none", nullable=False),
        sa.Column("body_log_sample_rate", sa.Double(), server_default=sa.text("1"), nullable=False),
        sa.Column("body_log_ttl_days", sa.Integer(), server_default=sa.text("30"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.CheckConstraint(
            "body_logging IN ('none', 'metadata', 'redacted', 'full')",
            name=op.f("ck_projects_body_logging"),
        ),
        sa.CheckConstraint(
            "name ~ '^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$' AND length(name) <= 63",
            name=op.f("ck_projects_name"),
        ),
        sa.CheckConstraint(
            "(body_log_ttl_days IS NULL OR body_log_ttl_days > 0)",
            name=op.f("ck_projects_positive"),
        ),
        sa.CheckConstraint(
            "body_log_sample_rate BETWEEN 0 AND 1", name=op.f("ck_projects_body_log_sample_rate")
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "team_id"],
            ["teams.org_id", "teams.id"],
            name=op.f("fk_projects_org_id_team_id"),
        ),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], name=op.f("fk_projects_org_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_projects")),
        sa.UniqueConstraint("org_id", "id", name=op.f("uq_projects_org_id_id")),
        sa.UniqueConstraint("org_id", "name", name=op.f("uq_projects_org_id_name")),
    )
    op.create_table(
        "providers",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("base_url", sa.Text(), nullable=True),
        sa.Column("credential_id", sa.UUID(), nullable=True),
        sa.Column(
            "settings",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.CheckConstraint(
            "name ~ '^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$' AND length(name) <= 63",
            name=op.f("ck_providers_name"),
        ),
        sa.CheckConstraint("type ~ '^[a-z][a-z0-9_]*$'", name=op.f("ck_providers_type")),
        sa.ForeignKeyConstraint(
            ["org_id", "credential_id"],
            ["credentials.org_id", "credentials.id"],
            name=op.f("fk_providers_org_id_credential_id"),
        ),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], name=op.f("fk_providers_org_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_providers")),
        sa.UniqueConstraint("org_id", "id", name=op.f("uq_providers_org_id_id")),
        sa.UniqueConstraint("org_id", "name", name=op.f("uq_providers_org_id_name")),
    )
    op.create_table(
        "rate_limits",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("scope_type", sa.Text(), nullable=False),
        sa.Column("scope_id", sa.UUID(), nullable=False),
        sa.Column("route_id", sa.UUID(), nullable=True),
        sa.Column("requests_per_minute", sa.Integer(), nullable=True),
        sa.Column("input_tokens_per_minute", sa.Integer(), nullable=True),
        sa.Column("output_tokens_per_minute", sa.Integer(), nullable=True),
        sa.Column("max_concurrent", sa.Integer(), nullable=True),
        sa.Column("on_store_failure", sa.Text(), server_default="fail_open", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.CheckConstraint(
            "name ~ '^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$' AND length(name) <= 63",
            name=op.f("ck_rate_limits_name"),
        ),
        sa.CheckConstraint(
            "on_store_failure IN ('fail_open', 'fail_closed')",
            name=op.f("ck_rate_limits_on_store_failure"),
        ),
        sa.CheckConstraint(
            "scope_type IN ('org', 'team', 'project', 'route', 'key')",
            name=op.f("ck_rate_limits_scope_type"),
        ),
        sa.CheckConstraint(
            "(requests_per_minute IS NULL OR requests_per_minute > 0) AND (input_tokens_per_minute IS NULL OR input_tokens_per_minute > 0) AND (output_tokens_per_minute IS NULL OR output_tokens_per_minute > 0) AND (max_concurrent IS NULL OR max_concurrent > 0)",
            name=op.f("ck_rate_limits_positive"),
        ),
        sa.CheckConstraint(
            "num_nonnulls(requests_per_minute, input_tokens_per_minute, output_tokens_per_minute, max_concurrent) > 0",
            name=op.f("ck_rate_limits_limits_something"),
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "route_id"],
            ["routes.org_id", "routes.id"],
            name=op.f("fk_rate_limits_org_id_route_id"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["org_id"], ["organizations.id"], name=op.f("fk_rate_limits_org_id")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_rate_limits")),
        sa.UniqueConstraint("org_id", "id", name=op.f("uq_rate_limits_org_id_id")),
        sa.UniqueConstraint("org_id", "name", name=op.f("uq_rate_limits_org_id_name")),
    )
    op.create_table(
        "api_keys",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("prefix", sa.Text(), nullable=False),
        sa.Column("secret_hmac", sa.LargeBinary(), nullable=False),
        sa.Column(
            "scopes",
            postgresql.ARRAY(sa.Text(), dimensions=1),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column(
            "allowed_routes",
            postgresql.ARRAY(sa.Text(), dimensions=1),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column(
            "ip_allowlist",
            postgresql.ARRAY(postgresql.CIDR(), dimensions=1),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rotated_from_id", sa.UUID(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.CheckConstraint("prefix ~ '^[A-Za-z0-9]{8}$'", name=op.f("ck_api_keys_prefix")),
        sa.CheckConstraint("octet_length(secret_hmac) = 32", name=op.f("ck_api_keys_secret_hmac")),
        sa.ForeignKeyConstraint(
            ["org_id", "created_by"],
            ["users.org_id", "users.id"],
            name=op.f("fk_api_keys_org_id_created_by"),
            ondelete="SET NULL (created_by)",
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "project_id"],
            ["projects.org_id", "projects.id"],
            name=op.f("fk_api_keys_org_id_project_id"),
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "rotated_from_id"],
            ["api_keys.org_id", "api_keys.id"],
            name=op.f("fk_api_keys_org_id_rotated_from_id"),
            ondelete="SET NULL (rotated_from_id)",
        ),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"], name=op.f("fk_api_keys_org_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_api_keys")),
        sa.UniqueConstraint("org_id", "id", name=op.f("uq_api_keys_org_id_id")),
        sa.UniqueConstraint("prefix", name=op.f("uq_api_keys_prefix")),
    )
    op.create_table(
        "deployments",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("provider_id", sa.UUID(), nullable=False),
        sa.Column("upstream_model", sa.Text(), nullable=False),
        sa.Column("capabilities", postgresql.ARRAY(sa.Text(), dimensions=1), nullable=False),
        sa.Column("context_window", sa.Integer(), nullable=True),
        sa.Column("max_output_tokens", sa.Integer(), nullable=True),
        sa.Column(
            "param_support",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("price_input_per_mtok", sa.BigInteger(), nullable=False),
        sa.Column("price_output_per_mtok", sa.BigInteger(), nullable=False),
        sa.Column("price_cached_input_per_mtok", sa.BigInteger(), nullable=True),
        sa.Column("price_cache_write_per_mtok", sa.BigInteger(), nullable=True),
        sa.Column("price_cache_write_long_per_mtok", sa.BigInteger(), nullable=True),
        sa.Column("price_audio_input_per_mtok", sa.BigInteger(), nullable=True),
        sa.Column("price_audio_output_per_mtok", sa.BigInteger(), nullable=True),
        sa.Column(
            "price_per_request", sa.BigInteger(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("price_long_context", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "price_service_tiers",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "tags",
            postgresql.ARRAY(sa.Text(), dimensions=1),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.CheckConstraint(
            "NOT ('chat' = ANY (capabilities)) OR max_output_tokens IS NOT NULL",
            name=op.f("ck_deployments_chat_output_limit"),
        ),
        sa.CheckConstraint(
            "cardinality(capabilities) > 0 AND capabilities <@ ARRAY['chat', 'tools', 'vision', 'embeddings', 'json_schema']::text[]",
            name=op.f("ck_deployments_capabilities"),
        ),
        sa.CheckConstraint(
            "name ~ '^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$' AND length(name) <= 63",
            name=op.f("ck_deployments_name"),
        ),
        sa.CheckConstraint(
            "(context_window IS NULL OR context_window > 0) AND (max_output_tokens IS NULL OR max_output_tokens > 0)",
            name=op.f("ck_deployments_positive"),
        ),
        sa.CheckConstraint(
            "(price_input_per_mtok IS NULL OR price_input_per_mtok >= 0) AND (price_output_per_mtok IS NULL OR price_output_per_mtok >= 0) AND (price_cached_input_per_mtok IS NULL OR price_cached_input_per_mtok >= 0) AND (price_cache_write_per_mtok IS NULL OR price_cache_write_per_mtok >= 0) AND (price_cache_write_long_per_mtok IS NULL OR price_cache_write_long_per_mtok >= 0) AND (price_audio_input_per_mtok IS NULL OR price_audio_input_per_mtok >= 0) AND (price_audio_output_per_mtok IS NULL OR price_audio_output_per_mtok >= 0) AND (price_per_request IS NULL OR price_per_request >= 0)",
            name=op.f("ck_deployments_not_negative"),
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "provider_id"],
            ["providers.org_id", "providers.id"],
            name=op.f("fk_deployments_org_id_provider_id"),
        ),
        sa.ForeignKeyConstraint(
            ["org_id"], ["organizations.id"], name=op.f("fk_deployments_org_id")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_deployments")),
        sa.UniqueConstraint("org_id", "id", name=op.f("uq_deployments_org_id_id")),
        sa.UniqueConstraint("org_id", "name", name=op.f("uq_deployments_org_id_name")),
    )
    op.create_table(
        "route_targets",
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("route_id", sa.UUID(), nullable=False),
        sa.Column("deployment_id", sa.UUID(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("priority", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("weight", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column(
            "overrides",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(position IS NULL OR position >= 0)", name=op.f("ck_route_targets_not_negative")
        ),
        sa.CheckConstraint(
            "(priority IS NULL OR priority > 0) AND (weight IS NULL OR weight > 0)",
            name=op.f("ck_route_targets_positive"),
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "deployment_id"],
            ["deployments.org_id", "deployments.id"],
            name=op.f("fk_route_targets_org_id_deployment_id"),
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "route_id"],
            ["routes.org_id", "routes.id"],
            name=op.f("fk_route_targets_org_id_route_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("route_id", "deployment_id", name=op.f("pk_route_targets")),
        sa.UniqueConstraint(
            "route_id", "position", name=op.f("uq_route_targets_route_id_position")
        ),
    )
    # ADR 0016: no row of the audit log can be changed or removed, not even all at once.
    op.execute(
        """
        CREATE FUNCTION audit_events_insert_only() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'audit_events is insert-only' USING ERRCODE = 'insufficient_privilege';
        END
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER audit_events_no_update_or_delete BEFORE UPDATE OR DELETE ON audit_events"
        " FOR EACH ROW EXECUTE FUNCTION audit_events_insert_only()"
    )
    op.execute(
        "CREATE TRIGGER audit_events_no_truncate BEFORE TRUNCATE ON audit_events"
        " FOR EACH STATEMENT EXECUTE FUNCTION audit_events_insert_only()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER audit_events_no_truncate ON audit_events")
    op.execute("DROP TRIGGER audit_events_no_update_or_delete ON audit_events")
    op.execute("DROP FUNCTION audit_events_insert_only()")
    op.drop_table("route_targets")
    op.drop_table("deployments")
    op.drop_table("api_keys")
    op.drop_table("rate_limits")
    op.drop_table("providers")
    op.drop_table("projects")
    op.drop_table("policy_bindings")
    op.drop_table("memberships")
    op.drop_table("config_versions")
    op.drop_table("budget_ledger")
    op.drop_table("alert_events")
    op.drop_table("admin_tokens")
    op.drop_table("users")
    op.drop_table("teams")
    op.drop_table("settled_batches")
    op.drop_table("routes")
    op.drop_table("policies")
    op.drop_table("credentials")
    op.drop_table("budgets")
    op.drop_table("audit_events")
    op.drop_table("alert_sinks")
    op.drop_table("organizations")
