from __future__ import annotations

from decimal import Decimal
from fractions import Fraction

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tallygate.core.money import Money, Pricing, TokenCounts, attempt_cost

MILLION = 1_000_000

amounts = st.integers(min_value=-(10**15), max_value=10**15).map(Money)
prices = st.integers(min_value=0, max_value=10**9).map(Money)
tokens = st.integers(min_value=0, max_value=10**7)
counts = st.builds(
    TokenCounts, uncached_input=tokens, cached_input=tokens, cache_write=tokens, output=tokens
)
pricings = st.builds(
    Pricing,
    input_per_mtok=prices,
    output_per_mtok=prices,
    cached_input_per_mtok=prices,
    cache_write_per_mtok=prices,
    per_request=prices,
)


def exact_cost(pricing: Pricing, used: TokenCounts) -> Fraction:
    """The cost without any rounding, in micro-dollars, computed a second way."""
    assert pricing.cached_input_per_mtok is not None
    assert pricing.cache_write_per_mtok is not None
    return pricing.per_request.micros + sum(
        (
            Fraction(count * price.micros, MILLION)
            for count, price in (
                (used.uncached_input, pricing.input_per_mtok),
                (used.cached_input, pricing.cached_input_per_mtok),
                (used.cache_write, pricing.cache_write_per_mtok),
                (used.output, pricing.output_per_mtok),
            )
        ),
        Fraction(0),
    )


def add(left: TokenCounts, right: TokenCounts) -> TokenCounts:
    return TokenCounts(
        uncached_input=left.uncached_input + right.uncached_input,
        cached_input=left.cached_input + right.cached_input,
        cache_write=left.cache_write + right.cache_write,
        output=left.output + right.output,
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
        cost = attempt_cost(pricing, used).micros
        exact = exact_cost(pricing, used)
        assert exact <= cost < exact + 1

    @given(pricings, counts, counts)
    def test_splitting_tokens_over_attempts_adds_at_most_one_micro(
        self, pricing: Pricing, first: TokenCounts, second: TokenCounts
    ) -> None:
        separate = attempt_cost(pricing, first) + attempt_cost(pricing, second)
        together = attempt_cost(pricing, add(first, second)) + pricing.per_request
        assert Money(0) <= separate - together <= Money(1)

    @given(pricings, counts, counts)
    def test_more_tokens_never_cost_less(
        self, pricing: Pricing, used: TokenCounts, extra: TokenCounts
    ) -> None:
        assert attempt_cost(pricing, used) <= attempt_cost(pricing, add(used, extra))

    @given(st.lists(st.tuples(pricings, counts), max_size=5))
    def test_order_of_attempts_does_not_matter(
        self, attempts: list[tuple[Pricing, TokenCounts]]
    ) -> None:
        costs = [attempt_cost(pricing, used) for pricing, used in attempts]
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
