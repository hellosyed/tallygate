"""Parameters that a model does not take (ADR 0009)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tallygate.dataplane.app import DROPPED_PARAMS, _names

if TYPE_CHECKING:
    import httpx2
    from pydantic import JsonValue

    from tallygate.testing.fake_provider.app import FakeProvider

CHAT = "/v1/chat/completions"
USER: JsonValue = {"role": "user", "content": "hello"}


def picky(**fields: JsonValue) -> dict[str, JsonValue]:
    return {"model": "picky", "messages": [USER], **fields}


@pytest.mark.parametrize("stream", [False, True])
def test_a_request_with_temperature_succeeds(
    client: httpx2.Client, provider: FakeProvider, stream: bool
) -> None:
    response = client.post(CHAT, json=picky(temperature=0.7, seed=1, top_p=0.5, stream=stream))
    assert response.status_code == 200
    assert response.headers[DROPPED_PARAMS] == "seed, temperature"
    assert provider.last_request is not None
    assert not {"temperature", "seed"} & provider.last_request.body.keys()
    assert provider.last_request.body["top_p"] == 0.5


def test_no_header_if_nothing_was_dropped(client: httpx2.Client) -> None:
    assert DROPPED_PARAMS not in client.post(CHAT, json=picky(top_p=0.5)).headers


@pytest.mark.parametrize(
    ("fields", "param"),
    [
        ({"logprobs": True}, "logprobs"),
        ({"tool_choice": "required"}, "tool_choice"),
        ({"messages": [USER, {"role": "assistant", "content": "It"}]}, "messages"),
    ],
)
@pytest.mark.parametrize("stream", [False, True])
def test_what_is_rejected_does_not_reach_the_provider(
    client: httpx2.Client,
    provider: FakeProvider,
    fields: dict[str, JsonValue],
    param: str,
    stream: bool,
) -> None:
    response = client.post(CHAT, json=picky(**fields, stream=stream))
    assert response.status_code == 400
    assert response.json()["error"]["param"] == param
    assert provider.stats.requests == 0


def test_strange_names_do_not_reach_the_header() -> None:
    """A caller can send fields with any name to a deployment that drops unknown ones."""
    assert _names(["a\r\nx: y", "é", "ok", "x" * 65]) == "ok, ..."
    assert _names(["a", "b"]) == "a, b"
    many = _names([f"field_{number}" for number in range(100_000)])
    assert many.endswith("field_49, ...")
