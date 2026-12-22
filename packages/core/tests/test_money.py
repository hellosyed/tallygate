from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from fractions import Fraction

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tallygate.core.money import (
    LongContext,
    Money,
    Pricing,
    TokenCounts,
    Unpriced,
    attempt_cost,
)

MILLION = 1_000_000

amounts = st.integers(min_value=-(10**15), max_value=10**15).map(Money)
prices = st.integers(min_value=0, max_value=10**9).map(Money)
tokens = st.integers(min_value=0, max_value=10**7)
counts = st.builds(
    TokenCounts,
    uncached_input=tokens,
    cached_input=tokens,
    cache_write=tokens,
    cache_write_long=tokens,
    audio_input=tokens,
    output=tokens,
    audio_output=tokens,
)
pricings = st.builds(
    Pricing,
    input_per_mtok=prices,
    output_per_mtok=prices,
    cached_input_per_mtok=prices,
    cache_write_per_mtok=prices,
    cache_write_long_per_mtok=prices,
    audio_input_per_mtok=prices,
    audio_output_per_mtok=prices,
    per_request=prices,
)


def cost(pricing: Pricing, used: TokenCounts, service_tier: str | None = None) -> Money:
    """The cost of an attempt that the prices cover."""
    result = attempt_cost(pricing, used, service_tier=service_tier)
    assert isinstance(result, Money), result
    return result


def exact_cost(pricing: Pricing, used: TokenCounts) -> Fraction:
    """The cost without any rounding, in micro-dollars, computed a second way."""
    pairs = (
        (used.uncached_input, pricing.input_per_mtok),
        (used.cached_input, pricing.cached_input_per_mtok),
        (used.cache_write, pricing.cache_write_per_mtok),
        (used.cache_write_long, pricing.cache_write_long_per_mtok),
        (used.audio_input, pricing.audio_input_per_mtok),
        (used.output, pricing.output_per_mtok),
        (used.audio_output, pricing.audio_output_per_mtok),
    )
    total = Fraction(pricing.per_request.micros)
    for count, price in pairs:
        assert price is not None
        total += Fraction(count * price.micros, MILLION)
    return total


def add(left: TokenCounts, right: TokenCounts) -> TokenCounts:
    return TokenCounts(
        uncached_input=left.uncached_input + right.uncached_input,
        cached_input=left.cached_input + right.cached_input,
        cache_write=left.cache_write + right.cache_write,
        cache_write_long=left.cache_write_long + right.cache_write_long,
        audio_input=left.audio_input + right.audio_input,
        output=left.output + right.output,
        audio_output=left.audio_output + right.audio_output,
    )


class TestMoney:
    @pytest.mark.parametrize(
        ("usd", "micros"),
        [
            (Decimal(1), 1_000_000),
            (Decimal("0.15"), 150_000),
            (Decimal("0.000001"), 1),
            (Decimal("0.1500000000"), 150_000),
            (Decimal("-2.5"), -2_500_000),
            (Decimal("0e-999999999"), 0),
            (2500, 2_500_000_000),
        ],
    )
    def test_from_usd_is_exact(self, usd: Decimal | int, micros: int) -> None:
        assert Money.from_usd(usd) == Money(micros)

    @pytest.mark.parametrize("usd", ["0.0000001", "1.0000005", "1e-999999999"])
    def test_from_usd_refuses_to_round(self, usd: str) -> None:
        with pytest.raises(ValueError, match="micro-dollar"):
            Money.from_usd(Decimal(usd))

    @pytest.mark.parametrize("usd", ["1000000001", "-1e10", "1e999999999", "NaN", "Infinity"])
    def test_from_usd_refuses_amounts_out_of_range(self, usd: str) -> None:
        with pytest.raises(ValueError, match="billion"):
            Money.from_usd(Decimal(usd))

    @given(amounts)
    def test_dollars_round_trip(self, amount: Money) -> None:
        assert Money.from_usd(amount.usd) == amount

    def test_floats_and_booleans_are_refused(self) -> None:
        """The ignores double as a test: mypy reports any that stop being needed."""
        with pytest.raises(TypeError):
            Money(0.5)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            Money.from_usd(0.15)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            Money(1) + 1.5  # type: ignore[operator]
        with pytest.raises(TypeError):
            Money(1) - 1.5  # type: ignore[operator]
        with pytest.raises(TypeError):
            Money(1) * 1.5  # type: ignore[operator]
        with pytest.raises(TypeError):
            Money(True)

    @given(amounts, amounts, amounts)
    def test_addition_behaves_like_integers(self, a: Money, b: Money, c: Money) -> None:
        assert (a + b) + c == a + (b + c)
        assert a + b == b + a
        assert (a + b) - b == a
        assert a - b == -(b - a)
        assert (a < b) == (a.micros < b.micros)

    def test_sum(self) -> None:
        assert sum([Money(1), Money(2), Money(3)], Money(0)) == Money(6)


