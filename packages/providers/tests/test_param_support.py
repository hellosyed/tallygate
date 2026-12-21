"""Parameters that a model does not take are left out or refused, never quietly."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tallygate.core.errors import InvalidRequestError
from tallygate.core.openai.base import to_json
from tallygate.core.openai.chat import ChatCompletionRequest
from tallygate.providers.param_support import Handling, ParamSupport, apply_support
from tallygate.testing.golden import canonical

if TYPE_CHECKING:
    from pydantic import JsonValue

ALLOW, DROP, REJECT = Handling.ALLOW, Handling.DROP, Handling.REJECT
USER: JsonValue = {"role": "user", "content": "hello"}
ASSISTANT: JsonValue = {"role": "assistant", "content": "It is"}
WEATHER: JsonValue = {"type": "function", "function": {"name": "weather"}}


def request(**fields: JsonValue) -> ChatCompletionRequest:
    return ChatCompletionRequest.model_validate({"model": "m", "messages": [USER], **fields})


def test_what_is_dropped_is_gone_and_reported() -> None:
    support = ParamSupport({"temperature": DROP, "seed": DROP, "top_p": DROP, "stop": DROP})
    asked = request(temperature=0.7, seed=5, stop=None, copy=1)
    kept, dropped = apply_support(asked, support)
    assert dropped == ["seed", "temperature"]
    assert canonical(to_json(kept)) == canonical({"model": "m", "messages": [USER], "copy": 1})
    assert kept.temperature is None
    assert asked.temperature == 0.7


def test_what_is_rejected_is_named() -> None:
    with pytest.raises(InvalidRequestError, match="'n'") as caught:
        apply_support(request(n=2), ParamSupport({"n": REJECT}))
    assert caught.value.param == "n"


def test_a_default_is_as_good_as_nothing() -> None:
    support = ParamSupport(others=REJECT)
    kept, dropped = apply_support(request(n=1, logprobs=False, x=None), support)
    assert (kept.model_fields_set, dropped) == ({"model", "messages"}, [])


@pytest.mark.parametrize("choice", ["required", WEATHER])
def test_forced_tool_choice(choice: JsonValue) -> None:
    asked = request(tool_choice=choice, tools=[WEATHER])
    with pytest.raises(InvalidRequestError, match="forced") as caught:
        apply_support(asked, ParamSupport({"forced_tool_choice": REJECT}))
    assert caught.value.param == "tool_choice"
    kept, dropped = apply_support(asked, ParamSupport({"forced_tool_choice": DROP}))
    assert (kept.tool_choice, dropped) == (None, ["forced_tool_choice"])
    assert kept.tools is not None


@pytest.mark.parametrize("choice", ["auto", "none"])
def test_other_tool_choices_force_nothing(choice: str) -> None:
    asked = request(tool_choice=choice)
    assert apply_support(asked, ParamSupport({"forced_tool_choice": REJECT})) == (asked, [])


def test_prefill() -> None:
    support = ParamSupport({"prefill": REJECT})
    with pytest.raises(InvalidRequestError, match="last message") as caught:
        apply_support(request(messages=[USER, ASSISTANT]), support)
    assert caught.value.param == "messages"
    assert apply_support(request(messages=[USER, ASSISTANT, USER]), support)[1] == []


def test_a_deployment_overrides_its_adapter() -> None:
    support = ParamSupport({"temperature": DROP, "n": REJECT}, others=DROP)
    changed = support.override({"temperature": ALLOW, "seed": ALLOW})
    kept, dropped = apply_support(request(temperature=1, seed=5, user="u"), changed)
    assert (kept.temperature, dropped) == (1, ["user"])
    assert changed.of("n") is REJECT


HARMLESS = [("temperature", None), ("n", 1), ("logprobs", False)]
fields = st.fixed_dictionaries(
    {},
    optional={
        "temperature": st.none() | st.floats(0.1, 0.9),
        "n": st.integers(1, 3),
        "seed": st.integers(min_value=2),
        "user": st.text(),
        "logprobs": st.booleans(),
    },
)
handling = st.dictionaries(
    st.sampled_from(["temperature", "n", "seed", "user", "logprobs"]), st.sampled_from(Handling)
)


@given(sent=fields, handling=handling, others=st.sampled_from(Handling))
def test_nothing_disappears_without_a_word(
    sent: dict[str, JsonValue], handling: dict[str, Handling], others: Handling
) -> None:
    """Whatever is missing afterwards was dropped by name, or had no meaning."""
    support = ParamSupport(handling, others)
    rejected = [
        name
        for name, value in sent.items()
        if support.of(name) is REJECT and (name, value) not in HARMLESS
    ]
    if rejected:
        with pytest.raises(InvalidRequestError) as caught:
            apply_support(request(**sent), support)
        assert caught.value.param in rejected
        return
    kept, dropped = apply_support(request(**sent), support)
    for name, value in sent.items():
        if name in kept.model_fields_set:
            assert support.of(name) is ALLOW
        elif name not in dropped:
            assert (name, value) in HARMLESS
