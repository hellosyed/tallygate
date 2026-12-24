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
- Finding a session by its id happens before the organisation is known, so it is a named lookup in the store's guard ([ADR 0016](0016-store-and-tenancy.md)).
- Changes made with a session also need a **CSRF token** in the `x-tallygate-csrf` header. The token is returned when signing in and by `GET /auth/me`, and only its HMAC is stored. `SameSite=Strict` already stops most cross-site requests; the token covers browsers and proxies that do not honour it.
- **Failed sign-ins slow down; accounts are never locked.** A lock would let anyone who knows an admin's email keep that admin out. Instead each try is counted before the password is checked, under an HMAC of the email and the client's address together: the first 5 wrong passwords cost nothing, then each next try waits 1 second, doubling up to 15 minutes. Waits are at most a day, and the doubling stops once it reaches the longest wait, so no number of failures can overflow it. A good password clears the count. Failures from one address never hold up the right password from another.
- Each address is also counted across all emails, with 100 free tries, so one address cannot guess at many accounts.
- The count goes up in one SQL statement that holds the row until the request ends, so parallel guesses wait for each other and are all counted. A try that must wait gets `429` with `Retry-After`, and is not counted.
- Unknown emails are counted the same way and cost the same Argon2 check, so neither the answer nor its timing says which emails exist. Counting needs the organisation before the email is known, so reading the installation's one organisation is a fifth named lookup.
- **The client's address** is the address the request came from. `X-Forwarded-For` is read only when that address is one of the configured `trusted_proxies`, and then from the right, past trusted hops. By default nothing is trusted.

### Automation

- Scripts send an admin token as `Authorization: Bearer tg-admin-...`. A token has a role, like a person does ([ADR 0019](0019-roles-and-audit.md)), and may expire. Tokens need no CSRF token, because browsers do not add them to requests on their own.

### Recorded

Signing in, failing to and signing out are written to the audit log, like every change.

## Consequences

- Losing the pepper makes every gateway key, admin token and session invalid at once. Operators keep it as safely as the key-encryption key.
- Sign-in by single sign-on is not part of this; when it comes, it creates the same sessions.
- **Known limit:** guessing one account's password from many addresses is slowed per address only. A per-account limit would bring back the lockout. Long passwords (at least 12 characters) and Argon2 are what protect against it. IPv6 addresses are counted one by one, so someone with a /64 network has many addresses to guess from. Counting IPv6 by /64 could narrow that later.
- Behind a proxy that is not listed in `trusted_proxies`, every request seems to come from the proxy. Everyone then shares one address count, so 100 wrong passwords from anyone make every sign-in wait. A deployment behind a proxy has to list it.
