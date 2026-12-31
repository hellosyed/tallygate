"""What each budget has settled, as the control plane tells gateways (ADR 0010).

It is polled together with the snapshot but is no part of it: the version of a snapshot
changes only when the config does.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final
from uuid import UUID

from pydantic import AwareDatetime, NonNegativeInt, ValidationError

from tallygate.config.signing import SigningError
from tallygate.config.snapshot import SnapshotModel

if TYPE_CHECKING:
    from tallygate.config.signing import InternalSecrets

BUDGET_STATE_PATH: Final = "/internal/v1/budget-state"


class BudgetStateError(ValueError):
    """A budget state that is not used. The message holds no secret."""


class SettledTotal(SnapshotModel):
    budget: UUID
    period_start: AwareDatetime
    spent_micros: NonNegativeInt


class BudgetState(SnapshotModel):
    totals: tuple[SettledTotal, ...]
    """For the current periods, and some that ended not long ago."""

    def to_json(self) -> bytes:
        return self.model_dump_json(by_alias=True).encode()


def read_budget_state(data: bytes, signature: str, secrets: InternalSecrets) -> BudgetState:
    """The state in `data`, checked before any of it is parsed."""
    try:
        secrets.verify(data, signature)
        return BudgetState.model_validate_json(data)
    except SigningError as error:
        raise BudgetStateError(str(error)) from None
    except ValidationError:
        raise BudgetStateError("the budget state cannot be read") from None
