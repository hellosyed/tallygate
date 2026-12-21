set shell := ["bash", "-euo", "pipefail", "-c"]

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
    uv run pytest -m "not integration and not e2e" {{ args }}
