# 0008: Config documents are strict, and refer to things by name

Status: accepted, 2026-12-21

## Context

Everything an operator configures can be written as a document with `apiVersion`, `kind`, `metadata` and `spec`. The console, the admin API, `tallyctl` and a git repository all use the same shape, and it may later become a set of Kubernetes custom resources. A mistake in one of these files can send traffic to the wrong place or leave a budget without effect.

## Decision

- **Unknown fields are an error**, the opposite of the rule for OpenAI requests ([ADR 0007](0007-wire-models.md)). There, an unknown field is somebody else's feature. Here, it is a typo.
- **Values are not converted**, with one exception for money below.
- **Documents refer to each other by name.** Names follow the rules for Kubernetes object names, up to 63 characters. A route's name is the model alias that callers send.
- **A scope names exactly one thing**: `{team: search}`, or `{org: true}` for the whole organisation. A gateway key is named by its public prefix, since keys are not documents.
- **Secrets are never in a document.** A document says which environment variable or file holds the secret. Provider headers that usually carry credentials are refused.
- **Only what works is allowed.** Routing strategies that are planned but not built are not accepted yet. Adding a value later does not break existing files.
- **Every deployment states its prices**, even when they are zero, so that nothing is free by accident. A chat deployment also states its maximum output, because budgets reserve for the worst case.
- **No field name or value is a YAML boolean.** YAML 1.1 reads `on` and `off` as true and false, also when used as a key. That is why retries have `retryOn` and body logging has the mode `none`.

### Money

Prices and limits are in US dollars with at most six decimal places. They can be written as a number or a string, and are written back as a string.

YAML readers turn `0.15` into a binary float. That is safe here: amounts are limited to a billion dollars, so an amount has at most 15 significant digits, and a 64-bit float keeps any 15 digits exactly. The value is converted from its shortest decimal form, which is what was written.

## Consequences

- A document is checked by itself. Whether the names in it exist can only be checked with all documents together, which happens when a snapshot is compiled.
- Renaming something means changing every document that mentions it.
