# TallyGate

A self-hosted, OpenAI-compatible gateway for LLM traffic, built the way a platform team runs shared infrastructure: config in git, hard budgets per team, and nothing slow on the request path.

> **Status: early development.** There is nothing to run yet. The design comes first, then the gateway, one milestone at a time.

## What it will do

- Accept requests from the OpenAI SDKs with only `base_url` and the API key changed.
- Route to OpenAI, Anthropic or any OpenAI-compatible server, with retries, fallbacks and circuit breakers.
- Enforce rate limits and USD budgets per key, project, team and organisation, before the money is spent.
- Record the cost of every request, so platform and finance teams see the same numbers.
- Keep serving traffic when the control plane or its database is down.

## Licence

[Apache-2.0](LICENSE)
