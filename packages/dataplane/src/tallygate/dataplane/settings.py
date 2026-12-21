"""Settings of the data plane, read from the environment."""

from __future__ import annotations

from pathlib import Path

from pydantic import PositiveInt
from pydantic_settings import BaseSettings, SettingsConfigDict


class DataplaneSettings(BaseSettings):
    """The process that serves `/v1/*`, started with `tallygate dataplane`."""

    model_config = SettingsConfigDict(
        env_prefix="TALLYGATE_DATAPLANE_", frozen=True, use_attribute_docstrings=True
    )

    config_file: Path
    """A YAML file with the providers, deployments and routes to serve. It is read once, at the
    start."""
    host: str = "127.0.0.1"
    """The address to listen on. There is no authentication yet, so only this machine can connect
    unless you change it."""
    port: PositiveInt = 8080
    """The port to listen on."""
    allow_private_upstreams: bool = False
    """Allow providers at private addresses, such as a model server in the same network. Link-local
    and cloud metadata addresses are refused either way."""
    max_request_bytes: PositiveInt = 32 * 1024 * 1024
    """The largest request body to accept. Larger ones get a 413 error."""
    max_connections: PositiveInt = 1000
    """The most connections to open to one provider. Each request in progress uses one."""
