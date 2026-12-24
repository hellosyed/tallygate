"""A deployment's prices, between its document's `pricing` and the columns of `deployments`.

The columns hold integer micro-dollars (ADR 0006). The tiers and the long-context prices are
JSON with the same names as the columns, without `price_`, also in micro-dollars:
`{"aboveInputTokens": 272000, "prices": {"input_per_mtok": 5000000, ...}}`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from pydantic import JsonValue
from pydantic.alias_generators import to_camel

from tallygate.config.documents import (
    LongContextSpec,
    PricingSpec,
    RatesSpec,
    ServiceTierSpec,
)
from tallygate.core.money import Money
from tallygate.store import records

RATES: Final = {
    "input_per_mtok": "input_usd_per_million",
    "output_per_mtok": "output_usd_per_million",
    "cached_input_per_mtok": "cached_input_usd_per_million",
    "cache_write_per_mtok": "cache_write_usd_per_million",
    "cache_write_long_per_mtok": "cache_write_long_usd_per_million",
    "audio_input_per_mtok": "audio_input_usd_per_million",
    "audio_output_per_mtok": "audio_output_usd_per_million",
    "per_request": "request_usd",
}
"""Column names, without `price_`, and the fields of `RatesSpec` they hold."""


def _micros(rates: RatesSpec) -> dict[str, JsonValue]:
    values: dict[str, JsonValue] = {}
    for column, field in RATES.items():
        amount = getattr(rates, field)
        values[column] = None if amount is None else amount.micros
    return values


def _rates_from(micros: Mapping[str, object]) -> dict[str, Money | None]:
    found: dict[str, Money | None] = {}
    for column, field in RATES.items():
        amount = micros.get(column)
        if isinstance(amount, int):
            found[to_camel(field)] = Money(amount)
    return found


def _long_context(spec: LongContextSpec | None) -> dict[str, JsonValue] | None:
    if spec is None:
        return None
    prices = None if spec.prices is None else dict(_micros(spec.prices))
    return {"aboveInputTokens": spec.above_input_tokens, "prices": prices}


def _long_context_from(stored: object) -> LongContextSpec | None:
    if not isinstance(stored, dict):
        return None
    prices = stored.get("prices")
    above = stored["aboveInputTokens"]
    if not isinstance(above, int):
        raise TypeError("a stored long-context threshold is not a number")
    rates = None if not isinstance(prices, dict) else RatesSpec.model_validate(_rates_from(prices))
    return LongContextSpec.model_validate({"aboveInputTokens": above, "prices": rates})


def columns(pricing: PricingSpec) -> dict[str, object]:
    """The `price_` columns of a deployment with these prices."""
    values: dict[str, object] = {f"price_{name}": value for name, value in _micros(pricing).items()}
    values["price_long_context"] = _long_context(pricing.long_context)
    tiers: dict[str, JsonValue] = {}
    for name, tier in pricing.service_tiers.items():
        tiers[name] = {**_micros(tier), "long_context": _long_context(tier.long_context)}
    values["price_service_tiers"] = tiers
    return values


def pricing_of(row: records.Deployment) -> PricingSpec:
    """The prices of a stored deployment, as its document writes them."""
    base = {
        column: getattr(row, f"price_{column}")
        for column in RATES
        if getattr(row, f"price_{column}") is not None
    }
    tiers: dict[str, ServiceTierSpec] = {}
    for name, stored in dict(row.price_service_tiers).items():
        if not isinstance(stored, dict):
            raise TypeError(f"stored service tier {name} is not an object")
        tiers[name] = ServiceTierSpec.model_validate(
            _rates_from(stored) | {"longContext": _long_context_from(stored.get("long_context"))}
        )
    return PricingSpec.model_validate(
        _rates_from(base)
        | {
            "longContext": _long_context_from(row.price_long_context),
            "serviceTiers": tiers,
        }
    )
