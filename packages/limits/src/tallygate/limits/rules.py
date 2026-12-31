"""Which limits a request falls under."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence

    from tallygate.config.documents import RateLimitSpec
    from tallygate.config.snapshot import Entry, SnapshotKey
    from tallygate.config.types import Scope

    type Place = tuple[str, str]


@dataclass(frozen=True, slots=True)
class Applying:
    """The limits of one request."""

    rate_limits: tuple[Entry[RateLimitSpec], ...] = ()

    def __bool__(self) -> bool:
        return bool(self.rate_limits)


class Rules:
    """Every limit in the config, by what it applies to."""

    def __init__(self, rate_limits: Iterable[Entry[RateLimitSpec]] = ()) -> None:
        self._rate_limits: dict[Place, list[Entry[RateLimitSpec]]] = defaultdict(list)
        for limit in rate_limits:
            self._rate_limits[_place(limit.spec.scope)].append(limit)

    def of(self, key: SnapshotKey, route: str) -> Applying:
        places = list(_places(key, route))
        return Applying(
            rate_limits=tuple(
                limit
                for limit in _at(self._rate_limits, places)
                if limit.spec.route in {None, route}
            )
        )


def _place(scope: Scope) -> Place:
    (name, value), *_ = scope.model_dump().items()
    return name, str(value)


def _places(key: SnapshotKey, route: str) -> Iterator[Place]:
    yield "org", "True"
    yield "team", key.team
    yield "project", key.project
    yield "route", route
    # A limit on a key applies to the keys rotated from it, and they share it (ADR 0019).
    for prefix in key.lineage:
        yield "key", prefix


def _at[Rule](rules: dict[Place, list[Rule]], places: Sequence[Place]) -> Iterator[Rule]:
    for place in places:
        yield from rules.get(place, ())
