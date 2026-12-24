# 0018: How people and automation sign in to the admin API

Status: accepted, 2026-12-24

## Context

The admin API can read every team's configuration, issue gateway keys and replace provider credentials. People use it from the console, and scripts and CI use it without a browser. A copy of the database must not be enough to act as anyone, and a browser that is signed in must not be tricked into making changes by another site.

## Decision

### Secrets the gateway issues

- Gateway keys, admin tokens and sessions all have a public part that finds the row, and a random secret of 32 characters. Only an HMAC-SHA256 of the secret is stored.
- The HMAC is keyed with a **pepper**: 32 random bytes from an environment variable or a file, never stored in Postgres. Each kind of secret uses its own key derived from the pepper, so an HMAC of one kind can never pass as another.
- The function that makes and checks these HMACs lives in `tallygate.config`, beside the credential encryption of [ADR 0017](0017-credential-encryption.md), so the data plane can check gateway keys with the same code.
- Gateway keys look like `tg-live-<8 character prefix>_<32 character secret>`, admin tokens like `tg-admin-<prefix>_<secret>`. A secret is shown in exactly one response: the one that creates it.

### People

- Passwords are hashed with Argon2id, using the defaults of `argon2-cffi` (the low-memory profile of RFC 9106). A hash made with older settings is replaced at the next successful sign-in. Hashing runs in a worker thread, so it does not hold up other requests.
- Signing in creates a **session**. Its cookie holds the session id and its secret, and is `HttpOnly`, `Secure` and `SameSite=Strict`, limited to `/admin`. A session ends after 8 hours, after 1 hour without use, or at sign-out.
- Finding a session by its id happens before the organisation is known, so it is a fourth named lookup in the store's guard ([ADR 0016](0016-store-and-tenancy.md)).
- Changes made with a session also need a **CSRF token** in the `x-tallygate-csrf` header. The token is returned when signing in and by `GET /auth/me`, and only its HMAC is stored. `SameSite=Strict` already stops most cross-site requests; the token covers browsers and proxies that do not honour it.
- **Lockout:** after 5 wrong passwords in a row, the account is locked for 15 minutes. The count is raised in SQL, so parallel guesses cannot get past it. The answer is the same for an unknown address, a wrong password, a locked account and a disabled user, and an unknown address still costs one Argon2 check, so the time taken gives nothing away either.

### Automation

- Scripts send an admin token as `Authorization: Bearer tg-admin-...`. A token has a role, like a person does ([ADR 0019](0019-roles-and-audit.md)), and may expire. Tokens need no CSRF token, because browsers do not add them to requests on their own.

### Recorded

Signing in, failing to, being locked out and signing out are written to the audit log, like every change.

## Consequences

- Losing the pepper makes every gateway key, admin token and session invalid at once. Operators keep it as safely as the key-encryption key.
- Sign-in by single sign-on is not part of this; when it comes, it creates the same sessions.
- Lockout is per account. Somebody trying many accounts from one address is only slowed down by the rate limits in front of the API, which come later.
