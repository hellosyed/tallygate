# TallyGate

A self-hosted, OpenAI-compatible gateway for LLM traffic, built the way a platform team runs shared infrastructure: config in git, hard budgets per team, and nothing slow on the request path.

> **Status: early development.** The design, the tooling, the core types and the [config format](docs/reference/config-documents.md) are in place. A first version of the gateway [runs on your machine](docs/guides/gateway.md). It checks keys, retries and falls back, but has no limits or budgets yet, so it is not ready for real traffic.

## What works today

- Chat completions, embeddings and the model list, in the OpenAI format, streaming and not. The OpenAI SDKs work with only `base_url` and the API key changed.
- OpenAI, vLLM, Ollama and other OpenAI-compatible servers as providers.
- Claude models behind the same format, including images, streaming, structured output, thinking and tool calls. Tool calls, like the rest of it, were built and tested from Anthropic's documentation and are **not yet verified against the live API**.
- Parameters that a model refuses, such as `temperature` on current Claude models, are dropped, and a response header names them. [Each deployment can change that](docs/guides/gateway.md).
- Routes with several deployments, by priority or by weight, with retries and fallbacks when a provider is rate limited, overloaded, slow or down, circuit breakers that skip a deployment that keeps failing, and a retry budget. A request can shorten its own timeout, and the admin API shows the order a route tries its deployments in. [How they work](docs/guides/gateway.md#retries-and-fallbacks).
- An [admin API](docs/guides/admin-api.md) for teams, projects, gateway keys, credentials, providers, deployments and routes, with roles and an audit log, or the same config from a directory of files.
- Gateway keys with scopes, allowed routes, expiry and address allowlists. A revoked key stops working within about two seconds with Redis, and at the next poll without it.
- Config reaches gateways as signed snapshots. A gateway keeps serving from its last one while the control plane or its database is down, also after a restart.

## What it will do

- Enforce rate limits and USD budgets per key, project, team and organisation, before the money is spent.
- Record the cost of every request, so platform and finance teams see the same numbers.

## How it is designed

- **The request path never touches a relational database.** Configuration is a signed snapshot held in memory, so the gateway keeps serving when its control plane is down.
- **Budgets are reserved before the call, not checked after it**, so concurrent requests cannot overspend.
- **Usage leaves as events** that can be replayed without double-counting.

Read the [architecture](docs/architecture.md) and the [decisions](docs/adr/index.md) behind it.

## Working on it

You need [uv](https://docs.astral.sh/uv/), [just](https://just.systems/), [pre-commit](https://pre-commit.com/) and Docker.

```bash
just setup
just lint test
just dev         # the gateway on port 8080, with a fake provider behind it and a key for it
```

[Development](docs/development.md) has the details, and [CONTRIBUTING](CONTRIBUTING.md) the conventions.

## Licence

[Apache-2.0](LICENSE)
