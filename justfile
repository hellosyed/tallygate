set shell := ["bash", "-euo", "pipefail", "-c"]
set dotenv-load

compose := "docker compose -f deploy/compose/docker-compose.yml"

# Testcontainers needs to be told where colima keeps its socket.
colima_socket := env("HOME") / ".colima/default/docker.sock"
export DOCKER_HOST := env("DOCKER_HOST", if path_exists(colima_socket) == "true" { "unix://" + colima_socket } else { "unix:///var/run/docker.sock" })
export TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE := "/var/run/docker.sock"

# List the recipes.
default:
    @just --list --unsorted

# Install Python dependencies and the git hooks.
setup:
    uv sync --all-packages --all-groups
    pre-commit install

# Check formatting, lint, types and package boundaries.
lint:
    uv run ruff format --check .
    uv run ruff check .
    uv run mypy
    uv run lint-imports

# Fix what can be fixed automatically.
fmt:
    uv run ruff check --fix .
    uv run ruff format .

# Run the unit tests. Extra arguments go to pytest.
test *args:
    uv run pytest -m "not integration and not e2e and not live" {{ args }}

# Run the tests that start real Postgres, Redis and ClickHouse containers.
test-integration *args:
    uv run pytest -m integration {{ args }}

# Run the OpenAI SDK against real `tallygate` processes. Needs no Docker.
e2e *args:
    uv run pytest -m e2e {{ args }}

# Check the adapters against the real APIs, for a few cents. Skips providers without a key.
live *args:
    uv run pytest -m live {{ args }}

# Run the gateway on port 8080 in front of a fake provider.
dev:
    uv run tallygate fake-provider & trap "kill $!" EXIT; \
    TALLYGATE_DATAPLANE_CONFIG_FILE=examples/config/local.yaml \
    TALLYGATE_DATAPLANE_ALLOW_PRIVATE_UPSTREAMS=true \
    uv run tallygate dataplane

# Measure how much time the gateway adds. Takes about seven minutes.
load:
    uv run python tests/load/benchmark.py

# Build the documentation and fail on any warning.
docs:
    uv run --group docs mkdocs build --strict --quiet

# Regenerate the reference pages from the code.
docs-generate:
    uv run python scripts/generate_reference.py

# Regenerate the admin API client from the admin API.
sdk-generate:
    uv run python scripts/generate_sdk.py

# Serve the documentation with live reload.
docs-serve:
    uv run --group docs mkdocs serve

# Start the local infrastructure and wait until it is healthy.
infra-up:
    {{ compose }} up --detach --build --wait --wait-timeout 180
    curl -fsS --retry 30 --retry-delay 1 --retry-all-errors -o /dev/null http://localhost:13133/
    curl -fsS --retry 30 --retry-delay 1 --retry-all-errors -o /dev/null http://localhost:16686/
    @echo "Grafana http://localhost:3000  Jaeger http://localhost:16686  Prometheus http://localhost:9091"

# Stop the local infrastructure and keep its data.
infra-down:
    {{ compose }} down

# Stop the local infrastructure and delete its data.
infra-reset:
    {{ compose }} down --volumes

# Check locked dependencies for known vulnerabilities.
audit:
    uv export --quiet --all-packages --all-groups --no-emit-workspace --format requirements-txt --output-file .audit.txt
    uv run pip-audit --requirement .audit.txt --disable-pip --require-hashes; status=$?; rm -f .audit.txt; exit $status
