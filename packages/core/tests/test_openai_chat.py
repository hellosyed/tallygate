from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from tallygate.core.money import TokenCounts
from tallygate.core.openai.base import to_json
from tallygate.core.openai.chat import (
    AssistantMessage,
    ChatCompletion,
    ChatCompletionRequest,
    CompletionUsage,
    FunctionTool,
    ImagePart,
    JsonSchemaFormat,
    NamedToolChoice,
    OtherPart,
    OtherTool,
    PromptTokensDetails,
    TextPart,
    ToolMessage,
    UserMessage,
)

if TYPE_CHECKING:
    from pydantic import JsonValue


def request(**fields: JsonValue) -> ChatCompletionRequest:
    body = {"model": "m", "messages": [{"role": "user", "content": "hi"}], **fields}
    return ChatCompletionRequest.model_validate_json(json.dumps(body))


def user_parts(*parts: JsonValue) -> list[object]:
    message = request(messages=[{"role": "user", "content": list(parts)}]).messages[0]
    assert isinstance(message, UserMessage)
    assert isinstance(message.content, list)
    return list(message.content)


class TestNothingIsConverted:
    def test_numbers_keep_their_form(self) -> None:
        assert b'"temperature":1,' in to_json(request(temperature=1, top_p=1.0))
        assert b'"top_p":1.0' in to_json(request(temperature=1, top_p=1.0))

    def test_null_and_absent_stay_different(self) -> None:
        assert b"max_tokens" not in to_json(request())
        assert b'"max_tokens":null' in to_json(request(max_tokens=None))

    def test_no_default_is_added(self) -> None:
        """Newer OpenAI models reject an explicit `n`, even `n=1`."""
        assert json.loads(to_json(request())) == {
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
        }

    @pytest.mark.parametrize(
        "fields",
        [
            {"temperature": "1"},
            {"temperature": True},
            {"stream": "true"},
            {"max_tokens": "5"},
            {"max_tokens": 5.5},
            {"model": 5},
        ],
        ids=str,
    )
    def test_wrong_types_are_refused(self, fields: dict[str, JsonValue]) -> None:
        with pytest.raises(ValidationError):
            request(**fields)

    def test_nan_is_refused_or_sent_on_but_never_becomes_null(self) -> None:
        with pytest.raises(ValidationError):
            request(temperature=float("nan"))
        assert b'"x":NaN' in to_json(request(x=float("nan")))


