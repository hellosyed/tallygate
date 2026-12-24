# 0019: Roles in the admin API, and what is recorded

Status: accepted, 2026-12-24

## Context

Several teams share one gateway. A team admin should be able to run their team without asking the organisation's admins, and must not be able to see or change another team's keys. A missing check on one endpoint is enough to break that, and new endpoints are added often.

## Decision

### Who can do what

A person is an organisation admin, or has one role in each team they belong to. An admin token has the same: the organisation admin role, or one role in one team.

| Role | Can |
| --- | --- |
| Organisation admin | Everything |
| Team admin | Manage the team and its members, its projects, the gateway keys in them, and the rate limits and budgets of the team, its projects and its keys |
| Member | Read the team and its projects. Create, rotate and revoke gateway keys in the team's projects |
| Viewer | Read the team, its projects and its gateway keys, without secrets |
| Billing | Read the team and its budgets |

- Everybody who is signed in can read the model catalogue: providers, deployments and routes. A gateway key lists the routes it may use, so whoever creates one needs to see them.
- Credentials, admin tokens, the list of users, the organisation's settings and the audit log are for organisation admins only. Anyone can read their own user through `GET /auth/me`.
- A team's limits and budgets cannot yet be kept within the organisation's. That check comes with budget enforcement.

### Scopes

A rate limit, budget or policy binding applies to a scope: the organisation, a team, a project, a gateway key or a route. Its owner is the team whose roles decide who manages it:

| Scope | Owner |
| --- | --- |
| A team | The team |
| A project | The project's team |
| A key | The team of the key's project |
| The organisation, or a route | No team: organisation admins only |

- Changing a limit or budget to another scope needs the right role for both the old and the new one.
- A scope is not a foreign key, because it can point at one of several tables. So a team, project or route that something applies to cannot be deleted: the answer is `409`, and the limit, budget or binding has to go first. Keys are revoked, never deleted.
- Someone who is not an organisation admin gets the same `404` for a name that does not exist as for one in a team they cannot see.
- Rotation makes a new key with a new id. So that rotating a key does not lift its limits, a limit or budget on a key also applies to the keys rotated from it, through `rotatedFromId`. The data plane does not load keys from the store yet. When it does, it must follow this.

### How it is enforced

- Every endpoint declares one rule: what it does (`read` or `write`) to which kind of resource, and how to find the team that owns it.
- The roles above are one table in the code, which the docs show. The table and the rules are kept apart, so that the tests can check one against the other.
- The tests list every endpoint from the application itself. An endpoint without a rule fails them. Then every endpoint is called as every role, and as an admin token of every role, once in the resource's own team and once from another team, and each answer is checked against the table.
- A resource in another team answers `404`, as if it did not exist. A resource the caller can see but not change answers `403`.

### What is recorded

Every change writes one audit event in the same transaction as the change: who, what, which resource, and the resource before and after, as the API shows it. The API never shows secrets, so neither does the audit log. A test fails if an endpoint that changes something writes no event, or more than one.

## Consequences

- Adding an endpoint means choosing its rule. Forgetting is caught by a test, not by review.
- The roles are fixed in code. Custom roles would replace the table with data later.
- A team admin can create keys with any route the organisation has, because routes are not owned by teams.