class TestAttemptCost:
    def test_a_cheap_token_still_costs_something(self) -> None:
        """$0.15 per million tokens is 0.15 micro-dollars for one token."""
        pricing = Pricing(input_per_mtok=Money(150_000), output_per_mtok=Money(600_000))
        assert attempt_cost(pricing, TokenCounts(uncached_input=1)) == Money(1)
        assert attempt_cost(pricing, TokenCounts()) == Money(0)

    def test_rounds_once_and_not_per_kind_of_token(self) -> None:
        """Four kinds at 0.25 micro-dollars each make exactly one, not four."""
        quarter = Money(250_000)
        pricing = Pricing(
            input_per_mtok=quarter,
            output_per_mtok=quarter,
            cached_input_per_mtok=quarter,
            cache_write_per_mtok=quarter,
        )
        used = TokenCounts(uncached_input=1, cached_input=1, cache_write=1, output=1)
        assert attempt_cost(pricing, used) == Money(1)

    def test_every_kind_of_token_has_its_own_price(self) -> None:
        pricing = Pricing(
            input_per_mtok=Money.from_usd(5),
            output_per_mtok=Money.from_usd(30),
            cached_input_per_mtok=Money.from_usd(Decimal("0.5")),
            cache_write_per_mtok=Money.from_usd(Decimal("6.25")),
            per_request=Money(7),
        )
        used = TokenCounts(uncached_input=1_000, cached_input=4_000, cache_write=7_000, output=100)
        assert attempt_cost(pricing, used) == Money(5_000 + 2_000 + 43_750 + 3_000 + 7)

    def test_missing_cache_prices_fall_back_to_the_input_price(self) -> None:
        pricing = Pricing(input_per_mtok=Money(3 * MILLION), output_per_mtok=Money(0))
        assert attempt_cost(pricing, TokenCounts(cached_input=10, cache_write=5)) == Money(45)

    def test_a_cache_price_of_zero_is_not_missing(self) -> None:
        pricing = Pricing(
            input_per_mtok=Money(3 * MILLION),
            output_per_mtok=Money(0),
            cached_input_per_mtok=Money(0),
            cache_write_per_mtok=Money(0),
        )
        assert attempt_cost(pricing, TokenCounts(cached_input=10, cache_write=5)) == Money(0)

    @given(pricings, counts)
    def test_never_below_the_exact_cost_and_less_than_one_micro_above(
        self, pricing: Pricing, used: TokenCounts
    ) -> None:
        micros = cost(pricing, used).micros
        exact = exact_cost(pricing, used)
        assert exact <= micros < exact + 1

    @given(pricings, counts, counts)
    def test_splitting_tokens_over_attempts_adds_at_most_one_micro(
        self, pricing: Pricing, first: TokenCounts, second: TokenCounts
    ) -> None:
        separate = cost(pricing, first) + cost(pricing, second)
        together = cost(pricing, add(first, second)) + pricing.per_request
        assert Money(0) <= separate - together <= Money(1)

    @given(pricings, counts, counts)
    def test_more_tokens_never_cost_less(
        self, pricing: Pricing, used: TokenCounts, extra: TokenCounts
    ) -> None:
        assert cost(pricing, used) <= cost(pricing, add(used, extra))

    @given(st.lists(st.tuples(pricings, counts), max_size=5))
    def test_order_of_attempts_does_not_matter(
        self, attempts: list[tuple[Pricing, TokenCounts]]
    ) -> None:
        costs = [cost(pricing, used) for pricing, used in attempts]
        assert (
            sum(costs, Money(0)) == sum(reversed(costs), Money(0)) == sum(sorted(costs), Money(0))
        )

    def test_negative_or_fractional_input_is_refused(self) -> None:
        with pytest.raises(ValueError, match="negative"):
            TokenCounts(output=-1)
        with pytest.raises(TypeError):
            TokenCounts(output=1.5)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="negative"):
            Pricing(input_per_mtok=Money(-1), output_per_mtok=Money(0))


def flat(input_usd: int, output_usd: int) -> Pricing:
    return Pricing(
        input_per_mtok=Money.from_usd(input_usd), output_per_mtok=Money.from_usd(output_usd)
    )


