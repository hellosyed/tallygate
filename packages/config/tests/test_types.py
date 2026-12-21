from __future__ import annotations

import json
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import TypeAdapter, ValidationError

from tallygate.config.types import Name, Scope, Usd
from tallygate.core.money import Money

usd: TypeAdapter[Money] = TypeAdapter(Usd)
name: TypeAdapter[str] = TypeAdapter(Name)
scope = TypeAdapter(Scope)

amounts = st.integers(min_value=0, max_value=10**15).map(Money)


class TestUsd:
    @given(amounts)
    def test_a_number_read_as_a_float_is_still_exact(self, amount: Money) -> None:
        """The claim in ADR 0008: a float holds every amount up to a billion dollars."""
        assert usd.validate_python(float(amount.usd)) == amount
        assert usd.validate_python(json.loads(f"{amount.usd:f}")) == amount

    @given(amounts)
    def test_strings_round_trip(self, amount: Money) -> None:
        written = usd.dump_python(amount, mode="json")
        assert isinstance(written, str)
        assert usd.validate_python(written) == usd.validate_python(amount) == amount

    @pytest.mark.parametrize(
        ("micros", "text"), [(0, "0"), (2_500_000_000, "2500"), (150_000, "0.15"), (1, "0.000001")]
    )
    def test_amounts_are_written_without_padding(self, micros: int, text: str) -> None:
        assert usd.dump_python(Money(micros), mode="json") == text

    @pytest.mark.parametrize(
        "value",
        [
            -1,
            "-1",
            True,
            None,
            0.0000001,
            "0.0000001",
            1_000_000_000.5,
            1e300,
            float("nan"),
            "1e3",
            "1_000",
            " 1",
            "$1",
            "",
            Decimal(1),
            Money(-1),
        ],
        ids=repr,
    )
    def test_anything_else_is_refused(self, value: object) -> None:
        with pytest.raises(ValidationError):
            usd.validate_python(value)


@pytest.mark.parametrize("value", ["a", "chat-default", "gpt-4.1", "0", "a" * 63])
def test_names(value: str) -> None:
    assert name.validate_python(value) == value


@pytest.mark.parametrize("value", ["", "A", "-a", "a-", "a.", "a b", "a/b", "a\n", "a" * 64, 1])
def test_other_names_are_refused(value: object) -> None:
    with pytest.raises(ValidationError):
        name.validate_python(value)


@pytest.mark.parametrize(
    "value",
    [{"org": True}, {"team": "a"}, {"project": "a"}, {"route": "a"}, {"key": "aB3dE6gH"}],
    ids=str,
)
def test_a_scope_names_one_thing(value: dict[str, object]) -> None:
    assert scope.validate_python(value).model_dump(exclude_none=True) == value


@pytest.mark.parametrize(
    "value",
    [
        {},
        {"team": None},
        {"team": "a", "project": "b"},
        {"org": False},
        {"org": "acme"},
        {"key": "short"},
        {"user": "a"},
    ],
    ids=str,
)
def test_other_scopes_are_refused(value: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        scope.validate_python(value)
