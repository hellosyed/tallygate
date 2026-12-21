"""`tallygate dataplane`"""

from __future__ import annotations

import sys

import uvicorn
from pydantic import ValidationError

from tallygate.core.clock import SystemClock
from tallygate.dataplane.app import Dataplane
from tallygate.dataplane.settings import DataplaneSettings
from tallygate.dataplane.static_config import ConfigError, load_config
from tallygate.providers.httpcore_client import HttpcoreClient


def dataplane() -> None:
    """Serve the OpenAI API. Settings come from TALLYGATE_DATAPLANE_* environment variables."""
    try:
        settings = DataplaneSettings()
        config = load_config(settings.config_file, SystemClock())
    except ValidationError as error:
        for problem in error.errors(include_url=False):
            name = "_".join(map(str, problem["loc"])).upper()
            sys.stderr.write(f"TALLYGATE_DATAPLANE_{name}: {problem['msg']}\n")
        sys.exit(2)
    except ConfigError as error:
        sys.stderr.write(f"{error}\n")
        sys.exit(2)

    def new_client() -> HttpcoreClient:
        return HttpcoreClient(
            allow_private=settings.allow_private_upstreams,
            max_connections=settings.max_connections,
        )

    app = Dataplane(config, new_client, max_request_bytes=settings.max_request_bytes).app()
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        loop="uvloop",
        http="httptools",
        access_log=False,
        server_header=False,
        # Forwarded headers are only for logs, which do not exist yet, so nobody is trusted.
        proxy_headers=False,
    )