class TestPricesThatDependOnTheRequest:
    """ADR 0015. Where the prices cannot tell the cost, the answer says so instead of guessing."""

    long_prompts = Pricing(
        input_per_mtok=Money.from_usd(2),
        output_per_mtok=Money.from_usd(10),
        cached_input_per_mtok=Money(200_000),
        long_context=LongContext(
            above_input_tokens=272_000,
            pricing=Pricing(
                input_per_mtok=Money.from_usd(4),
                output_per_mtok=Money.from_usd(15),
                cached_input_per_mtok=Money(400_000),
            ),
        ),
    )

    def test_up_to_the_threshold_the_ordinary_prices_apply(self) -> None:
        used = TokenCounts(uncached_input=272_000, output=1_000)
        assert cost(self.long_prompts, used) == Money(544_000 + 10_000)

    def test_above_it_the_whole_request_costs_more(self) -> None:
        used = TokenCounts(uncached_input=272_001, output=1_000)
        assert cost(self.long_prompts, used) == Money(1_088_004 + 15_000)

    def test_cached_and_written_tokens_count_toward_the_threshold(self) -> None:
        used = TokenCounts(uncached_input=1_000, cached_input=271_000, cache_write=1)
        assert cost(self.long_prompts, used) == Money(4_000 + 108_400 + 4)

    def test_a_threshold_without_prices_refuses_to_price(self) -> None:
        pricing = Pricing(
            input_per_mtok=Money(1),
            output_per_mtok=Money(1),
            long_context=LongContext(above_input_tokens=100_000, pricing=None),
        )
        assert isinstance(cost(pricing, TokenCounts(uncached_input=100_000)), Money)
        assert attempt_cost(pricing, TokenCounts(uncached_input=100_001)) == (
            Unpriced("no prices above 100000 input tokens")
        )

    @pytest.mark.parametrize(
        ("used", "what"),
        [
            (TokenCounts(cache_write_long=1), "long-lived cache writes"),
            (TokenCounts(audio_input=1), "audio input"),
            (TokenCounts(audio_output=1), "audio output"),
        ],
    )
    def test_dear_tokens_without_a_price_are_refused(self, used: TokenCounts, what: str) -> None:
        assert attempt_cost(flat(1, 1), used) == Unpriced(f"no price for {what}")

    def test_dear_tokens_with_a_price(self) -> None:
        pricing = Pricing(
            input_per_mtok=Money.from_usd(3),
            output_per_mtok=Money.from_usd(15),
            cache_write_long_per_mtok=Money.from_usd(6),
            audio_input_per_mtok=Money.from_usd(32),
            audio_output_per_mtok=Money.from_usd(64),
        )
        used = TokenCounts(cache_write_long=1_000, audio_input=1_000, audio_output=1_000)
        assert cost(pricing, used) == Money(6_000 + 32_000 + 64_000)

    def test_a_service_tier_replaces_every_price(self) -> None:
        pricing = Pricing(
            input_per_mtok=Money.from_usd(2),
            output_per_mtok=Money.from_usd(10),
            service_tiers={"flex": flat(1, 5), "priority": self.long_prompts},
        )
        used = TokenCounts(uncached_input=1_000_000, output=1_000_000)
        assert cost(pricing, used) == Money.from_usd(12)
        assert cost(pricing, used, "default") == Money.from_usd(12)
        assert cost(pricing, used, "flex") == Money.from_usd(6)
        assert cost(pricing, used, "priority") == Money.from_usd(4 + 15)

    def test_an_unknown_service_tier_refuses_to_price(self) -> None:
        assert attempt_cost(flat(1, 1), TokenCounts(), service_tier="fast") == Unpriced(
            "no prices for the service tier fast"
        )

    def test_tiers_do_not_nest(self) -> None:
        with pytest.raises(ValueError, match="threshold"):
            LongContext(above_input_tokens=1, pricing=self.long_prompts)
        with pytest.raises(ValueError, match="service tiers of its own"):
            Pricing(
                input_per_mtok=Money(0),
                output_per_mtok=Money(0),
                service_tiers={"flex": replace(flat(1, 1), service_tiers={"a": flat(1, 1)})},
            )
        with pytest.raises(ValueError, match="ordinary"):
            Pricing(
                input_per_mtok=Money(0),
                output_per_mtok=Money(0),
                service_tiers={"default": flat(1, 1)},
            )

    def test_prices_cannot_be_changed_after_the_fact(self) -> None:
        pricing = Pricing(
            input_per_mtok=Money(0), output_per_mtok=Money(0), service_tiers={"flex": flat(1, 1)}
        )
        with pytest.raises(TypeError):
            pricing.service_tiers["flex"] = flat(0, 0)  # type: ignore[index]

    @given(pricings, counts)
    def test_the_threshold_never_makes_a_request_cheaper(
        self, pricing: Pricing, used: TokenCounts
    ) -> None:
        """With higher prices above it, one more input token never lowers the cost."""
        doubled = replace(pricing, input_per_mtok=pricing.input_per_mtok + pricing.input_per_mtok)
        threshold = LongContext(above_input_tokens=max(1, used.input), pricing=doubled)
        tiered = replace(pricing, long_context=threshold)
        assert cost(tiered, used) <= cost(tiered, add(used, TokenCounts(uncached_input=1)))
