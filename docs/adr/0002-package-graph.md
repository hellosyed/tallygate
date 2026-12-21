# 0002: A strict package graph, with commands found through entry points

Status: accepted, 2026-12-21

## Context

The three services share code but must not share everything. If the data plane could import the database layer, a query on the request path would be one careless import away. An operator installing the admin command should also not have to install the whole gateway.

## Decision

- One `uv` workspace with 17 packages under a shared `tallygate` namespace. There is no `tallygate/__init__.py`, because one would hide every other package.
- Each package may import only the packages it declares. `import-linter` enforces this, and a test keeps its contracts equal to the declared dependencies.
- `store` is the only package with database code, and the data plane may not import it. **Credential encryption therefore lives in `config`**, since the control plane encrypts and the data plane decrypts.
- The pure function that orders a route's targets also lives in `config`, so the control plane can explain a route without importing the routing engine. It cannot report circuit breaker state, which exists only inside each data plane process.
- `cli` depends on `sdk` and `config`. The services register their own subcommands under the `tallygate.commands` entry point group. Installing `cli` alone gives a working `tallyctl`; installing a service adds its command to `tallygate`.
- `testing` is never published as a Python package. The fake provider inside it ships as a container image, because demos and chart tests need it.

## Consequences

- Adding a dependency between packages takes two deliberate edits: `pyproject.toml` and `.importlinter`.
- Seventeen packages are a lot for a young project. The boundaries are cheap to have now and expensive to add later.
