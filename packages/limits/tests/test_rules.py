"""Which limits a request falls under."""

from __future__ import annotations

import pytest

from tallygate.config.types import Scope
from tallygate.limits.rules import Rules

from .conftest import budget, gateway_key, rate_limit


@pytest.mark.parametrize(
    ("scope", "applies"),
    [
        (Scope(org=True), True),
        (Scope(team="search"), True),
        (Scope(team="checkout"), False),
        (Scope(project="checkout"), True),
        (Scope(project="search"), False),
        (Scope(route="chat"), True),
        (Scope(route="other"), False),
        (Scope(key="aaaaaaaa"), True),
        (Scope(key="bbbbbbbb"), False),
    ],
)
def test_scopes(scope: Scope, applies: bool) -> None:
    assert bool(Rules([rate_limit("one", scope)]).of(gateway_key(), "chat")) is applies
    assert bool(Rules(budgets=[budget("one", scope)]).of(gateway_key(), "chat")) is applies


def test_every_level_applies_at_once() -> None:
    names = ["org", "team", "project", "route", "key"]
    scopes = [
        Scope(org=True),
        Scope(team="search"),
        Scope(project="checkout"),
        Scope(route="chat"),
        Scope(key="aaaaaaaa"),
    ]
    both = list(zip(names, scopes, strict=True))
    rules = Rules([rate_limit(*one) for one in both], [budget(*one) for one in both])
    applying = rules.of(gateway_key(), "chat")
    assert [limit.name for limit in applying.rate_limits] == names
    assert [limit.name for limit in applying.budgets] == names


def test_a_limit_on_a_key_applies_to_the_keys_rotated_from_it() -> None:
    limit = rate_limit("one", Scope(key="aaaaaaaa"))
    rules = Rules([limit])
    rotated = gateway_key("cccccccc", "bbbbbbbb", "aaaaaaaa")
    assert rules.of(rotated, "chat").rate_limits == (limit,)


def test_a_limit_can_count_one_route_only() -> None:
    rules = Rules([rate_limit("one", Scope(team="search"), route="chat")])
    assert rules.of(gateway_key(), "chat")
    assert not rules.of(gateway_key(), "embeddings")
