"""What a request that does not succeed raises."""

from __future__ import annotations

import json

MAX_MESSAGE = 500


class AdminApiError(Exception):
    """The admin API answered with something other than success.

    `type` is for programs (`not_found`, `conflict`, `version_conflict`) and `message` for
    people. An answer that is not the API's own, such as one from a proxy, has the type
    `http_error`.
    """

    def __init__(self, status: int, type_: str, message: str) -> None:
        super().__init__(f"{status} {type_}: {message}")
        self.status = status
        self.type = type_
        self.message = message

    @classmethod
    def from_answer(cls, status: int, body: bytes) -> AdminApiError:
        try:
            problem = json.loads(body)["error"]
            return cls(status, str(problem["type"]), str(problem["message"]))
        except (ValueError, KeyError, TypeError):
            text = body.decode("utf-8", errors="replace")[:MAX_MESSAGE]
            return cls(status, "http_error", text or "no message")
