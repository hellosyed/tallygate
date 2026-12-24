"""`just dev`: a gateway in front of the fake provider, without a control plane or a database.

The gateway serves a snapshot made from `examples/config/local.yaml`, as it would serve one it
kept while the control plane is down. This prints a key to call it with.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from tallygate.config import tokens
from tallygate.testing.processes import TALLYGATE, free_port
from tallygate.testing.snapshots import Secrets, snapshot_of, write_snapshot

ROOT = Path(__file__).parents[1]
EXAMPLE = ROOT / "examples" / "config" / "local.yaml"


def main() -> None:
    secrets, key = Secrets(), tokens.issue("gateway key")
    port = free_port()
    example = EXAMPLE.read_text().replace("http://127.0.0.1:9090", f"http://127.0.0.1:{port}")
    with tempfile.TemporaryDirectory() as state:
        kept = Path(state) / "snapshot"
        write_snapshot(kept, snapshot_of(example, secrets, (key,)), secrets)
        environment = {
            **os.environ,
            **secrets.environment,
            # Nothing listens there: the gateway keeps serving what it has.
            "TALLYGATE_DATAPLANE_CONTROL_PLANE_URL": f"http://127.0.0.1:{free_port()}",
            "TALLYGATE_DATAPLANE_SNAPSHOT_FILE": str(kept),
            "TALLYGATE_DATAPLANE_POLL_SECONDS": "300",
            "TALLYGATE_DATAPLANE_ALLOW_PRIVATE_UPSTREAMS": "true",
        }
        sys.stdout.write(f"Gateway key for this run: {key.text}\n")
        sys.stdout.flush()
        provider = subprocess.Popen([TALLYGATE, "fake-provider", "--port", str(port)])  # noqa: S603
        try:
            subprocess.run([TALLYGATE, "dataplane"], env=environment, check=False)  # noqa: S603
        except KeyboardInterrupt:
            pass
        finally:
            provider.terminate()
            provider.wait(timeout=10)


if __name__ == "__main__":
    main()
