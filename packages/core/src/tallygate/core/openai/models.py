"""The model list: `GET /v1/models`. Checked against the API reference on 2026-12-21."""

from __future__ import annotations

from typing import Literal

from tallygate.core.openai.base import WireModel


class Model(WireModel):
    id: str
    object: Literal["model"]
    created: int
    owned_by: str
    shutdown_date: str | None = None


class ModelList(WireModel):
    object: Literal["list"]
    data: list[Model]
