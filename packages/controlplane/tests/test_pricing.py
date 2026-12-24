"""Prices survive the trip from a document to the deployment's columns and back."""

from __future__ import annotations

from uuid import uuid4

import pytest

from tallygate.config.documents import PricingSpec
from tallygate.controlplane.pricing import columns, pricing_of
from tallygate.store import records

FULL = {
    "inputUsdPerMillion": "2.5",
    "outputUsdPerMillion": 10,
    "cachedInputUsdPerMillion": "1.25",
    "cacheWriteUsdPerMillion": "3.125",
    "cacheWriteLongUsdPerMillion": "5",
    "audioInputUsdPerMillion": "40",
    "audioOutputUsdPerMillion": "80",
    "requestUsd": "0.000001",
    "longContext": {
        "aboveInputTokens": 272_000,
        "prices": {"inputUsdPerMillion": "5", "outputUsdPerMillion": "15"},
    },
    "serviceTiers": {
        "flex": {"inputUsdPerMillion": "1.25", "outputUsdPerMillion": "5"},
        "priority": {
            "inputUsdPerMillion": "5",
            "outputUsdPerMillion": "20",
            "longContext": {"aboveInputTokens": 128_000},
        },
    },
}


@pytest.mark.parametrize(
    "document", [FULL, {"inputUsdPerMillion": 0, "outputUsdPerMillion": 0}], ids=["full", "free"]
)
def test_prices_come_back_the_same(document: dict[str, object]) -> None:
    spec = PricingSpec.model_validate_json(PricingSpec.model_validate(document).model_dump_json())
    stored = columns(spec)
    row = records.Deployment.from_row(
        {
            "id": uuid4(),
            "name": "d",
            "provider_id": uuid4(),
            "upstream_model": "m",
            "capabilities": ["chat"],
            **stored,
        }
    )
    assert pricing_of(row) == spec


def test_columns_hold_micro_dollars() -> None:
    stored = columns(PricingSpec.model_validate(FULL))
    assert stored["price_input_per_mtok"] == 2_500_000
    assert stored["price_per_request"] == 1
    assert stored["price_long_context"] == {
        "aboveInputTokens": 272_000,
        "prices": {
            "input_per_mtok": 5_000_000,
            "output_per_mtok": 15_000_000,
            "cached_input_per_mtok": None,
            "cache_write_per_mtok": None,
            "cache_write_long_per_mtok": None,
            "audio_input_per_mtok": None,
            "audio_output_per_mtok": None,
            "per_request": 0,
        },
    }
