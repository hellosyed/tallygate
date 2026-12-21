# Contributing

TallyGate is in early development and its design is still settling. Please open an issue before starting on anything large.

[Development](docs/development.md) covers setting up a working copy and running the checks.

## Conventions

- **Tests first.** A feature is done when an automated test proves it, not when it was tried by hand.
- **Typed throughout.** `mypy` runs in strict mode and rejects explicit `Any`. Data crossing a boundary goes through a Pydantic model.
- **Nothing blocks the event loop** in the data plane. Heavy or file work goes to a thread.
- **Money uses the `Money` type**, never floats.
- **Errors are rendered in one place.** Raise a typed exception; do not build error JSON in a handler.
- **Tests never call a real provider.** Use the fake provider or golden files.
- **Package boundaries hold.** [ADR 0002](docs/adr/0002-package-graph.md) explains them.
- **Docs ship with the feature**, in the same commit, with an example that CI runs.
- **Decisions are recorded.** If a choice would surprise the next reader, add a short record in `docs/adr/`.

## Commits and pull requests

- Use [Conventional Commits](https://www.conventionalcommits.org/) with the package as the scope: `feat(limits): reserve budget atomically across scopes`.
- Make each commit one complete change with its tests and docs, passing `just lint test`.
- Explain why in the body when the reason is not obvious.
- Pull requests are merged by rebase, so your commits land as you wrote them.
