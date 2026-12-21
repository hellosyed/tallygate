"""Reads golden files and compares JSON the way every golden test should."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, JsonValue

# The files are not shipped, so this only works from a checkout.
_ROOT = Path(__file__).parents[3] / "golden"


class GoldenFile(BaseModel):
    """One request or response body, and where it came from."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    synthetic: bool
    source: str
    model: str
    body: JsonValue


def golden_files(provider: str) -> dict[str, GoldenFile]:
    """Every golden file for a provider, by name."""
    return {
        path.stem: GoldenFile.model_validate_json(path.read_bytes())
        for path in sorted((_ROOT / provider).glob("*.json"))
    }


def canonical(value: JsonValue | bytes) -> str:
    """JSON with sorted keys and no spare whitespace, so equal documents are equal strings.

    `1` and `1.0` stay different, which comparing parsed values would miss.
    """
    if isinstance(value, bytes):
        value = json.loads(value)
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
