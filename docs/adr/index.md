# Decisions

Each record covers one decision: the situation, what was chosen, and what it costs. Records are not rewritten when a decision changes. A new one replaces them.

| Record | Decision |
| --- | --- |
| [0001](0001-architecture.md) | Three processes, with no relational database on the request path |
| [0002](0002-package-graph.md) | A strict package graph, with commands found through entry points |
| [0003](0003-upstream-http-client.md) | `httpx2` for upstream calls, behind an interface |
| [0004](0004-python-and-base-image.md) | Python 3.12 or later, shipped on Debian 13 distroless |
| [0005](0005-documentation-generator.md) | Material for MkDocs for now, kept easy to replace |
| [0006](0006-money-and-rounding.md) | Money is integer micro-dollars, rounded up once per attempt |
| [0007](0007-wire-models.md) | Wire models keep what they do not understand |
| [0008](0008-config-documents.md) | Config documents are strict, and refer to things by name |
| [0009](0009-parameter-support.md) | Parameters a model does not take are dropped with a notice, or rejected |
| [0010](0010-budget-reservations.md) | Budgets reserve the most a request could cost before it is sent |
| [0012](0012-without-redis.md) | Each limit chooses what happens while Redis is unavailable |
| [0013](0013-worker-model.md) | One data plane process per pod |
| [0015](0015-prices-that-depend-on-the-request.md) | Prices that depend on the request, and refusing what they cannot price |
| [0016](0016-store-and-tenancy.md) | One organisation per installation, kept apart by a guard on every query |
| [0017](0017-credential-encryption.md) | Provider credentials are encrypted with a key per credential |
| [0018](0018-admin-authentication.md) | How people and automation sign in to the admin API |
| [0019](0019-roles-and-audit.md) | Roles in the admin API, and what is recorded |
| [0020](0020-admin-api-client.md) | A Python client generated from the admin API |
| [0021](0021-config-snapshots.md) | Config reaches the gateway as signed snapshots |
| [0022](0022-config-from-files.md) | Config from a directory of files is loaded into the store |
| [0023](0023-routing-and-retries.md) | Routing, retries and circuit breakers |

The missing numbers are reserved for decisions that are still to be made.
