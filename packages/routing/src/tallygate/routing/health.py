"""Retry budgets per route and circuit breakers per deployment, in one process (ADR 0023).

Both count over a window of the last few seconds, kept as one bucket per second. They live
outside the config the gateway serves from, so a new snapshot does not reset them.
"""

from __future__ import annotations

import enum
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

WINDOW_SECONDS = 10
"""How far back budgets and breakers look."""


class Outcome(enum.Enum):
    SUCCEEDED = enum.auto()
    FAILED = enum.auto()
    """A failure that says something about the deployment."""
    NEITHER = enum.auto()
    """Says nothing about the deployment: the caller left, the request was refused, or the
    request ran out of its own time."""


@dataclass(frozen=True, slots=True, kw_only=True)
class BreakerRules:
    consecutive_failures: int = 5
    """Failures in a row that open the breaker."""
    failure_rate: float = 0.5
    """The share of failed attempts in the window that opens it."""
    min_attempts: int = 20
    """The fewest attempts in the window for the share to count."""
    open_seconds: float = 30
    """How long it stays open before one probe is let through."""

    def __post_init__(self) -> None:
        if not 0 < self.failure_rate <= 1:
            raise ValueError("failure_rate must be above 0 and at most 1")
        if self.consecutive_failures < 1 or self.min_attempts < 1 or self.open_seconds <= 0:
            raise ValueError("breaker counts and times must be positive")


@dataclass(frozen=True, slots=True, kw_only=True)
class BudgetRules:
    percent: float = 20
    """Retries as a share of the route's requests in the window."""
    min_per_second: float = 10
    """Retries that are allowed whatever the traffic, so a quiet route can still fall back."""

    def __post_init__(self) -> None:
        if not 0 <= self.percent <= 100:  # noqa: PLR2004
            raise ValueError("percent must be from 0 to 100")
        if self.min_per_second < 0:
            raise ValueError("min_per_second cannot be negative")


class _Window:
    """Counts of two things over the last `WINDOW_SECONDS`, one bucket per second."""

    def __init__(self, monotonic: Callable[[], float]) -> None:
        self._monotonic = monotonic
        self._buckets: deque[list[int]] = deque()
        """`[second, first count, second count]`, oldest first."""

    def add(self, first: int = 0, second: int = 0) -> None:
        now = int(self._monotonic())
        self._drop_old(now)
        if not self._buckets or self._buckets[-1][0] != now:
            self._buckets.append([now, 0, 0])
        self._buckets[-1][1] += first
        self._buckets[-1][2] += second

    def totals(self) -> tuple[int, int]:
        self._drop_old(int(self._monotonic()))
        return sum(bucket[1] for bucket in self._buckets), sum(b[2] for b in self._buckets)

    def clear(self) -> None:
        self._buckets.clear()

    def _drop_old(self, now: int) -> None:
        while self._buckets and self._buckets[0][0] <= now - WINDOW_SECONDS:
            self._buckets.popleft()


@dataclass(frozen=True, slots=True)
class Pass:
    """One attempt that a breaker let through. Its outcome goes back to that breaker.

    A breaker that opens or closes starts a new generation, and outcomes of passes from an
    older one are left out: an attempt that started before the breaker opened is not its probe.
    """

    breaker: Breaker
    generation: int
    probe: bool

    def record(self, outcome: Outcome) -> None:
        self.breaker.record(self, outcome)

    def committed(self) -> Pass:
        """A streamed attempt has started to answer. Gives the pass to record its end with."""
        return self.breaker.committed(self)


