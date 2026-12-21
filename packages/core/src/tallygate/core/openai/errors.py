"""The body of an OpenAI error response."""

from __future__ import annotations

from tallygate.core.openai.base import WireModel


class ErrorDetail(WireModel):
    message: str
    type: str
    param: str | None
    code: str | None


class ErrorResponse(WireModel):
    error: ErrorDetail
