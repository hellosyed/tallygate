"""The order a route's targets are tried in (ADR 0023)."""

from __future__ import annotations

import random
from collections import Counter
from itertools import cycle

import pytest

from tallygate.config.documents import RouteSpec, Target
from tallygate.config.order import in_order


def route(strategy: str, *targets: tuple[str, int]) -> RouteSpec:
    field = "priority" if strategy == "priority" else "weight"
    return RouteSpec.model_validate(
        {
            "strategy": strategy,
            "targets": [{"deployment": name, field: number} for name, number in targets],
        }
    )


def names(targets: list[Target]) -> list[str]:
    return [target.deployment for target in targets]


def never() -> float:
    raise AssertionError("priority needs no randomness")


def test_priority_goes_lowest_first_and_keeps_ties_as_listed() -> None:
    spec = route("priority", ("c", 3), ("a", 1), ("b2", 2), ("b1", 2))
    assert names(in_order(spec, never)) == ["a", "b2", "b1", "c"]


def test_weighted_puts_every_target_in_the_order() -> None:
    spec = route("weighted", ("a", 1), ("b", 1), ("c", 1))
    draws = random.Random(1).random  # noqa: S311
    for _ in range(20):
        assert sorted(names(in_order(spec, draws))) == ["a", "b", "c"]


def test_weighted_follows_the_draws() -> None:
    spec = route("weighted", ("a", 1), ("b", 1))
    assert names(in_order(spec, cycle([0.9, 0.1]).__next__)) == ["a", "b"]
    assert names(in_order(spec, cycle([0.1, 0.9]).__next__)) == ["b", "a"]


@pytest.mark.parametrize("weights", [(3, 1), (1, 1), (1, 9)])
def test_weighted_shares_follow_the_weights(weights: tuple[int, int]) -> None:
    spec = route("weighted", ("a", weights[0]), ("b", weights[1]))
    draws = random.Random(7).random  # noqa: S311
    rounds = 20_000
    first = Counter(in_order(spec, draws)[0].deployment for _ in range(rounds))
    expected = weights[0] / sum(weights)
    assert first["a"] / rounds == pytest.approx(expected, abs=0.015)


def test_a_draw_of_zero_is_last() -> None:
    spec = route("weighted", ("a", 5), ("b", 1))
    assert names(in_order(spec, cycle([0.0, 0.5]).__next__)) == ["b", "a"]
