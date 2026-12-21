"""Embeddings: `POST /v1/embeddings`. Checked against the API reference on 2026-12-21."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, NonNegativeInt

from tallygate.core.money import TokenCounts
from tallygate.core.openai.base import LongList, Number, WireModel


class EmbeddingRequest(WireModel):
    """OpenAI refuses unknown fields here. They are kept all the same, for other servers."""

    model: str
    input: str | LongList[str] | LongList[int] | LongList[LongList[int]]
    """One text, several texts, or the same already split into tokens."""
    encoding_format: str | None = None
    dimensions: Annotated[int, Field(ge=1)] | None = None
    user: str | None = None


class Embedding(WireModel):
    object: Literal["embedding"]
    index: int
    embedding: list[Number] | str
    """Numbers, or base64 of little-endian 32-bit floats when `encoding_format` asks for it."""


class EmbeddingUsage(WireModel):
    prompt_tokens: NonNegativeInt
    total_tokens: NonNegativeInt

    def token_counts(self) -> TokenCounts:
        return TokenCounts(uncached_input=self.prompt_tokens)


class EmbeddingResponse(WireModel):
    object: Literal["list"]
    model: str
    data: list[Embedding]
    usage: EmbeddingUsage
