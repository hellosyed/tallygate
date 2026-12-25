"""The order a route's targets are tried in. Both planes use it (ADR 0023)."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from tallygate.config.documents import RouteSpec, Target


def in_order(spec: RouteSpec, draw: Callable[[], float]) -> list[Target]:
    """Every target of the route, the one to try first at the start.

    `draw` returns a number from 0 up to 1, such as `random.random`. Only `weighted` uses it.
    """
    if spec.strategy == "priority":
        # Sorting keeps equal priorities in the order they are listed.
        return sorted(spec.targets, key=lambda target: target.priority)
    # Weighted draws without putting back: each target's key is a draw raised to the power of
    # one over its weight, and the highest key goes first (Efraimidis and Spirakis, 2006).
    keyed = [(draw() ** (1 / target.weight), target) for target in spec.targets]
    keyed.sort(key=lambda pair: pair[0], reverse=True)
    return [target for _, target in keyed]
