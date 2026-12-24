# 0016: The store, and how it keeps organisations apart

Status: accepted, 2026-12-22

## Context

Postgres holds every tenant's configuration, keys, credentials and audit log. A query that forgets which organisation it serves would show one tenant's keys to another, or let a change land in the wrong place. Code review alone does not catch a missing filter reliably.

The control plane is also the only writer, and its tables are shaped once, in the first migration. Mistakes there are cheap to fix now and expensive later.

## Decision

### One organisation per installation, for now

- An installation has exactly one organisation, enforced by a unique index on a constant. Email addresses are unique across the installation, regardless of case.
- Every table except `organizations` still has an `org_id`, and every query still filters on it. That keeps more organisations possible later without a rewrite, and it is what the guard below checks.

### Shapes and types

- Ids are UUIDv7 made by the application, so an id exists before its row does. The credential encryption in [ADR 0017](0017-credential-encryption.md) needs that.
- Money is `BIGINT` micro-dollars, and prices are `BIGINT` micro-dollars per million tokens, as in [ADR 0006](0006-money-and-rounding.md). A check constraint keeps them from being negative.
- Values from a fixed list are `text` with a check constraint, not Postgres enum types. Changing such a list is then one statement, and a migration can be undone without leftover types.
- Every reference between tables includes `org_id`: a project refers to `(org_id, team_id)`, and each parent table is unique on `(org_id, id)`. The database itself cannot hold a reference from one organisation to another.
- Tables that the admin API changes have a `version` that goes up with each change, for `If-Match`.

### Migrations

- Alembic migrations ship inside the `tallygate-store` package. Alembic may draft one from the table definitions, but each is read and completed by hand: triggers, for one, are beyond what it can draft. A test compares the database after all migrations with the table definitions in the code, so they cannot drift apart. Alembic does not compare check constraints, so tests insert rows that break them.
- Every migration must run up, down and up again.

### The organisation guard

- All access goes through repositories bound to one organisation. Before any statement reaches Postgres, a hook on the engine checks it:
  - A `SELECT`, `UPDATE` or `DELETE` that reads an organisation's table must have `org_id = <this organisation>` as one of the conditions joined by `AND` at the top of its `WHERE` clause. A condition inside an `OR` does not count.
  - An `INSERT` must set `org_id` to this organisation in every row.
  - An `UPDATE` cannot change `org_id`.
  - Plain SQL text is refused.
- The hook runs in production, not only in tests. Checking a statement costs microseconds, and the control plane is not on the request path.
- A few lookups run before anyone knows the organisation: the installation's one organisation, signing in by email, finding a gateway key or admin token by its public prefix, and finding a session by its id ([ADR 0018](0018-admin-authentication.md)). These are named exceptions in one list. A test fails if the list changes or if a name is used by more than one function.
- The test suite records every statement the repositories send. For each one it removes the organisation filter and checks that the guard then refuses the statement. Another test fails if a public repository method is never called, so that "every statement" means every statement the code can send.

### The audit log

`audit_events` is insert-only: triggers refuse `UPDATE` and `DELETE` on rows, and `TRUNCATE` on the table. A role that owns the table can still drop the triggers, so in production the services should connect as a role that does not own the tables.

## Consequences

- A repository method that forgets its filter fails the first time it runs, in any test that calls it.
- Queries that need several organisations at once, such as an operator's report across tenants, are not possible without a new named exception. That is intended.
- Composite foreign keys make every child table a little wider and every join name `org_id` twice.
- Row-level security in Postgres would be a second line of defence. It is not used yet, because with one organisation per installation it would add a session setting to every connection without protecting anything the guard does not.
