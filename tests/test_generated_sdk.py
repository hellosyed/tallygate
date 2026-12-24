"""The generated admin API client must match the admin API."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent


def test_the_sdk_is_up_to_date() -> None:
    result = subprocess.run(  # noqa: S603
        [sys.executable, ROOT / "scripts" / "generate_sdk.py", "--check"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