class TestRequest:
    @pytest.mark.parametrize(
        "fields",
        [{"max_tokens": -1}, {"max_completion_tokens": -1}, {"n": 0}, {"messages": []}],
        ids=str,
    )
    def test_impossible_limits_are_refused(self, fields: dict[str, JsonValue]) -> None:
        """A negative output limit would make the cost of a request negative."""
        with pytest.raises(ValidationError):
            request(**fields)

    def test_unknown_roles_are_refused(self) -> None:
        with pytest.raises(ValidationError, match="role"):
            request(messages=[{"role": "root", "content": "hi"}])

    def test_messages_are_typed(self) -> None:
        call: JsonValue = {
            "id": "c",
            "type": "function",
            "function": {"name": "f", "arguments": "{}"},
        }
        parsed = request(
            messages=[
                {"role": "assistant", "tool_calls": [call]},
                {"role": "tool", "tool_call_id": "c", "content": "ok"},
            ]
        )
        assistant, tool = parsed.messages
        assert isinstance(assistant, AssistantMessage)
        assert isinstance(tool, ToolMessage)
        assert assistant.content is None
        assert tool.tool_call_id == "c"

    def test_known_parts_are_typed_and_others_are_kept(self) -> None:
        text, image, video = user_parts(
            {"type": "text", "text": "a"},
            {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
            {"type": "video_url", "video_url": {"url": "https://example.com/a.mp4"}},
        )
        assert isinstance(text, TextPart)
        assert isinstance(image, ImagePart)
        assert isinstance(video, OtherPart)
        assert video.type == "video_url"

    @pytest.mark.parametrize(
        "part",
        [{"type": "text"}, {"type": "image_url", "image_url": "x"}, {"text": "no type"}, "text"],
        ids=str,
    )
    def test_a_known_part_with_the_wrong_shape_is_an_error(self, part: JsonValue) -> None:
        """Otherwise "other" would be a way around every check on known parts."""
        with pytest.raises(ValidationError):
            user_parts(part)

    def test_tools_and_choices_are_typed(self) -> None:
        parsed = request(
            tools=[{"type": "function", "function": {"name": "f"}}, {"type": "browser"}],
            tool_choice={"type": "function", "function": {"name": "f"}},
            response_format={"type": "json_schema", "json_schema": {"name": "s", "schema": {}}},
        )
        assert parsed.tools is not None
        assert [type(tool) for tool in parsed.tools] == [FunctionTool, OtherTool]
        assert isinstance(parsed.tool_choice, NamedToolChoice)
        assert isinstance(parsed.response_format, JsonSchemaFormat)
        assert parsed.response_format.json_schema.schema_ == {}
        assert request(tool_choice="auto").tool_choice == "auto"

    def test_models_built_in_code_encode_the_same_way(self) -> None:
        built = ChatCompletionRequest(
            model="m", messages=[UserMessage(role="user", content="hi")], stream=True
        )
        assert built == request(stream=True)
        assert to_json(built) == to_json(request(stream=True))

    def test_a_changed_copy_keeps_everything_else(self) -> None:
        """How the data plane swaps the alias for the provider's model name."""
        original = request(top_k=40, stop=None)
        changed = json.loads(to_json(original.model_copy(update={"model": "upstream"})))
        assert changed == {**json.loads(to_json(original)), "model": "upstream"}


class TestUsage:
    def test_cached_and_written_tokens_are_part_of_the_prompt(self) -> None:
        """The example from OpenAI's prompt caching guide: 12000 - 4000 - 7000 = 1000."""
        usage = CompletionUsage(
            prompt_tokens=12_000,
            completion_tokens=500,
            total_tokens=12_500,
            prompt_tokens_details=PromptTokensDetails(
                cached_tokens=4_000, cache_write_tokens=7_000
            ),
        )
        assert usage.token_counts() == TokenCounts(
            uncached_input=1_000, cached_input=4_000, cache_write=7_000, output=500
        )

    @pytest.mark.parametrize("details", [None, PromptTokensDetails(cached_tokens=None)])
    def test_missing_details_mean_no_caching(self, details: PromptTokensDetails | None) -> None:
        usage = CompletionUsage(
            prompt_tokens=10, completion_tokens=2, total_tokens=12, prompt_tokens_details=details
        )
        assert usage.token_counts() == TokenCounts(uncached_input=10, output=2)

    def test_impossible_details_are_charged_and_not_refused(self) -> None:
        """The provider has already billed, so failing here would lose the cost."""
        usage = CompletionUsage(
            prompt_tokens=10,
            completion_tokens=0,
            total_tokens=10,
            prompt_tokens_details=PromptTokensDetails(cached_tokens=8, cache_write_tokens=8),
        )
        assert usage.token_counts() == TokenCounts(cached_input=8, cache_write=8)

    def test_audio_is_counted_apart_from_text(self) -> None:
        usage = CompletionUsage.model_validate(
            {
                "prompt_tokens": 1_000,
                "completion_tokens": 300,
                "total_tokens": 1_300,
                "prompt_tokens_details": {"cached_tokens": 100, "audio_tokens": 600},
                "completion_tokens_details": {"audio_tokens": 200, "reasoning_tokens": 50},
            }
        )
        assert usage.token_counts() == TokenCounts(
            uncached_input=300, cached_input=100, audio_input=600, output=100, audio_output=200
        )


def test_responses_accept_values_added_later() -> None:
    body = {
        "id": "1",
        "object": "chat.completion",
        "created": 1,
        "model": "m",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "hi"},
                "finish_reason": "invented_tomorrow",
            }
        ],
    }
    parsed = ChatCompletion.model_validate_json(json.dumps(body))
    assert parsed.choices[0].finish_reason == "invented_tomorrow"
    assert parsed.usage is None
