"""Conversations and answers without tools, through the adapter for Anthropic."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from tallygate.core.errors import ErrorClass, InvalidRequestError, UpstreamError
from tallygate.core.openai.chat import ChatCompletion
from tallygate.providers.anthropic.adapter import AnthropicAdapter
from tallygate.providers.anthropic.response import decode_message
from tallygate.providers.param_support import Handling, apply_support
from tallygate.providers.registry import adapter_type
from tallygate.testing.golden import canonical
from tallygate.testing.upstream import (
    DEPLOYMENT,
    NOW,
    TIMEOUTS,
    CannedClient,
    adapter,
    chat_request,
)

if TYPE_CHECKING:
    from pydantic import JsonValue

pytestmark = pytest.mark.anyio

SMILEY = "iVBORw0KGgo="


def text(words: str) -> dict[str, JsonValue]:
    return {"type": "text", "text": words}


def user(content: JsonValue = "hello") -> dict[str, JsonValue]:
    return {"role": "user", "content": content}


def system(content: JsonValue = "be brief") -> dict[str, JsonValue]:
    return {"role": "system", "content": content}


def assistant(content: JsonValue = "hi", **more: JsonValue) -> dict[str, JsonValue]:
    return {"role": "assistant", "content": content, **more}


def message(*content: JsonValue, **fields: JsonValue) -> dict[str, JsonValue]:
    """An answer from Anthropic."""
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-x",
        "content": list(content) or [text("hi")],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 3, "output_tokens": 2},
        **fields,
    }


async def sent(
    *messages: JsonValue, claude: str = "claude-opus-5-5", **fields: JsonValue
) -> dict[str, JsonValue]:
    """What Anthropic receives for an OpenAI request."""
    client = CannedClient.json(message())
    deployment = replace(DEPLOYMENT, model=claude)
    await adapter(AnthropicAdapter, client).chat(
        chat_request(*messages, **fields), deployment, size=0
    )
    return client.last_body


async def answer(body: JsonValue) -> ChatCompletion:
    result = await adapter(AnthropicAdapter, CannedClient.json(body)).chat(
        chat_request(), DEPLOYMENT, size=0
    )
    completion = ChatCompletion.model_validate_json(result.body)
    assert completion.usage == result.usage
    return completion


# Requests


async def test_the_request() -> None:
    client = CannedClient.json(message())
    await adapter(AnthropicAdapter, client).chat(chat_request(system(), user()), DEPLOYMENT, size=0)
    request = client.requests[0]
    assert (request.method, request.url) == ("POST", "https://host/v1/messages")
    assert request.headers == {
        "x-api-key": "secret",
        "anthropic-version": "2026-10-21",
        "Content-Type": "application/json",
    }
    assert canonical(request.body) == canonical(
        {
            "model": "upstream-model",
            "max_tokens": 1000,
            "system": [text("be brief")],
            "messages": [user()],
        }
    )


async def test_it_is_installed_and_the_version_can_be_chosen() -> None:
    assert adapter_type("anthropic") is AnthropicAdapter
    client = CannedClient.json(message())
    older = adapter(AnthropicAdapter, client, api_version="2023-06-01", credential="")
    await older.chat(chat_request(), DEPLOYMENT, size=0)
    assert client.requests[0].headers["anthropic-version"] == "2023-06-01"
    assert "x-api-key" not in client.requests[0].headers


async def test_the_output_limit() -> None:
    """Anthropic requires one, so it comes from the deployment if the caller has none."""
    assert (await sent(user(), max_tokens=5))["max_tokens"] == 5
    assert (await sent(user(), max_tokens=5, max_completion_tokens=7))["max_tokens"] == 7
    assert (await sent(user()))["max_tokens"] == 1000


async def test_parameters_with_another_name() -> None:
    body = await sent(user(), stop="END", reasoning_effort="high")
    assert body["stop_sequences"] == ["END"]
    assert body["output_config"] == {"effort": "high"}
    assert (await sent(user(), stop=["a", "b"]))["stop_sequences"] == ["a", "b"]
    assert (await sent(user(), reasoning_effort="none"))["output_config"] == {"effort": "low"}


async def test_structured_output() -> None:
    schema: JsonValue = {"type": "object", "properties": {}, "additionalProperties": False}
    wanted: JsonValue = {"type": "json_schema", "json_schema": {"name": "n", "schema": schema}}
    body = await sent(user(), response_format=wanted)
    assert body["output_config"] == {"format": {"type": "json_schema", "schema": schema}}
    assert "output_config" not in await sent(user(), response_format={"type": "text"})
    with pytest.raises(InvalidRequestError, match="json_schema"):
        await sent(user(), response_format={"type": "json_object"})
    with pytest.raises(InvalidRequestError, match="needs a schema"):
        await sent(user(), response_format={"type": "json_schema", "json_schema": {"name": "n"}})


async def test_images() -> None:
    url = "https://example.com/a.png"
    body = await sent(
        user(
            [
                text("what is this?"),
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{SMILEY}"}},
                {"type": "image_url", "image_url": {"url": url, "detail": "low"}},
            ]
        )
    )
    inline: JsonValue = {"type": "base64", "media_type": "image/png", "data": SMILEY}
    assert body["messages"] == [
        user(
            [
                text("what is this?"),
                {"type": "image", "source": inline},
                {"type": "image", "source": {"type": "url", "url": url}},
            ]
        )
    ]


async def test_cache_control_is_kept() -> None:
    marker: JsonValue = {"type": "ephemeral"}
    body = await sent(system([{**text("long"), "cache_control": marker}]), user())
    assert body["system"] == [{**text("long"), "cache_control": marker}]


@pytest.mark.parametrize(
    ("said", "param"),
    [
        (user([{"type": "input_audio", "input_audio": {}}]), "messages[1].content[0].type"),
        (
            user([text("a"), {"type": "image_url", "image_url": {"url": "ftp://x"}}]),
            "messages[1].content[1].image_url.url",
        ),
        (
            user([{"type": "image_url", "image_url": {"url": "data:text/plain;base64,aa"}}]),
            "messages[1].content[0].image_url.url",
        ),
        ({"role": "function", "name": "f", "content": "x"}, "messages[1].role"),
        (assistant(function_call={"name": "f", "arguments": ""}), "messages[1].function_call"),
    ],
)
async def test_what_claude_cannot_read(said: JsonValue, param: str) -> None:
    with pytest.raises(InvalidRequestError, match=r"Claude|image") as caught:
        await sent(user(), said)
    assert caught.value.param == param


async def test_only_instructions_are_not_a_conversation() -> None:
    with pytest.raises(InvalidRequestError, match="at least one message"):
        await sent(system())


# Instructions from the system


async def test_instructions_at_the_beginning() -> None:
    developer: JsonValue = {"role": "developer", "content": [text("in German"), text("")]}
    body = await sent(system(), developer, user())
    assert body["system"] == [text("be brief"), text("in German")]


async def test_later_instructions_stay_where_they_are() -> None:
    """Moving them to the beginning would invalidate what Claude thought before them."""
    body = await sent(user(), assistant(), user("more"), system("in German"))
    assert "system" not in body
    assert body["messages"] == [
        user(),
        assistant([text("hi")]),
        user("more"),
        system([text("in German")]),
    ]


async def test_later_instructions_move_to_the_end_of_the_turn() -> None:
    """The only place where Anthropic allows them."""
    body = await sent(user("a"), system("1"), user("b"), system("2"), assistant(), user("c"))
    assert body["messages"] == [
        user("a"),
        user("b"),
        system([text("1"), text("2")]),
        assistant([text("hi")]),
        user("c"),
    ]


async def test_instructions_without_anything_from_the_user() -> None:
    body = await sent(user(), assistant(), system("go on"))
    assert body["messages"] == [user(), assistant([text("hi")]), user([text("go on")])]


@pytest.mark.parametrize(
    ("model", "takes_them_later"),
    [
        ("claude-sonnet-5", False),
        ("claude-opus-4-7", False),
        ("claude-haiku-4-5-20251001", False),
        ("claude-3-5-sonnet-20241022", False),
        ("claude-opus-4-8", True),
        ("claude-sonnet-5-5", True),
        ("claude-haiku-5-5", True),
        ("claude-something-new", True),
    ],
)
async def test_older_models_only_take_instructions_first(
    model: str, takes_them_later: bool
) -> None:
    body = await sent(user(), system(), claude=model)
    assert ("system" not in body) is takes_them_later


async def test_empty_messages_from_the_assistant_are_left_out() -> None:
    body = await sent(user("a"), assistant(""), user("b"), assistant(None), user("c"))
    assert body["messages"] == [user("a"), user("b"), user("c")]


async def test_a_refusal_is_part_of_the_conversation() -> None:
    body = await sent(user("a"), assistant(None, refusal="No."), user("b"))
    assert body["messages"] == [user("a"), assistant([text("No.")]), user("b")]


# Answers


async def test_an_answer() -> None:
    usage: JsonValue = {
        "input_tokens": 3,
        "cache_creation_input_tokens": 10,
        "cache_read_input_tokens": 100,
        "output_tokens": 20,
        "output_tokens_details": {"thinking_tokens": 15},
    }
    completion = await answer(message(text("Hello"), text(" there"), usage=usage))
    assert completion.model_dump(exclude_unset=True) == {
        "id": "msg_1",
        "object": "chat.completion",
        "created": int(NOW.timestamp()),
        "model": "claude-x",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "Hello there", "refusal": None},
                "logprobs": None,
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 113,
            "completion_tokens": 20,
            "total_tokens": 133,
            "prompt_tokens_details": {"cached_tokens": 100, "cache_write_tokens": 10},
            "completion_tokens_details": {"reasoning_tokens": 15},
        },
    }
    assert completion.usage is not None
    counts = completion.usage.token_counts()
    assert (counts.uncached_input, counts.cached_input, counts.cache_write) == (3, 100, 10)


async def test_cache_writes_that_are_kept_for_an_hour() -> None:
    usage: JsonValue = {
        "input_tokens": 3,
        "cache_creation_input_tokens": 10,
        "cache_creation": {"ephemeral_5m_input_tokens": 4, "ephemeral_1h_input_tokens": 6},
        "output_tokens": 20,
    }
    completion = await answer(message(text("Hello"), usage=usage))
    assert completion.usage is not None
    counts = completion.usage.token_counts()
    assert (counts.uncached_input, counts.cache_write, counts.cache_write_long) == (3, 4, 6)


@pytest.mark.parametrize(
    ("reported", "expected"), [(None, None), ("standard", None), ("priority", "priority")]
)
def test_the_service_tier(reported: str | None, expected: str | None) -> None:
    usage: JsonValue = {"input_tokens": 3, "output_tokens": 20, "service_tier": reported}
    body = json.dumps(message(text("Hello"), usage=usage)).encode()
    assert decode_message(body, 0).service_tier == expected


@pytest.mark.parametrize(
    ("stop_reason", "expected"),
    [
        ("end_turn", "stop"),
        ("stop_sequence", "stop"),
        ("max_tokens", "length"),
        ("model_context_window_exceeded", "length"),
        ("tool_use", "tool_calls"),
        ("refusal", "content_filter"),
        ("something_new", "stop"),
    ],
)
async def test_stop_reasons(stop_reason: str, expected: str) -> None:
    completion = await answer(message(stop_reason=stop_reason))
    assert completion.choices[0].finish_reason == expected


async def test_a_paused_turn_is_a_failure_of_the_provider() -> None:
    with pytest.raises(UpstreamError) as caught:
        await answer(message(stop_reason="pause_turn"))
    assert caught.value.error_class is ErrorClass.SERVER_ERROR


async def test_a_refusal() -> None:
    details: JsonValue = {"type": "refusal", "category": "cyber", "explanation": "Not this."}
    body = message(stop_reason="refusal", stop_details=details)
    body["content"] = []
    said = (await answer(body)).choices[0].message
    assert (said.content, said.refusal) == (None, "Not this.")
    del body["stop_details"]
    assert (await answer(body)).choices[0].message.refusal


@pytest.mark.parametrize(
    ("status", "kind", "expected"),
    [
        (400, "invalid_request_error", ErrorClass.BAD_REQUEST),
        (401, "authentication_error", ErrorClass.AUTH_ERROR),
        (402, "billing_error", ErrorClass.AUTH_ERROR),
        (403, "permission_error", ErrorClass.AUTH_ERROR),
        (404, "not_found_error", ErrorClass.SERVER_ERROR),
        (409, "conflict_error", ErrorClass.SERVER_ERROR),
        (413, "request_too_large", ErrorClass.BAD_REQUEST),
        (429, "rate_limit_error", ErrorClass.RATE_LIMITED),
        (500, "api_error", ErrorClass.SERVER_ERROR),
        (504, "timeout_error", ErrorClass.TIMEOUT),
        (529, "overloaded_error", ErrorClass.OVERLOADED),
        (529, "something_new", ErrorClass.OVERLOADED),
    ],
)
async def test_errors(status: int, kind: str, expected: ErrorClass) -> None:
    body: JsonValue = {"type": "error", "error": {"type": kind, "message": "because"}}
    client = CannedClient.json(body, status)
    with pytest.raises(UpstreamError) as caught:
        await adapter(AnthropicAdapter, client).chat(chat_request(), DEPLOYMENT, size=0)
    assert caught.value.error_class is expected
    assert (caught.value.message == "because") is (expected is ErrorClass.BAD_REQUEST)


async def test_a_prompt_that_is_too_long() -> None:
    message = "prompt is too long: 300000 tokens > 200000 maximum"
    body: JsonValue = {"error": {"type": "invalid_request_error", "message": message}}
    with pytest.raises(UpstreamError, match="300000") as caught:
        await adapter(AnthropicAdapter, CannedClient.json(body, 400)).chat(
            chat_request(), DEPLOYMENT, size=0
        )
    assert caught.value.error_class is ErrorClass.CONTEXT_LENGTH


async def test_the_models_of_an_account() -> None:
    client = CannedClient.json({"data": [{"type": "model", "id": "claude-x"}], "has_more": False})
    assert await adapter(AnthropicAdapter, client).list_models(TIMEOUTS) == ["claude-x"]


# Parameters


async def test_what_is_dropped_by_default() -> None:
    asked = chat_request(
        temperature=0.7,
        top_p=0.9,
        seed=1,
        user="someone@example.com",
        logit_bias={"5": 1},
        x_unknown=1,
        max_tokens=5,
        reasoning_effort="low",
        n=1,
        logprobs=False,
    )
    kept, dropped = apply_support(asked, AnthropicAdapter.param_support)
    assert dropped == ["logit_bias", "seed", "temperature", "top_p", "user", "x_unknown"]
    assert kept.model_fields_set == {"model", "messages", "max_tokens", "reasoning_effort"}


@pytest.mark.parametrize(
    ("fields", "param"),
    [
        ({"n": 2}, "n"),
        ({"logprobs": True}, "logprobs"),
        ({"functions": []}, "functions"),
        ({"modalities": ["text", "audio"]}, "modalities"),
        ({"web_search_options": {}}, "web_search_options"),
        ({"tool_choice": "required"}, "tool_choice"),
        ({"messages": [user(), assistant("It is")]}, "messages"),
    ],
)
async def test_what_is_rejected_by_default(fields: dict[str, JsonValue], param: str) -> None:
    asked = chat_request().model_validate({"model": "m", "messages": [user()], **fields})
    with pytest.raises(InvalidRequestError) as caught:
        apply_support(asked, AnthropicAdapter.param_support)
    assert caught.value.param == param


async def test_what_a_deployment_allows_is_sent() -> None:
    support = AnthropicAdapter.param_support.override(
        dict.fromkeys(["temperature", "top_k", "user", "prefill"], Handling.ALLOW)
    )
    thinking: JsonValue = {"type": "adaptive", "display": "summarized"}
    asked, dropped = apply_support(
        chat_request(
            user(), assistant("It is"), temperature=0.7, top_k=5, user="u-1", thinking=thinking
        ),
        support,
    )
    assert dropped == []
    client = CannedClient.json(message())
    await adapter(AnthropicAdapter, client).chat(asked, DEPLOYMENT, size=0)
    body = client.last_body
    assert (body["temperature"], body["top_k"]) == (0.7, 5)
    assert body["metadata"] == {"user_id": "u-1"}
    assert body["thinking"] == thinking
    assert body["messages"] == [user(), assistant([text("It is")])]
