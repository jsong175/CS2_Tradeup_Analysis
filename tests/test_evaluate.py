"""The contract metrics, checked by hand before any market data.

The running example is the one in docs/SCOPE.md: 9 inputs from a collection
with one outcome and 1 input from a collection with three, which gives 90% to
the single skin and 3.33% to each of the other three. Prices are chosen so
every expected number can be worked out on paper.
"""

from __future__ import annotations

import math

import numpy as np
import pytest

from cs2skins import evaluate as ev
from cs2skins.contracts import outcome_probabilities

# The SCOPE.md odds example, turned into a priced contract.
ODDS = outcome_probabilities(
    {"boring": 9, "lottery": 1},
    {"boring": ["common"], "lottery": ["jackpot", "decent", "dud"]},
)
NET = {"common": 8.0, "jackpot": 120.0, "decent": 30.0, "dud": 3.0}
P = [ODDS[k] for k in NET]
V = list(NET.values())
COST = ev.contract_cost([1.0, 2.0], [9, 1])      # 9 inputs at $1, 1 at $2


def test_the_scope_odds_example_is_the_starting_point():
    assert ODDS["common"] == pytest.approx(0.9)
    assert ODDS["jackpot"] == pytest.approx(1 / 30)
    assert sum(P) == pytest.approx(1.0)


def test_cost_sums_inputs_with_their_counts():
    assert COST == pytest.approx(11.0)
    assert ev.contract_cost([1.5] * 10) == pytest.approx(15.0)
    with pytest.raises(ValueError):
        ev.contract_cost([1.0, 2.0], [9])


def test_expected_value_and_return():
    # 0.9 * 8 + (120 + 30 + 3) / 30 = 7.2 + 5.1
    value = ev.expected_value(P, V)
    assert value == pytest.approx(12.3)
    assert ev.expected_return(value, COST) == pytest.approx(1.3 / 11.0)


def test_probability_of_profit_counts_only_outcomes_above_cost():
    # Only the jackpot (120) and the decent one (30) beat an $11 cost.
    assert ev.probability_of_profit(P, V, COST) == pytest.approx(2 / 30)
    # An outcome that pays exactly the cost is not a profit.
    assert ev.probability_of_profit([0.5, 0.5], [10.0, 20.0], 10.0) == pytest.approx(0.5)


def test_positive_ev_with_a_low_hit_rate_is_a_lottery_ticket():
    """Same EV, different shape: the reason P(profit) is its own metric."""
    assert ev.expected_value(P, V) > COST
    assert ev.probability_of_profit(P, V, COST) < 0.10


def test_downside_is_the_worst_outcome_and_the_tenth_percentile():
    assert ev.worst_outcome(V) == pytest.approx(3.0)
    # P(payoff <= 3) = 1/30 < 10%, P(payoff <= 8) = 28/30 >= 10%.
    assert ev.payoff_quantile(P, V, 0.10) == pytest.approx(8.0)
    assert ev.payoff_quantile(P, V, 0.01) == pytest.approx(3.0)
    assert ev.payoff_quantile(P, V, 0.99) == pytest.approx(120.0)


def test_sd_matches_the_hand_written_variance():
    second_moment = 0.9 * 64 + (120 ** 2 + 30 ** 2 + 3 ** 2) / 30
    expected = math.sqrt(second_moment - 12.3 ** 2)
    assert ev.payoff_sd(P, V) == pytest.approx(expected)
    # The SCOPE.md warning in numbers: SD is many times the expected profit.
    assert ev.payoff_sd(P, V) > 10 * (12.3 - COST)


def test_return_per_unit_risk_is_profit_over_sd():
    sd = ev.payoff_sd(P, V)
    assert ev.return_per_unit_risk(12.3, COST, sd) == pytest.approx(1.3 / sd)
    assert ev.return_per_unit_risk(5.0, 4.0, 0.0) is None


def test_probabilities_must_sum_to_one():
    with pytest.raises(ValueError):
        ev.expected_value([0.5, 0.4], [1.0, 2.0])


# ---- floats ---------------------------------------------------------------

