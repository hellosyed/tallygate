"""Upper bounds on the tokens and the cost of a request (ADR 0010)."""

from __future__ import annotations

import json
from dataclasses import replace
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tallygate.core.money import (
    LongContext,
    Money,
    Pricing,
    TokenCounts,
    Unpriced,
    attempt_cost,
)
from tallygate.core.openai.chat import ChatCompletionRequest
from tallygate.limits.estimate import (
    IMAGE_TOKENS,
    TOOLS_TOKENS,
    Estimate,
    Uses,
    estimate_chat,
    estimate_embedding,
    estimate_text,
    highest_cost,
)

if TYPE_CHECKING:
    from pydantic import JsonValue


def usd(amount: str) -> Money:
    return Money.from_usd(Decimal(amount))


def chat(content: JsonValue, **fields: JsonValue) -> Estimate:
    asked: JsonValue = {
        "model": "chat",
        "messages": [{"role": "user", "content": content}],
        **fields,
    }
    body = json.dumps(asked, ensure_ascii=False).encode()
    return estimate_chat(ChatCompletionRequest.model_validate_json(body), body)


@pytest.mark.parametrize(
    ("text", "tokens"), [("", 0), ("a", 1), ("four", 2), ("æ", 2), ("你好", 6), ("ok 👋", 6)]
)
def test_text(text: str, tokens: int) -> None:
    assert estimate_text(text.encode()) == tokens


def test_the_whole_request_counts() -> None:
    """Whatever a provider reads: instructions, tools, schemas and fields without a model."""
    plain = chat("hello").input
    schema: JsonValue = {"type": "json_schema", "json_schema": {"name": "x" * 1000}}
    assert chat("hello", response_format=schema).input > plain + 500
    assert chat("hello", unknown="x" * 1000).input > plain + 500
    tool: JsonValue = {"type": "function", "function": {"name": "f"}}
    assert chat("hello", tools=[tool]).input > plain + TOOLS_TOKENS


def test_token_arrays_count_at_least_once_for_each_token() -> None:
    body = json.dumps({"input": [[1] * 500, [70_000] * 500]}, separators=(",", ":")).encode()
    assert estimate_embedding(body).input >= 1000


@pytest.mark.parametrize(
    "url", ["https://example.com/a.png", "data:image/png;base64," + "A" * 99_999]
)
def test_an_image_counts_the_same_however_it_is_sent(url: str) -> None:
    image: JsonValue = {"type": "image_url", "image_url": {"url": url}}
    assert IMAGE_TOKENS < chat([image]).input < IMAGE_TOKENS + 100


@pytest.mark.parametrize(
    ("part", "is_whole"),
    [
        ({"type": "text", "text": "hello"}, True),
        ({"type": "input_audio", "input_audio": {"data": "AAAA", "format": "wav"}}, True),
        ({"type": "file", "file": {"file_data": "data:application/pdf;base64,AAAA"}}, True),
        ({"type": "file", "file": {"file_id": "file-1"}}, False),
        ({"type": "video_url", "video_url": {"url": "https://example.com"}}, False),
    ],
)
def test_what_is_only_named_cannot_be_counted(part: JsonValue, is_whole: bool) -> None:
    estimate = chat([part])
    assert estimate.is_whole is is_whole
    assert estimate.input_for(None) == (estimate.input if is_whole else None)
    assert estimate.input_for(10**9) == (estimate.input if is_whole else 10**9)


def test_the_context_window_is_the_most() -> None:
    estimate = chat("x" * 10_000)
    assert estimate.input > 5000
    assert estimate.input_for(4000) == 4000


@pytest.mark.parametrize(
    ("fields", "output"),
    [
        ({}, 1000),
        ({"max_tokens": 0}, 1000),
        ({"max_tokens": 50}, 50),
        ({"max_completion_tokens": 60}, 60),
        ({"max_tokens": 50, "max_completion_tokens": 60}, 60),
        ({"max_tokens": 5000}, 5000),
        ({"n": 3}, 3000),
        ({"n": 3, "max_tokens": 50}, 150),
    ],
)
def test_output(fields: dict[str, JsonValue], output: int) -> None:
    assert chat("hello", **fields).output_for(1000) == output


def test_embeddings_have_no_output() -> None:
    assert estimate_embedding(b'{"input":"hello"}').output_for(None) == 0


