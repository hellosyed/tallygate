"""Retry budgets and circuit breakers, as state machines on a clock that tests move (ADR 0023)."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from tallygate.routing.health import (
    Breaker,
    BreakerRules,
    BudgetRules,
    Health,
    Outcome,
    RetryBudget,
)


@dataclass
class Clock:
    now: float = 1000.0

    def __call__(self) -> float:
        return self.now


RULES = BreakerRules(consecutive_failures=3, failure_rate=0.5, min_attempts=6, open_seconds=30)


def breaker(clock: Clock, rules: BreakerRules = RULES) -> Breaker:
    return Breaker(rules, clock)


def attempt(one: Breaker, outcome: Outcome) -> None:
    admitted = one.admit()
    assert admitted is not None
    admitted.record(outcome)


def fail(one: Breaker, times: int = 1) -> None:
    for _ in range(times):
        attempt(one, Outcome.FAILED)


def succeed(one: Breaker, times: int = 1) -> None:
    for _ in range(times):
        attempt(one, Outcome.SUCCEEDED)


# Breakers


def test_it_opens_after_failures_in_a_row() -> None:
    clock = Clock()
    one = breaker(clock)
    fail(one, 2)
    succeed(one)
    fail(one, 2)
    assert one.admits(), "a success starts the count again"
    fail(one)
    assert not one.admit()
    assert one.ready_at == 1030.0


def test_it_opens_when_half_of_enough_attempts_fail() -> None:
    clock = Clock()
    one = breaker(clock)
    for _ in range(3):
        succeed(one)
        fail(one)
    # Three of six failed, never two in a row.
    assert not one.admit()


def test_too_few_attempts_do_not_open_it() -> None:
    clock = Clock()
    one = breaker(clock)
    for _ in range(2):
        fail(one, 2)
        succeed(one)
    # Four of six failed, but only two in a row; then old ones leave the window.
    clock.now += 11
    fail(one, 2)
    succeed(one)
    assert one.admit()


def test_after_a_while_one_probe_goes_through() -> None:
    clock = Clock()
    one = breaker(clock)
    fail(one, 3)
    clock.now += 29.9
    assert not one.admit()
    clock.now += 0.1
    probe = one.admit()
    assert probe is not None, "the probe"
    assert not one.admit(), "only one probe at a time"
    probe.record(Outcome.SUCCEEDED)
    assert one.admit()
    assert one.admit(), "closed again"


def test_a_probe_that_fails_opens_it_again() -> None:
    clock = Clock()
    one = breaker(clock)
    fail(one, 3)
    clock.now += 30
    fail(one)
    assert not one.admit()
    assert one.ready_at == clock.now + 30


def test_a_probe_that_says_nothing_frees_its_place() -> None:
    clock = Clock()
    one = breaker(clock)
    fail(one, 3)
    clock.now += 30
    attempt(one, Outcome.NEITHER)
    assert one.admit(), "another probe"


def test_outcomes_that_say_nothing_are_not_counted() -> None:
    clock = Clock()
    one = breaker(clock)
    for _ in range(10):
        attempt(one, Outcome.NEITHER)
    fail(one, 2)
    assert one.admit()


def test_closed_again_it_forgets_the_old_failures() -> None:
    clock = Clock()
    one = breaker(clock)
    fail(one, 3)
    clock.now += 30
    succeed(one)
    fail(one, 2)
    assert one.admit()


def test_rules_are_checked() -> None:
    with pytest.raises(ValueError, match="failure_rate"):
        BreakerRules(failure_rate=0)
    with pytest.raises(ValueError, match="percent"):
        BudgetRules(percent=101)


# Retry budgets


def test_the_floor_is_always_allowed() -> None:
    clock = Clock()
    budget = RetryBudget(BudgetRules(percent=0, min_per_second=0.5), clock)
    assert budget.retry()
    assert budget.retry()
    assert budget.retry()
    assert budget.retry()
    assert budget.retry()
    assert not budget.retry(), "0.5 a second over 10 seconds"
    clock.now += 10
    assert budget.retry(), "the old retries have left the window"


def test_retries_are_a_share_of_requests() -> None:
    clock = Clock()
    budget = RetryBudget(BudgetRules(percent=20, min_per_second=0), clock)
    assert not budget.retry()
    for _ in range(10):
        budget.request()
    assert budget.retry()
    assert budget.retry()
    assert not budget.retry(), "20 percent of 10"
    for _ in range(5):
        budget.request()
    assert budget.retry()
    clock.now += 10.5
    assert not budget.retry(), "the requests have left the window too"


# Health of many routes and deployments


def test_state_is_kept_by_id_and_dropped_when_it_is_gone() -> None:
    clock = Clock()
    health = Health(RULES, BudgetRules(), clock)
    assert health.breaker("a") is health.breaker("a")
    assert health.breaker("a") is not health.breaker("b")
    assert health.budget("r") is health.budget("r")
    kept, dropped = health.breaker("a"), health.breaker("b")
    route = health.budget("r")
    health.keep(deployments={"a"}, routes=set())
    assert health.breaker("a") is kept
    assert health.breaker("b") is not dropped
    assert health.budget("r") is not route


def test_an_attempt_from_before_it_opened_is_not_the_probe() -> None:
    clock = Clock()
    one = breaker(clock)
    early, late = one.admit(), one.admit()
    assert early is not None
    assert late is not None
    fail(one, 3)
    clock.now += 30
    probe = one.admit()
    assert probe is not None
    early.record(Outcome.FAILED)
    late.record(Outcome.NEITHER)
    assert not one.admits(), "the early attempts neither open it again nor free the probe"
    probe.record(Outcome.SUCCEEDED)
    assert one.admits()
    early.record(Outcome.FAILED)
    fail(one, 2)
    assert one.admits(), "nor do they count once it has closed"


def test_a_streamed_probe_closes_it_once_it_answers() -> None:
    clock = Clock()
    one = breaker(clock)
    fail(one, 3)
    clock.now += 30
    probe = one.admit()
    assert probe is not None
    answering = probe.committed()
    assert one.admits(), "others need not wait for the probe's stream to end"
    fail(one, 2)
    answering.record(Outcome.FAILED)
    assert not one.admits(), "a break after the start still counts"
