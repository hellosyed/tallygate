from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from tallygate.config.budget_state import (
    BudgetState,
    BudgetStateError,
    SettledTotal,
    read_budget_state,
)
from tallygate.config.signing import InternalSecrets, generate_internal_secret

STATE = BudgetState(
    totals=(
        SettledTotal(
            budget=uuid.UUID(int=1),
            period_start=datetime(2027, 1, 1, tzinfo=UTC),
            spent_micros=1_250_000,
        ),
    )
)


@pytest.fixture
def keys() -> InternalSecrets:
    return InternalSecrets.parse(generate_internal_secret())


def test_it_reads_what_was_signed(keys: InternalSecrets) -> None:
    data = STATE.to_json()
    assert read_budget_state(data, keys.sign(data), keys) == STATE


def test_it_refuses_anything_else(keys: InternalSecrets) -> None:
    data = STATE.to_json()
    with pytest.raises(BudgetStateError):
        read_budget_state(data.replace(b"1250000", b"0"), keys.sign(data), keys)
    with pytest.raises(BudgetStateError):
        read_budget_state(b"{}", keys.sign(b"{}"), keys)