def test_representative_float_is_the_midpoint_of_the_clipped_tier():
    # Full-range skin: the middle of each tier.
    assert ev.representative_float("Factory New", 0.0, 1.0) == pytest.approx(0.035)
    assert ev.representative_float("Field-Tested", 0.0, 1.0) == pytest.approx(0.265)
    # Capped skins: the tier is clipped to the skin's range first.
    assert ev.representative_float("Factory New", 0.0, 0.05) == pytest.approx(0.025)
    assert ev.representative_float("Minimal Wear", 0.10, 0.70) == pytest.approx(0.125)
    assert ev.representative_float("Battle-Scarred", 0.06, 0.80) == pytest.approx(0.625)
    # Position 0 and 1 are the best and worst float in the tier.
    assert ev.representative_float("Field-Tested", 0.0, 1.0, 0.0) == pytest.approx(0.15)
    assert ev.representative_float("Field-Tested", 0.0, 1.0, 1.0) == pytest.approx(0.38)


def test_a_wear_the_skin_cannot_reach_is_an_error():
    with pytest.raises(ValueError):
        ev.wear_float_range("Factory New", 0.10, 0.70)


def test_min_float_headroom_is_the_most_fragile_outcome():
    # 0.16 is 0.01 from the FT boundary; 0.30 is 0.08 from the nearest.
    assert ev.min_float_headroom([0.30, 0.16]) == pytest.approx(0.01)


# ---- liquidity ------------------------------------------------------------

def test_liquidity_is_the_thinnest_outcome():
    assert ev.liquidity_score([120, 4, 60]) == 4
    assert ev.liquidity_score([120, None]) == 0


def test_expected_days_to_sell_weights_by_probability():
    # 30 sales a month is a day between sales; 3 a month is ten days.
    assert ev.expected_days_to_sell([0.9, 0.1], [30, 3]) == pytest.approx(0.9 + 1.0)
    assert ev.expected_days_to_sell([1.0], [None]) == pytest.approx(60.0)


# ---- price uncertainty ----------------------------------------------------

def test_sale_sigma_recovers_a_known_spread():
    """Simulate lognormal sales and recover sigma from median, min and n."""
    rng = np.random.default_rng(7)
    true_sigma, n = 0.20, 200
    estimates = []
    for _ in range(400):
        sales = 25.0 * np.exp(true_sigma * rng.standard_normal(n))
        estimates.append(ev.sale_sigma(float(np.median(sales)), float(sales.min()), n))
    assert np.mean(estimates) == pytest.approx(true_sigma, rel=0.08)


def test_sale_sigma_falls_back_and_is_capped():
    assert ev.sale_sigma(10.0, None, 50, default=0.25) == 0.25
    assert ev.sale_sigma(10.0, 9.0, 1, default=0.25) == 0.25
    assert ev.sale_sigma(10.0, 0.01, 5, cap=0.6) == 0.6
    assert ev.sale_sigma(10.0, 12.0, 5, default=0.3) == 0.3   # min above the median


def test_median_standard_error_shrinks_with_volume():
    assert ev.median_standard_error(0.2, 100) == pytest.approx(ev.MEDIAN_SE_FACTOR * 0.02)
    assert ev.median_standard_error(0.2, None) == pytest.approx(0.2)
    assert ev.median_standard_error(0.2, 400) < ev.median_standard_error(0.2, 4)


def test_monte_carlo_converges_on_the_point_estimates():
    sigmas = [0.2, 0.3, 0.2, 0.1]
    se = [0.02, 0.15, 0.05, 0.05]
    result = ev.simulate(
        P, V, COST, sale_sigmas=sigmas, price_se=se, draws=200_000,
        rng=np.random.default_rng(1),
    )
    # Mean-one noise: the simulated mean is the point EV, not above it.
    assert result.mean == pytest.approx(12.3, rel=0.02)
    # EV spread matches the closed form.
    assert result.ev_sd == pytest.approx(ev.ev_sd_analytic(P, V, se), rel=0.03)
    assert result.ev_lo < 12.3 < result.ev_hi
    # Price noise adds to the payoff spread; it cannot remove any.
    assert result.sd >= ev.payoff_sd(P, V) * 0.98
    # Price noise changes the hit rate: the common outcome (8, log SD about
    # 0.2) now clears an $11 cost in its upper tail, which the point estimate
    # of 2/30 cannot see. Total log variance is sigma^2 + se^2, mean-one.
    from scipy.stats import norm

    s = math.hypot(0.2, 0.02)
    common_tail = 1 - norm.cdf((math.log(11 / 8) + 0.5 * s * s) / s)
    assert result.prob_profit == pytest.approx(2 / 30 + 0.9 * common_tail, abs=0.006)
    assert result.prob_profit > ev.probability_of_profit(P, V, COST)