class Breaker:
    """Closed lets everything through; open lets nothing; then one probe decides."""

    def __init__(self, rules: BreakerRules, monotonic: Callable[[], float]) -> None:
        self._rules = rules
        self._monotonic = monotonic
        self._attempts = _Window(monotonic)
        """Attempts and failures."""
        self._in_a_row = 0
        self._opened_at: float | None = None
        self._probing = False
        self._generation = 0

    @property
    def ready_at(self) -> float:
        """When it next lets an attempt through. In the past when it does now."""
        if self._opened_at is None:
            return self._monotonic()
        return self._opened_at + self._rules.open_seconds

    def admits(self) -> bool:
        """Whether an attempt could go through now, without taking the probe."""
        if self._opened_at is None:
            return True
        return not self._probing and self._monotonic() >= self.ready_at

    def admit(self) -> Pass | None:
        """A pass for an attempt, if one may go through now. Its outcome must be recorded."""
        if not self.admits():
            return None
        probe = self._opened_at is not None
        self._probing = self._probing or probe
        return Pass(self, self._generation, probe)

    def record(self, admitted: Pass, outcome: Outcome) -> None:
        if admitted.generation != self._generation:
            return
        if admitted.probe:
            self._probing = False
            if outcome is Outcome.SUCCEEDED:
                self._close()
            elif outcome is Outcome.FAILED:
                self._open()
            return
        if outcome is Outcome.NEITHER:
            return
        failed = outcome is Outcome.FAILED
        self._attempts.add(1, int(failed))
        self._in_a_row = self._in_a_row + 1 if failed else 0
        if failed and self._should_open():
            self._open()

    def committed(self, admitted: Pass) -> Pass:
        # A probe that streams closes the breaker once it answers, so that others need not
        # wait for its end. How it ends still counts, as an ordinary attempt's would.
        if not admitted.probe or admitted.generation != self._generation:
            return admitted
        self._probing = False
        self._close()
        return Pass(self, self._generation, probe=False)

    def _should_open(self) -> bool:
        if self._in_a_row >= self._rules.consecutive_failures:
            return True
        attempts, failures = self._attempts.totals()
        return attempts >= self._rules.min_attempts and (
            failures >= self._rules.failure_rate * attempts
        )

    def _open(self) -> None:
        self._opened_at = self._monotonic()
        self._generation += 1

    def _close(self) -> None:
        self._opened_at = None
        self._in_a_row = 0
        self._attempts.clear()
        self._generation += 1


class RetryBudget:
    """How many retries a route may still make."""

    def __init__(self, rules: BudgetRules, monotonic: Callable[[], float]) -> None:
        self._rules = rules
        self._counts = _Window(monotonic)
        """Requests and retries."""

    def request(self) -> None:
        """A request started."""
        self._counts.add(first=1)

    def allows(self) -> bool:
        """Whether a retry is left, without spending it."""
        requests, retries = self._counts.totals()
        allowed = self._rules.percent / 100 * requests + self._rules.min_per_second * WINDOW_SECONDS
        return retries + 1 <= allowed

    def retry(self) -> bool:
        """Spend one retry, if there is one."""
        if not self.allows():
            return False
        self._counts.add(second=1)
        return True


class Health:
    """The breakers and budgets of one gateway process, by deployment and route id."""

    def __init__(
        self, breakers: BreakerRules, budgets: BudgetRules, monotonic: Callable[[], float]
    ) -> None:
        self._breaker_rules = breakers
        self._budget_rules = budgets
        self._monotonic = monotonic
        self._breakers: dict[str, Breaker] = {}
        self._budgets: dict[str, RetryBudget] = {}

    def breaker(self, deployment: str) -> Breaker:
        found = self._breakers.get(deployment)
        if found is None:
            found = self._breakers[deployment] = Breaker(self._breaker_rules, self._monotonic)
        return found

    def budget(self, route: str) -> RetryBudget:
        found = self._budgets.get(route)
        if found is None:
            found = self._budgets[route] = RetryBudget(self._budget_rules, self._monotonic)
        return found

    def keep(self, *, deployments: Iterable[str], routes: Iterable[str]) -> None:
        """Forget the deployments and routes that are not among these."""
        kept, used = set(deployments), set(routes)
        self._breakers = {key: one for key, one in self._breakers.items() if key in kept}
        self._budgets = {key: one for key, one in self._budgets.items() if key in used}
