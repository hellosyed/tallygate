"""Money as integer micro-dollars, and the only function that turns tokens into a cost.

ADR 0006 explains the units and the rounding.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from decimal import Decimal
from fractions import Fraction
from types import MappingProxyType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

MICROS_PER_USD = 1_000_000
DECIMAL_PLACES = 6
TOKENS_PER_PRICE_UNIT = 1_000_000

MAX_USD = 1_000_000_000
"""The largest amount accepted from outside. It fits a 64-bit integer in micro-dollars."""


def _require_int(name: str, value: int) -> None:
    # Exactly int: bool is a subclass, and True is not an amount.
    if type(value) is not int:
        raise TypeError(f"{name} must be an int, not {type(value).__name__}")


@dataclass(frozen=True, slots=True, order=True)
class Money:
    """An exact amount in micro-dollars. One US dollar is 1,000,000.

    There is no multiplication or division on purpose: they need a rounding rule, and
    `attempt_cost` is the only place that has one.
    """

    micros: int

    def __post_init__(self) -> None:
        _require_int("micros", self.micros)

    @classmethod
    def from_usd(cls, usd: Decimal | int) -> Money:
        """Convert dollars exactly, or raise `ValueError`. Never rounds."""
        if type(usd) is not int and not isinstance(usd, Decimal):
            raise TypeError(f"dollars must be a Decimal or an int, not {type(usd).__name__}")
        amount = Decimal(usd)
        if not amount.is_finite() or amount.copy_abs() > MAX_USD:
            raise ValueError("an amount must be a number within one billion dollars")
        if amount == 0:
            return cls(0)
        # The first check keeps 1e-999999999 away from the exact conversion, which would hang.
        if (
            amount.adjusted() < -DECIMAL_PLACES
            or (micros := Fraction(amount) * MICROS_PER_USD).denominator != 1
        ):
            raise ValueError("an amount cannot be finer than one micro-dollar (6 decimal places)")
        return cls(micros.numerator)

    @property
    def usd(self) -> Decimal:
        """The exact amount in dollars, for display and for config documents."""
        return Decimal(self.micros).scaleb(-DECIMAL_PLACES)

    def __add__(self, other: Money) -> Money:
        if not isinstance(other, Money):
            return NotImplemented
        return Money(self.micros + other.micros)

    def __sub__(self, other: Money) -> Money:
        if not isinstance(other, Money):
            return NotImplemented
        return Money(self.micros - other.micros)

    def __neg__(self) -> Money:
        return Money(-self.micros)


@dataclass(frozen=True, slots=True, kw_only=True)
class TokenCounts:
    """What one attempt used. The counts do not overlap: each token is in exactly one."""

    uncached_input: int = 0
    cached_input: int = 0
    cache_write: int = 0
    """Written to the provider's prompt cache for its shortest lifetime."""
    cache_write_long: int = 0
    """Written to the prompt cache for a longer lifetime, which costs more."""
    audio_input: int = 0
    output: int = 0
    """Text and reasoning."""
    audio_output: int = 0

    def __post_init__(self) -> None:
        for item in fields(self):
            count: int = getattr(self, item.name)
            _require_int(item.name, count)
            if count < 0:
                raise ValueError(f"{item.name} cannot be negative")

    @property
    def input(self) -> int:
        """Every input token, whatever it was charged as."""
        return (
            self.uncached_input
            + self.cached_input
            + self.cache_write
            + self.cache_write_long
            + self.audio_input
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class LongContext:
    """Higher prices for the whole request once its input passes a number of tokens."""

    above_input_tokens: int
    """The prices apply when the input, cached and written tokens included, is more than this."""
    pricing: Pricing | None
    """`None` when the deployment is known to charge more but the prices are not given. Such
    requests cannot be priced."""

    def __post_init__(self) -> None:
        _require_int("above_input_tokens", self.above_input_tokens)
        if self.above_input_tokens < 1:
            raise ValueError("above_input_tokens must be positive")
        if self.pricing is not None and (self.pricing.long_context or self.pricing.service_tiers):
            raise ValueError("the prices above a threshold cannot have tiers of their own")


DEFAULT_SERVICE_TIERS = frozenset({None, "default"})
"""What a provider reports for its ordinary prices: nothing, or OpenAI's `default`."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Pricing:
    """What one deployment charges, per million tokens and per request.

    A cache price of `None` means the deployment has none, so those tokens cost the same
    as ordinary input. Long-lived cache writes and audio have no such fallback: their price
    is usually several times the input price, so without one they cannot be priced.
    """

    input_per_mtok: Money
    output_per_mtok: Money
    cached_input_per_mtok: Money | None = None
    cache_write_per_mtok: Money | None = None
    cache_write_long_per_mtok: Money | None = None
    audio_input_per_mtok: Money | None = None
    audio_output_per_mtok: Money | None = None
    per_request: Money = Money(0)
    long_context: LongContext | None = None
    service_tiers: Mapping[str, Pricing] = field(default_factory=dict[str, "Pricing"])
    """Prices for the provider's other service tiers, by the name it reports in responses.
    Each replaces all of the prices above."""

    def __post_init__(self) -> None:
        for name in _PRICE_FIELDS:
            price: Money | None = getattr(self, name)
            if price is not None and price < Money(0):
                raise ValueError(f"{name} cannot be negative")
        # Frozen like the rest: nobody can change the prices of a deployment in use.
        object.__setattr__(self, "service_tiers", MappingProxyType(dict(self.service_tiers)))
        for name, tier in self.service_tiers.items():
            if name in DEFAULT_SERVICE_TIERS:
                raise ValueError(f"{name} is the ordinary service tier")
            if tier.service_tiers:
                raise ValueError("a service tier cannot have service tiers of its own")


_PRICE_FIELDS = tuple(
    item.name for item in fields(Pricing) if item.name not in ("long_context", "service_tiers")
)


@dataclass(frozen=True, slots=True)
class Unpriced:
    """An attempt whose cost the deployment's prices cannot tell. Never treat it as zero."""

    reason: str


def attempt_cost(
    pricing: Pricing, tokens: TokenCounts, *, service_tier: str | None = None
) -> Money | Unpriced:
    """The cost of one provider attempt: summed exactly, then rounded up once.

    `service_tier` is what the provider reported. Where the prices do not cover what was
    used, the answer is `Unpriced` rather than a cost that is too low.
    """
    if service_tier is not None and service_tier not in DEFAULT_SERVICE_TIERS:
        tier = pricing.service_tiers.get(service_tier)
        if tier is None:
            return Unpriced(f"no prices for the service tier {service_tier}")
        pricing = tier
    if pricing.long_context is not None and tokens.input > pricing.long_context.above_input_tokens:
        if pricing.long_context.pricing is None:
            return Unpriced(
                f"no prices above {pricing.long_context.above_input_tokens} input tokens"
            )
        pricing = pricing.long_context.pricing

    def price_or_input(price: Money | None) -> int:
        return (pricing.input_per_mtok if price is None else price).micros

    total = (
        tokens.uncached_input * pricing.input_per_mtok.micros
        + tokens.cached_input * price_or_input(pricing.cached_input_per_mtok)
        + tokens.cache_write * price_or_input(pricing.cache_write_per_mtok)
        + tokens.output * pricing.output_per_mtok.micros
    )
    for count, price, what in (
        (tokens.cache_write_long, pricing.cache_write_long_per_mtok, "long-lived cache writes"),
        (tokens.audio_input, pricing.audio_input_per_mtok, "audio input"),
        (tokens.audio_output, pricing.audio_output_per_mtok, "audio output"),
    ):
        if count:
            if price is None:
                return Unpriced(f"no price for {what}")
            total += count * price.micros
    rounded_up = -(-total // TOKENS_PER_PRICE_UNIT)
    return Money(rounded_up) + pricing.per_request
