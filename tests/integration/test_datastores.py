"""Starts each datastore from the exact image the compose stack pins.

This proves the pinned images run on this architecture and that container-based
tests work here and in CI. Later milestones test real behaviour against them.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import ExecWaitStrategy

pytestmark = pytest.mark.integration

COMPOSE_DIR = Path(__file__).parents[2] / "deploy/compose"


def pinned_image(repository: str) -> str:
    """Find the image in the compose file or in one of its small Dockerfiles."""
    pattern = re.compile(rf"^(?: *image:|FROM) ({re.escape(repository)}:\S+)$", re.MULTILINE)
    files = [COMPOSE_DIR / "docker-compose.yml", *COMPOSE_DIR.glob("*/Dockerfile")]
    images = [image for file in files for image in pattern.findall(file.read_text())]
    assert len(images) == 1, f"expected one pinned {repository} image, found {images}"
    return str(images[0])


@pytest.mark.parametrize(
    ("repository", "environment", "query", "expected"),
    [
        pytest.param(
            "postgres",
            {"POSTGRES_PASSWORD": "test"},
            ["psql", "-h", "127.0.0.1", "-U", "postgres", "-tAc", "SELECT 6 * 7"],
            "42",
            id="postgres",
        ),
        pytest.param("redis", {}, ["redis-cli", "ECHO", "42"], "42", id="redis"),
        pytest.param(
            "clickhouse/clickhouse-server",
            {"CLICKHOUSE_SKIP_USER_SETUP": "1"},
            ["clickhouse-client", "--query", "SELECT 6 * 7"],
            "42",
            id="clickhouse",
        ),
    ],
)
def test_pinned_image_answers_a_query(
    repository: str, environment: dict[str, str], query: list[str], expected: str
) -> None:
    container = DockerContainer(pinned_image(repository))
    for name, value in environment.items():
        container = container.with_env(name, value)
    container = container.waiting_for(ExecWaitStrategy(query).with_startup_timeout(90))
    with container:
        result = container.exec(query)
    assert result.output.decode().strip() == expected