def test_what_has_a_price_of_its_own() -> None:
    assert chat("hello").uses == Uses()
    audio: JsonValue = {"type": "input_audio", "input_audio": {"data": "AAAA", "format": "wav"}}
    assert chat([audio]).uses == Uses(audio_input=True)
    speaking = chat("hello", modalities=["text", "audio"], service_tier="flex").uses
    assert speaking == Uses(audio_input=True, audio_output=True, service_tier="flex")
    assert chat("hello", prompt_cache_retention="24h").uses.long_cache
    assert not chat("hello", prompt_cache_retention="in_memory").uses.long_cache
    for ttl, is_long in (("5m", False), ("1h", True)):
        marked: JsonValue = {
            "type": "text",
            "text": "hello",
            "cache_control": {"type": "ephemeral", "ttl": ttl},
        }
        assert chat([marked]).uses.long_cache is is_long


PLAIN = Pricing(input_per_mtok=usd("2"), output_per_mtok=usd("10"))


def cost(pricing: Pricing, uses: Uses | None = None, size: int = 1_000_000) -> Money | Unpriced:
    return highest_cost(pricing, uses or Uses(), input_tokens=size, output=1_000_000)


def test_the_dearest_kind_of_input() -> None:
    assert cost(PLAIN) == usd("12")
    assert cost(replace(PLAIN, cached_input_per_mtok=usd("0.2"))) == usd("12")
    assert cost(replace(PLAIN, cache_write_per_mtok=usd("2.5"))) == usd("12.5")
    long = replace(PLAIN, cache_write_long_per_mtok=usd("4"))
    assert cost(long) == usd("12")
    assert cost(long, Uses(long_cache=True)) == usd("14")
    assert isinstance(cost(PLAIN, Uses(long_cache=True)), Unpriced)


def test_audio_needs_a_price() -> None:
    uses = Uses(audio_input=True, audio_output=True)
    assert isinstance(cost(PLAIN, uses), Unpriced)
    priced = replace(PLAIN, audio_input_per_mtok=usd("40"), audio_output_per_mtok=usd("80"))
    assert cost(priced) == usd("12")
    assert cost(priced, uses) == usd("120")


def test_long_prompts() -> None:
    above = Pricing(input_per_mtok=usd("4"), output_per_mtok=usd("15"))
    pricing = replace(PLAIN, long_context=LongContext(above_input_tokens=200_000, pricing=above))
    assert cost(pricing) == usd("19")
    assert cost(pricing, size=200_000) == usd("10.4")
    unknown = replace(PLAIN, long_context=LongContext(above_input_tokens=200_000, pricing=None))
    assert isinstance(cost(unknown), Unpriced)
    assert cost(unknown, size=200_000) == usd("10.4")


@pytest.mark.parametrize(
    ("asked", "expected"),
    [
        (None, "24"),
        ("auto", "24"),
        ("default", "12"),
        ("flex", "12"),
        ("priority", "24"),
        ("scale", None),
    ],
)
def test_service_tiers(asked: str | None, expected: str | None) -> None:
    pricing = replace(
        PLAIN,
        service_tiers={
            "flex": Pricing(input_per_mtok=usd("1"), output_per_mtok=usd("5")),
            "priority": Pricing(input_per_mtok=usd("4"), output_per_mtok=usd("20")),
        },
    )
    found = cost(pricing, Uses(service_tier=asked))
    assert isinstance(found, Unpriced) if expected is None else found == usd(expected)


prices = st.integers(0, 10**8).map(Money)
rates = st.builds(
    Pricing,
    input_per_mtok=prices,
    output_per_mtok=prices,
    cached_input_per_mtok=st.none() | prices,
    cache_write_per_mtok=st.none() | prices,
    cache_write_long_per_mtok=prices,
    audio_input_per_mtok=prices,
    audio_output_per_mtok=prices,
    per_request=prices,
)
counts = st.integers(0, 10**6)


@given(
    base=rates,
    above=rates,
    threshold=st.integers(1, 10**6),
    flex=rates,
    tier=st.sampled_from([None, "flex"]),
    used=st.builds(
        TokenCounts,
        uncached_input=counts,
        cached_input=counts,
        cache_write=counts,
        cache_write_long=counts,
        audio_input=counts,
        output=counts,
        audio_output=counts,
    ),
    spare=st.tuples(counts, counts),
)
def test_nothing_within_the_bounds_costs_more(
    base: Pricing,
    above: Pricing,
    threshold: int,
    flex: Pricing,
    tier: str | None,
    used: TokenCounts,
    spare: tuple[int, int],
) -> None:
    pricing = replace(
        base,
        long_context=LongContext(above_input_tokens=threshold, pricing=above),
        service_tiers={"flex": flex},
    )
    highest = highest_cost(
        pricing,
        Uses(audio_input=True, audio_output=True, long_cache=True),
        input_tokens=used.input + spare[0],
        output=used.output + used.audio_output + spare[1],
    )
    actual = attempt_cost(pricing, used, service_tier=tier)
    assert isinstance(highest, Money)
    assert isinstance(actual, Money)
    assert actual <= highest
