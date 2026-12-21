"""Servers that speak the OpenAI format."""

from __future__ import annotations

from typing import ClassVar

from tallygate.providers.openai import OpenAIAdapter


class OpenAICompatibleAdapter(OpenAIAdapter):
    default_base_url: ClassVar[str | None] = None
