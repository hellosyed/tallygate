# Admin API

The control plane serves the admin API at `/admin/v1`, for managing an organisation's users, teams, keys, models, routes, limits and budgets. Its OpenAPI description is at `/admin/v1/openapi.json`.

Gateways serve what it holds: they fetch it from the control plane as signed snapshots ([ADR 0021](../adr/0021-config-snapshots.md)), and see each change within seconds. See [Run the gateway](gateway.md#config-from-the-control-plane).

## Starting it

The control plane reads its settings from `TALLYGATE_CONTROLPLANE_*` environment variables, and needs the [secrets below](#secrets-the-control-plane-needs). With those set:

```bash
tallygate migrate
tallygate bootstrap ann@example.com --name Ann --organization Example
tallygate controlplane
```

- `migrate` brings the database schema up to date. It is safe to run again. After installing a new version, run it before starting that version.
- `bootstrap` creates the organisation and its first admin, and prints the admin's password once. It does nothing if the organisation exists already.
- `controlplane` serves the admin API on port 8081, and the internal API that gateways fetch their config from on port 8082 ([ADR 0021](../adr/0021-config-snapshots.md)). Keep port 8082 reachable from gateways only. With `TALLYGATE_CONTROLPLANE_REDIS_URL`, it also tells gateways through Redis as soon as something they serve changes, so that they do not wait for their next poll.

Sign in with the printed password, then set your own with `POST /admin/v1/auth/password`.

## The Python client

`tallygate-sdk` has a method for each operation, and models for what they send and return:

```python
from functools import partial

from tallygate.core.money import Money
from tallygate.sdk import AdminApiError, AdminClient
from tallygate.sdk.models import BudgetSpec, NewBudget, Scope

async with AdminClient("https://tallygate.example.com", token) as admin:
    budget = await admin.create_budget(
        NewBudget(
            name="search",
            spec=BudgetSpec(
                scope=Scope(team="search"), period="month", limit_usd=Money.from_usd(250)
            ),
        )
    )
    project_keys = partial(admin.list_keys, project_id=project_id)
    async for key in admin.every(project_keys):
        print(key.name, key.state)
```

- It signs in with an [admin token](#admin-tokens).
- `every()` goes through every page of a list.
- Methods that change a resource take `if_match=resource.version`.
- `PUT` replaces the whole spec. To change one field, send the spec you read with that field changed: `TeamChange(spec=team.spec.model_copy(update={"display_name": "Search"}))`.
- An answer that is not a success raises `AdminApiError`, with `status`, `type` and `message`.

The client is generated from this API's own description ([ADR 0020](../adr/0020-admin-api-client.md)), so it has the same fields and operations as the version it comes with.

## Errors

Every answer that is not a success has the same shape:

```json
{"error": {"type": "not_found", "message": "no such resource"}}
```

## Resources

Teams, projects and the other named resources look the same. Their `spec` is the spec of the [config document](../reference/config-documents.md) of the same kind, and refers to other resources by name:

```json
{"id": "...", "name": "checkout", "version": 3, "createdAt": "...", "updatedAt": "...",
 "spec": {"team": "payments", "displayName": "Checkout", "bodyLogging": {"mode": "none", "sampleRate": 1.0, "ttlDays": 30}}}
```

- `POST` creates one, `PUT` replaces its spec, and `DELETE` removes it. A name cannot be changed.
- Every answer about one resource has an `ETag` with its version. Send it back as `If-Match` to change the resource only if nobody else has changed it since; otherwise the answer is `412`.
- Lists come a page at a time: pass the `nextCursor` of one page as `cursor` to get the next, and `limit` for the page size, at most 500.
- A name that is taken, or a resource that others still use, such as a team with projects, answers `409`.

| Path | What |
| --- | --- |
| `/org` | The organisation's name. |
| `/users` | People who can sign in. Disable a user instead of deleting them. |
| `/teams`, `/teams/{id}/members/{userId}` | Teams, and each member's role in them. |
| `/projects` | Applications. Gateway keys belong to a project. |
| `/keys` | Gateway keys: create, change, rotate and revoke. |
| `/credentials` | Providers' API keys. Write-only. |
| `/providers`, `/deployments` | Where requests go, and the models there with their prices. Everyone signed in can read them. |
| `/routes` | The names requests ask for, and the deployments that answer. Everyone signed in can read them. `POST /routes/{name}/resolve` shows the order in which a request tries them. |
| `/policies` | Plugins such as guardrails, and the scopes they are bound to. |
| `/rate-limits`, `/budgets` | Limits on requests, tokens and spending, for a scope. |
| `/admin-tokens` | Tokens for scripts to call this API. |
| `/audit-events` | Every change, oldest first. |

## Signing in

People sign in with their email address and password. The answer sets a session cookie and holds a CSRF token:

```bash
curl -c cookies -H 'content-type: application/json' \
  -d '{"email": "ann@example.com", "password": "..."}' \
  https://tallygate.example.com/admin/v1/auth/login
```

```json
{"actorType": "user", "id": "...", "name": "Ann", "email": "ann@example.com",
 "orgAdmin": true, "teams": [], "csrfToken": "..."}
```

- Requests that change something need the token in the `x-tallygate-csrf` header. `GET /admin/v1/auth/me` returns it again, for example after a page reload.
- A session ends after 8 hours, after an hour without use, or with `POST /admin/v1/auth/logout`.
- `POST /admin/v1/auth/password` with `currentPassword` and `newPassword` sets your own password, of at least 12 characters, and ends all your sessions. An admin sets someone else's with `PATCH /admin/v1/users/{id}`.
- Accounts are never locked. After 5 wrong passwords for one email from one address, each next try from there waits, from 1 second doubling up to 15 minutes, and gets `429` with `Retry-After` until then. The right password from another address still works. Behind a proxy or load balancer, set `TALLYGATE_CONTROLPLANE_TRUSTED_PROXIES` to its networks, separated by commas, such as `10.0.0.0/8, 192.168.0.0/16`, so that the client's own address is used. Otherwise every request seems to come from the proxy and everyone shares its count: 100 wrong passwords from anyone make every sign-in wait.

The [settings reference](../reference/settings.md#control-plane) lists how to change these times.

## Admin tokens

Scripts and CI send an admin token instead of a cookie, and need no CSRF token:

```bash
curl -H "authorization: Bearer $TALLYGATE_ADMIN_TOKEN" \
  https://tallygate.example.com/admin/v1/auth/me
```

## Gateway keys

Applications send a gateway key with each request. Members and admins of a team create keys for its projects:

```bash
curl -H "authorization: Bearer $TALLYGATE_ADMIN_TOKEN" -H 'content-type: application/json' \
  -d '{"projectId": "...", "name": "checkout", "allowedRoutes": ["gpt-4o"]}' \
  https://tallygate.example.com/admin/v1/keys
```

The answer's `secret` is the whole key, `tg-live-` and then two random parts. **It is shown only in this answer**: TallyGate stores only an HMAC of it, so a lost key cannot be recovered, only replaced. Its first part, the `prefix`, names it in lists and logs.

- `scopes` limits what the key may do: `chat`, `embeddings` and `models:read`, all three by default.
- `allowedRoutes` limits which routes it may use, and `ipAllowlist` where it may be used from. Empty means no limit.
- `POST /keys/{id}/rotate` makes a new key with the same settings. The old one keeps working for `graceHours`, 24 by default, so that applications can switch.
- `POST /keys/{id}/revoke` stops a key at once.

Admin tokens work the same way, at `/admin-tokens`. Each has a role: `org_admin`, or a team role with the `team` it is in.

## Provider credentials

A provider's API key is a credential. Send it once; it is encrypted before it is stored, and no answer, error or audit event shows it again:

```bash
curl -H "authorization: Bearer $TALLYGATE_ADMIN_TOKEN" -H 'content-type: application/json' \
  -d "{\"name\": \"openai\", \"secret\": \"$OPENAI_API_KEY\"}" \
  https://tallygate.example.com/admin/v1/credentials
```

A provider then names it, as in a config document: `{"name": "openai", "spec": {"type": "openai", "credential": "openai"}}`. A provider's `baseUrl` is checked when it is saved, with the rules the gateway uses when it connects: a private address needs `TALLYGATE_CONTROLPLANE_ALLOW_PRIVATE_UPSTREAMS=true`, and link-local and cloud metadata addresses are always refused, with `422 forbidden_address`. To replace the key, `PATCH /credentials/{id}` with a new `secret`; a credential that a provider uses cannot be deleted.

## Secrets the control plane needs

- **The pepper**: 32 random bytes in base64, in `TALLYGATE_PEPPER` or in the file named by `TALLYGATE_CONTROLPLANE_PEPPER_FILE`. Gateway keys, admin tokens and sessions are stored only as HMACs keyed with it, so it must not be in the database or its backups. Losing it signs everyone out and makes every key and token invalid.
- **The key-encryption keys**: see [credential encryption](../adr/0017-credential-encryption.md). They go in `TALLYGATE_KEK` or the file named by `TALLYGATE_CONTROLPLANE_KEK_FILE`.
- **The internal secret**: 32 random bytes in base64, in `TALLYGATE_INTERNAL_SECRET` or the file named by `TALLYGATE_CONTROLPLANE_INTERNAL_SECRET_FILE`. Every gateway has the same one. Snapshots are signed with a key derived from it, and gateways fetch them with a token derived from it. To change it without downtime, give the new one first and the old one after it, separated by a comma or a line break, everywhere; then remove the old one.

One way to make a pepper or an internal secret:

```bash
python3 -c 'import base64, secrets; print(base64.b64encode(secrets.token_bytes(32)).decode())'
```

## Roles

An organisation admin may do everything. Everyone else has a role in each of their teams, and an admin token has one role in one team:

| Role | What it allows in its team |
| --- | --- |
| `admin` | Manage the team, its members, projects and gateway keys, and the rate limits and budgets of the team, its projects and keys. |
| `member` | Read the team, its members and projects. Create, rotate and revoke gateway keys. |
| `viewer` | Read the team, its members, projects and gateway keys. |
| `billing` | Read the team and its budgets. |

Everyone signed in can read the providers, deployments and routes, to choose which routes a key may use. Credentials, admin tokens, users, organisation settings and the audit log are for organisation admins only.

A resource in a team you are not in answers `404`, as if it did not exist. A resource you can see but not change answers `403`.

## Limits and budgets

A rate limit or budget applies to a scope, written as in config documents: `{"org": true}`, `{"team": "search"}`, `{"project": "checkout"}`, `{"route": "gpt-4o"}`, or `{"key": "<prefix>"}`, the 8 characters after `tg-live-`.

Team admins manage the limits and budgets of their team, its projects and their keys; a team's `billing` role reads its budgets. Those on the organisation or on a route are for organisation admins. A team, project or route that a limit, budget or policy applies to cannot be deleted until that is removed.

A limit or budget on a key is meant to apply to the keys rotated from it too, so that rotating a key does not lift its limits. The gateway will apply this when it loads keys from the control plane.

## Config from files

Instead of through the API, the config can come from a directory of [config documents](../reference/config-documents.md), for example one that Argo CD or a Kubernetes ConfigMap keeps in step with git. Point the control plane at it:

```bash
TALLYGATE_CONTROLPLANE_CONFIG_DIR=/etc/tallygate/config tallygate controlplane
```

- Every `.yaml` and `.yml` file under the directory is read. Names that start with a dot are skipped.
- The control plane loads the files into its store at start, and again whenever they change. It checks every 10 seconds, or `TALLYGATE_CONTROLPLANE_CONFIG_POLL_SECONDS`.
- A load is checked as the API checks the same changes, and applied in full or not at all. What the files and the store agree on is left alone.
- Each change is in the audit log, with `system` as the actor.
- A credential's secret is read from the environment variable or file that its `valueFrom` names. It is encrypted again only when it changes.
- In this mode the API reads teams, projects, credentials, providers, deployments, routes, policies, rate limits and budgets, and refuses to change them, with `409 managed_by_files`.
- Gateway keys, team members, users and admin tokens are not in the files, so they are still managed through the API.
- `AlertSink` documents are read but not used yet.

The first load makes the store match the files: whatever the store has of these kinds and the files do not is deleted. To move an installation to file mode, write its current config into the files first.

A rate limit, budget or policy on a key, `{"key": "<prefix>"}`, can only be loaded once that key exists, and keys are made through the API. In a new installation, load the files without it, make the key, then add it.

If the files cannot be loaded, the control plane logs why, keeps what it has, and tries again at each check. It keeps serving all the same, so keys can still be revoked. A directory that is missing or has no documents is refused, rather than taken to mean "delete everything".

With several control planes, give them the same files. While a rollout leaves them with different files, the last one to load wins, and the others load again only when their own files change.

When a project is gone from the files but still has gateway keys, including revoked ones, the load is refused and the log names the project. Set `TALLYGATE_CONTROLPLANE_CONFIG_PRUNE=true` to delete the keys with the project. A deleted key cannot be brought back. A team that is gone from the files takes its members and admin tokens with it.

Whoever can change the files has an organisation admin's power: they choose which secrets the control plane reads, and where providers send requests. Protect the directory, and the repository it comes from, as you would an admin account. [ADR 0022](../adr/0022-config-from-files.md) has the details.

## Audit log

Every change made through the API, and every sign-in, is in the audit log, with who made it, from which address, and the values before and after. Secrets are never in it. Organisation admins read it with `GET /admin/v1/audit-events`, oldest first, a page at a time:

```bash
curl -H "authorization: Bearer $TALLYGATE_ADMIN_TOKEN" \
  'https://tallygate.example.com/admin/v1/audit-events?limit=100'
```

Pass the `nextCursor` of one page as `cursor` to get the next.
