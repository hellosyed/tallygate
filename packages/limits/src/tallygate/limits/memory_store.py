"""Counters in this process, for when Redis cannot be reached (ADR 0012).

They follow the same rules as the scripts in Redis, and the property tests hold both to the
same answers. Other gateways do not see them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, override

from tallygate.core.money import Money
from tallygate.limits.asks import Admitted, Level, LimitStore, Refused, Totals

if TYPE_CHECKING:
    from collections.abc import Callable

    from tallygate.limits.asks import Ask, Bucket, Hold, Limit, Settlement

_MINUTE = 60_000
_SECOND = 1_000
_DAY = 86_400_000
_REMEMBERED = 5 * _MINUTE
"""How long a request that was corrected is known, as in `settle.lua`."""


@dataclass(slots=True)
class _Meter:
    at: int
    level: int = 0
    """In 1/60,000 of a request or token, as in `admit.lua`."""
    taken: int = 0

    def leak(self, limit: int, now: int) -> None:
        self.level = max(0, self.level - max(0, now - self.at) * limit)
        self.at = now


@dataclass(slots=True)
class _Lease:
    ends: int
    amount: int | None
    """`None` once the lease has ended."""


@dataclass(slots=True)
class _Account:
    spent: int
    forget_at: int
    reserved: int = 0
    leases: dict[str, _Lease] = field(default_factory=dict)

    def sweep(self, now: int) -> None:
        for request, lease in list(self.leases.items()):
            if lease.ends > now:
                continue
            if lease.amount is None:
                del self.leases[request]
            else:
                self.reserved -= lease.amount
                self.leases[request] = _Lease(now + _DAY, None)


class MemoryStore(LimitStore):
    """`now_ms` is the time since 1970.

    A budget that has spent less here than its `settled` says is raised to that. Redis takes it
    only once: its own counters know more than anyone who asks.
    """

    def __init__(self, now_ms: Callable[[], int]) -> None:
        self._now_ms = now_ms
        self._meters: dict[str, _Meter] = {}
        self._slots: dict[str, dict[str, int]] = {}
        self._accounts: dict[str, _Account] = {}
        self._corrected: dict[str, int] = {}

    @override
    async def admit(self, ask: Ask) -> Admitted | Refused:
        now = self._now_ms()
        self._forget(now)
        refused_by: Limit | None = None
        wait = 0
        for bucket in ask.buckets:
            over = self._over(bucket, now)
            if over > 0 and (waits := -(-over // bucket.limit)) > wait:
                refused_by, wait = bucket, waits
        for slot in ask.slots:
            held = self._slots.setdefault(slot.key, {})
            for request in [request for request, ends in held.items() if ends <= now]:
                del held[request]
            if len(held) >= slot.limit and wait < _SECOND:
                refused_by, wait = slot, _SECOND
        for hold in ask.holds:
            account = self._account(hold, now)
            if hold.blocks and not _fits(account, hold):
                refused_by, wait = hold, 0
        if refused_by is None:
            self._take(ask, now)
        levels = tuple(self._level(bucket) for bucket in ask.buckets)
        totals = tuple(
            Totals(Money(account.spent), Money(account.reserved))
            for account in (self._accounts[hold.key] for hold in ask.holds)
        )
        if refused_by is None:
            return Admitted(at_ms=now, levels=levels, totals=totals)
        return Refused(by=refused_by, wait_ms=wait, levels=levels, totals=totals)

    @override
    async def top_up(self, request_id: str, holds: tuple[Hold, ...]) -> bool:
        now = self._now_ms()
        for hold in holds:
            account = self._accounts.get(hold.key)
            if account is None:
                return False
            account.sweep(now)
            lease = account.leases.get(request_id)
            if lease is None or lease.amount is None or (hold.blocks and not _fits(account, hold)):
                return False
        for hold in holds:
            account = self._accounts[hold.key]
            lease = account.leases[request_id]
            account.reserved += hold.amount.micros
            lease.amount = (lease.amount or 0) + hold.amount.micros
        return True

    @override
    async def settle(self, settlement: Settlement) -> None:
        for slot in settlement.slots:
            self._slots.get(slot.key, {}).pop(settlement.id, None)
        for hold in settlement.holds:
            account = self._accounts.get(hold.key)
            lease = None if account is None else account.leases.pop(settlement.id, None)
            if account is not None and lease is not None:
                account.reserved -= lease.amount or 0
                account.spent += settlement.spent.micros
        now = self._now_ms()
        self._forget(now)
        if settlement.id in self._corrected:
            return
        if settlement.corrections:
            self._corrected[settlement.id] = now + _REMEMBERED
        for one in settlement.corrections:
            meter = self._meters.get(one.bucket.key)
            if meter is None:
                continue
            meter.leak(one.bucket.limit, now)
            more = one.used - one.bucket.cost
            if more > 0:
                meter.level += more * _MINUTE
                meter.taken += more
            else:
                own = max(0, meter.level - (meter.taken - one.taken) * _MINUTE)
                meter.level -= min(-more * _MINUTE, own)

    def _over(self, bucket: Bucket, now: int) -> int:
        """How much too full the bucket is for what is asked of it."""
        meter = self._meters.setdefault(bucket.key, _Meter(now))
        meter.leak(bucket.limit, now)
        need = min(max(bucket.cost, 1), bucket.limit) * _MINUTE
        return meter.level + need - bucket.limit * _MINUTE

    def _account(self, hold: Hold, now: int) -> _Account:
        account = self._accounts.setdefault(
            hold.key, _Account(hold.settled.micros, hold.forget_at_ms)
        )
        account.spent = max(account.spent, hold.settled.micros)
        account.sweep(now)
        return account

    def _take(self, ask: Ask, now: int) -> None:
        ends = now + ask.lease_ms
        for bucket in ask.buckets:
            meter = self._meters[bucket.key]
            meter.level += bucket.cost * _MINUTE
            meter.taken += bucket.cost
        for slot in ask.slots:
            self._slots[slot.key][ask.id] = ends
        for hold in ask.holds:
            account = self._accounts[hold.key]
            account.reserved += hold.amount.micros
            account.leases[ask.id] = _Lease(ends, hold.amount.micros)

    def _level(self, bucket: Bucket) -> Level:
        meter = self._meters[bucket.key]
        room = bucket.limit * _MINUTE - meter.level
        return Level(max(0, room // _MINUTE), -(-meter.level // bucket.limit), meter.taken)

    def _forget(self, now: int) -> None:
        """Periods that are long over, and corrections that nobody will repeat."""
        for key in [key for key, one in self._accounts.items() if one.forget_at <= now]:
            del self._accounts[key]
        # In the order they were added, so the first that has to stay ends the search.
        while self._corrected and self._corrected[first := next(iter(self._corrected))] <= now:
            del self._corrected[first]


def _fits(account: _Account, hold: Hold) -> bool:
    return account.spent + account.reserved + hold.amount.micros <= hold.limit.micros
