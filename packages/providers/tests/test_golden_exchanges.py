"""Every adapter still turns the recorded questions and answers into the same thing."""

from __future__ import annotations

import re

import pytest

from tallygate.core.openai.base import to_json
from tallygate.core.openai.chat import ChatCompletion, ChatCompletionChunk
from tallygate.testing.exchange import FOLDER, Exchange, replay, scrub
from tallygate.testing.golden import canonical, golden_files

FILES = {
    (provider, name): file
    for provider in ("anthropic", "openai")
    for name, file in golden_files(f"{FOLDER}/{provider}").items()
}


def test_the_files_cover_what_matters() -> None:
    names = {name for provider, name in FILES if provider == "anthropic"}
    assert names >= {"text", "text-stream", "image", "refusal", "structured-output"}
    assert names >= {"tool-call", "tool-call-stream", "tool-results"}
    assert names >= {"thinking-tool-call", "thinking-tool-call-stream", "thinking-tool-results"}


@pytest.mark.anyio
@pytest.mark.parametrize("where", FILES, ids="-".join)
async def test_an_exchange(where: tuple[str, str]) -> None:
    exchange = Exchange.model_validate(FILES[where].body)
    again = await replay(where[0], exchange)
    assert canonical(again.sent) == canonical(exchange.sent)
    assert canonical(again.answered) == canonical(exchange.answered)
    chunks = exchange.answered if isinstance(exchange.answered, list) else None
    for body in chunks or [exchange.answered]:
        model = ChatCompletion if chunks is None else ChatCompletionChunk
        assert canonical(to_json(model.model_validate(body))) == canonical(body)


@pytest.mark.parametrize("where", FILES, ids="-".join)
def test_nothing_private_is_in_a_file(where: tuple[str, str]) -> None:
    text = FILES[where].model_dump_json()
    assert not re.search(r"sk-|req_|org-|api[-_]key", text)
    # An identifier of a provider is much longer than the replacements.
    assert not re.search(r"(msg|toolu|call|chatcmpl|fp)[_-][A-Za-z0-9]{8,}", text)


def test_scrubbing() -> None:
    assert scrub(
        {
            "id": "msg_01AbCdEfGh",
            "content": [{"id": "toolu_01XyZ", "text": "id"}, {"signature": "EqQBCgIYAhIM"}],
            "again": {"tool_use_id": "toolu_01XyZ"},
            "obfuscation": "x7f",
            "system_fingerprint": None,
        }
    ) == {
        "id": "msg_1",
        "content": [{"id": "toolu_2", "text": "id"}, {"signature": "signature_3"}],
        "again": {"tool_use_id": "toolu_2"},
        "system_fingerprint": None,
    }