def test_monte_carlo_with_no_price_noise_is_the_discrete_distribution():
    zero = [0.0] * 4
    result = ev.simulate(P, V, COST, sale_sigmas=zero, price_se=zero, draws=50_000,
                         rng=np.random.default_rng(2))
    assert result.ev_sd == pytest.approx(0.0, abs=1e-9)
    assert result.p10 == pytest.approx(8.0)
    assert result.sd == pytest.approx(ev.payoff_sd(P, V), rel=0.05)


def test_monte_carlo_is_reproducible_from_a_seed():
    kwargs = dict(sale_sigmas=[0.2] * 4, price_se=[0.1] * 4, draws=2_000)
    a = ev.simulate(P, V, COST, rng=np.random.default_rng(5), **kwargs)
    b = ev.simulate(P, V, COST, rng=np.random.default_rng(5), **kwargs)
    assert a == b


def test_lower_bound_return_penalises_uncertain_prices():
    certain = ev.lower_bound_return(12.3, 0.1, COST)
    noisy = ev.lower_bound_return(12.3, 2.0, COST)
    assert certain == pytest.approx((12.2 - 11.0) / 11.0)
    assert noisy < 0 < certain


# ---- input float uncertainty ----------------------------------------------

def test_input_float_sd_is_the_sd_of_a_mean_of_uniforms():
    # Ten copies, each uniform on a tier 0.07 wide: sqrt(10 * 0.07^2 / 12) / 10.
    assert ev.input_float_sd([0.0], [0.07], [10]) == pytest.approx(0.07 / math.sqrt(120))
    # A zero-width tier adds nothing; the divisor is still all ten inputs.
    mixed = ev.input_float_sd([0.0, 0.5], [0.07, 0.5], [9, 1])
    assert mixed == pytest.approx(math.sqrt(9 * 0.07 ** 2 / 12) / 10)


def test_wear_probabilities_with_an_exact_float_is_one_tier():
    probs = ev.wear_probabilities([0.0, 0.0], [1.0, 1.0], [0.0699, 0.07], 0.0)
    assert probs.shape == (2, 2, 5)
    assert probs[0, 0].tolist() == [1, 0, 0, 0, 0]
    assert probs[0, 1].tolist() == [0, 1, 0, 0, 0]      # a boundary is the upper tier


def test_wear_probabilities_splits_a_knife_edge_float_in_half():
    probs = ev.wear_probabilities([0.0], [1.0], [0.07], [0.005])[0, 0]
    assert probs[:2] == pytest.approx([0.5, 0.5], abs=1e-6)
    assert probs.sum() == pytest.approx(1.0)
    # Three SDs clear of the boundary and the other wear is a 0.13% tail.
    far = ev.wear_probabilities([0.0], [1.0], [0.055], [0.005])[0, 0]
    assert far[1] == pytest.approx(0.00135, abs=1e-5)


def test_wear_probabilities_floor_drops_negligible_tiers():
    probs = ev.wear_probabilities([0.0], [1.0], [0.055], [0.005], floor=0.01)[0, 0]
    assert probs.tolist() == [1, 0, 0, 0, 0]


def test_wear_probabilities_stay_inside_the_outcome_float_range():
    # Range 0.00 to 0.07: the float cannot leave Factory New whatever w does.
    probs = ev.wear_probabilities([0.0], [0.07], [0.99], [0.05])[0, 0]
    assert probs.tolist() == [1, 0, 0, 0, 0]
