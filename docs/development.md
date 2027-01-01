# Development

## What you need

- [uv](https://docs.astral.sh/uv/) 0.14 or later. It installs the right Python for you.
- [just](https://just.systems/) and [pre-commit](https://pre-commit.com/).
- Docker with Compose, and about 3 GB of memory for its containers.

## Set up

```bash
just setup
just lint test
```

Run `just` on its own to list every recipe.

## Run the gateway

```bash
just dev
```

This starts the [gateway](guides/gateway.md) on port 8080 with a fake provider behind it, and prints a key to call it with. It needs no database: the gateway serves a snapshot made from `examples/config/local.yaml`. Stop both with Ctrl+C.

## Local infrastructure

```bash
just infra-up
```

This starts everything TallyGate depends on and returns once all of it is healthy. The TallyGate services themselves run on your machine, not in containers.

| Service | Address | Login |
| --- | --- | --- |
| Postgres | `localhost:5432` | `tallygate` / `tallygate` |
| Redis | `localhost:6379` | |
| ClickHouse | `localhost:8123` (HTTP), `localhost:9000` (native) | `tallygate` / `tallygate` |
| OpenTelemetry collector | `localhost:4317` (gRPC), `localhost:4318` (HTTP) | |
| Jaeger | <http://localhost:16686> | |
| Prometheus | <http://localhost:9091> | |
| Grafana | <http://localhost:3000> | |

`just infra-down` stops it and keeps the data. `just infra-reset` also deletes the data.

Every port is bound to loopback, because these logins are only suitable for a local machine. Prometheus uses 9091 so that 9090 stays free for the [fake provider](guides/fake-provider.md).

## Tests

| Command | Runs | Needs |
| --- | --- | --- |
| `just test` | Unit tests | Nothing |
| `just test --cov` | Unit tests, failing below 85 percent coverage of the core packages, as CI does | Nothing |
| `just test-integration` | Tests against real datastores in throwaway containers | Docker |
| `just e2e` | The OpenAI SDK, and injected faults, against real gateways and a fake provider, and limits shared through a real Redis | Docker |
| `just live` | The adapters against the real APIs of Anthropic and OpenAI, for a few cents. It skips providers without a key in `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` | Keys |
| `just load` | A measurement of the time the gateway adds. It takes about seven minutes, and the numbers are only good for comparing | Nothing |
| `just docs` | A strict build of this site | Nothing |
| `just audit` | A check of locked dependencies for known vulnerabilities | Network |

## Live providers

Nothing in `just test` or in the checks of a pull request calls a real provider. Two things do, and only with a key:

- `just live` asks Anthropic and OpenAI a few small questions, including a tool loop with and without Claude's thinking. The workflow `live.yml` runs it every night. Without the repository secrets `ANTHROPIC_API_KEY` and `OPENAI_API_KEY` it ends at once and does nothing.
- `scripts/record_golden.py` records the golden files in `packages/testing/golden/exchanges` again. They are all written by hand from the documentation so far.

## Generated pages

The [config document reference](reference/config-documents.md), its JSON Schemas and the [settings reference](reference/settings.md) are written by a script from the models in the code. After changing those, run:

```bash
just docs-generate
```

A unit test fails if the committed files are out of date.

## If Docker commands hang

If `~/.docker/config.json` contains `"credsStore": "desktop"` and Docker Desktop is not running, every image pull waits forever. Start Docker Desktop, or point this project at a configuration without that line by creating a `.env` file in the repository root:

```bash
DOCKER_CONFIG=/path/to/a/folder/with/another/config.json
```

`just` loads `.env` automatically, and git ignores it.
