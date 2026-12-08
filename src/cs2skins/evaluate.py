"""Contract metrics: cost, EV, risk, and the Monte Carlo over price uncertainty.

Pure functions only. No database, no network, no config. A contract here is a
discrete random variable: outcome j occurs with probability p_j and pays v_j,
its net sale price at its own wear tier. Cost C is the sum of the input buy
prices. Everything in docs/SCOPE.md "Metrics for each contract" is a function
of (p, v, C), and tests/test_evaluate.py checks each one by hand before any
market data touches it.

Two different uncertainties are kept apart, because they answer different
questions:

  payoff risk    which outcome you draw, and what that one copy then sells
                 for. This is what you live through on a single contract:
                 SD, 10th percentile, probability of profit.
  EV uncertainty how well the median prices themselves are known. A median
                 of 4 sales is a noisy estimate of the price. This is what
                 the ranking uses: the lower-bound return is the point
                 estimate minus one SD of the EV under price uncertainty.

`simulate` produces both from one set of draws.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
from scipy.stats import norm

from .rarity import WEAR_BOUNDARIES, WEAR_TIERS

# 1.2533 = sqrt(pi / 2): the standard error of a sample median is about this
# many times the standard error of the mean, for a roughly normal sample.
MEDIAN_SE_FACTOR = math.sqrt(math.pi / 2.0)


# ---- the point metrics ----------------------------------------------------

def contract_cost(buy_prices: Sequence[float], counts: Sequence[int] | None = None) -> float:
    """C: the sum of the input buy prices (buyer fees already included).

    `counts` lets the same item appear several times: 9 of one skin and 1 of
    another is two prices and counts (9, 1).
    """
    prices = np.asarray(buy_prices, dtype=float)
    n = np.ones_like(prices) if counts is None else np.asarray(counts, dtype=float)
    if prices.shape != n.shape:
        raise ValueError("buy_prices and counts must have the same length")
    if (prices < 0).any() or (n < 0).any():
        raise ValueError("prices and counts must be non-negative")
    return float((prices * n).sum())


def _check(probabilities: Sequence[float], values: Sequence[float]) -> tuple[np.ndarray, np.ndarray]:
    p = np.asarray(probabilities, dtype=float)
    v = np.asarray(values, dtype=float)
    if p.shape != v.shape or p.ndim != 1 or p.size == 0:
        raise ValueError("probabilities and values must be equal-length, non-empty")
    if (p < 0).any() or abs(p.sum() - 1.0) > 1e-9:
        raise ValueError(f"probabilities must be non-negative and sum to 1, got {p.sum()}")
    return p, v


def expected_value(probabilities: Sequence[float], values: Sequence[float]) -> float:
    """EV = sum of p_j * v_j, with v_j net of the sell venue's fee."""
    p, v = _check(probabilities, values)
    return float((p * v).sum())


def expected_return(ev: float, cost: float) -> float:
    """(EV - C) / C: comparable across contracts of different size."""
    if cost <= 0:
        raise ValueError(f"cost must be positive, got {cost}")
    return (ev - cost) / cost


def probability_of_profit(
    probabilities: Sequence[float], values: Sequence[float], cost: float
) -> float:
    """Sum of p_j over outcomes that pay strictly more than the cost."""
    p, v = _check(probabilities, values)
    return float(p[v > cost].sum())


def worst_outcome(values: Sequence[float]) -> float:
    """What you are left holding when the cheapest outcome hits."""
    return float(np.min(np.asarray(values, dtype=float)))


def payoff_quantile(
    probabilities: Sequence[float], values: Sequence[float], q: float = 0.10
) -> float:
    """The q-quantile of the payoff: the smallest v with P(payoff <= v) >= q.

    The 10th percentile is the downside measure in SCOPE.md. For a contract
    with a 90% cheap outcome it equals the cheap outcome, which is the point.
    """
    if not 0.0 < q <= 1.0:
        raise ValueError(f"q must be in (0, 1], got {q}")
    p, v = _check(probabilities, values)
    order = np.argsort(v, kind="stable")
    cumulative = np.cumsum(p[order])
    index = int(np.searchsorted(cumulative, q - 1e-12, side="left"))
    return float(v[order][min(index, len(v) - 1)])


def payoff_sd(probabilities: Sequence[float], values: Sequence[float]) -> float:
    """SD of the payoff at point prices: sqrt(E[v^2] - EV^2)."""
    p, v = _check(probabilities, values)
    mean = (p * v).sum()
    return float(math.sqrt(max((p * v * v).sum() - mean * mean, 0.0)))


def return_per_unit_risk(ev: float, cost: float, sd: float) -> float | None:
    """Expected return divided by the SD of the return. Sharpe-style.

    Both are divided by the same cost, so this is (EV - C) / SD. None when the
    payoff has no spread (a single certain outcome), where the ratio is
    undefined rather than infinite.
    """
    if sd <= 0:
        return None
    return (ev - cost) / sd


# ---- float fragility ------------------------------------------------------

def min_float_headroom(output_floats: Sequence[float]) -> float:
    """Smallest distance from any outcome's float to a wear boundary."""
    return float(
        min(min(abs(f - b) for b in WEAR_BOUNDARIES) for f in output_floats)
    )


def representative_float(
    wear: str, min_float: float, max_float: float, position: float = 0.5
) -> float:
    """The float an input of this wear is evaluated at.

    The wear tier is clipped to the skin's own float range, then `position`
    picks a point inside what is left: 0.5 is the midpoint. A Factory New
    input on a skin capped at 0.00 to 0.08 is evaluated at 0.035, the middle
    of [0.00, 0.07), and a Battle-Scarred one on a 0.06 to 0.80 skin at
    0.625, the middle of [0.45, 0.80].
    """
    low, high = wear_float_range(wear, min_float, max_float)
    if not 0.0 <= position <= 1.0:
        raise ValueError(f"position must be in [0, 1], got {position}")
    return low + position * (high - low)


def wear_float_range(wear: str, min_float: float, max_float: float) -> tuple[float, float]:
    """The floats a copy of this skin at this wear can actually have."""
    for tier in WEAR_TIERS:
        if tier.name == wear:
            low, high = max(tier.lower, min_float), min(tier.upper, max_float)
            if low > high:
                raise ValueError(
                    f"{wear} is outside the skin's float range [{min_float}, {max_float}]"
                )
            return low, high
    raise ValueError(f"unknown wear tier {wear!r}")


# ---- input float uncertainty ----------------------------------------------

def input_float_sd(
    t_lo: Sequence[float],
    t_hi: Sequence[float],
    counts: Sequence[int],
    n_inputs: int | None = None,
) -> float:
    """SD of w when each input's float is uniform inside its own wear tier.

    Prices are per wear name, so buying at the median price buys a float
    somewhere in the tier, not the midpoint. `t_lo` and `t_hi` are the
    normalized floats at the two ends of each input's tier and `counts` how
    many copies of it go in. A uniform on [lo, hi] has variance (hi - lo)^2 / 12,
    the copies are independent, and w is their mean over all inputs.
    """
    lo = np.asarray(t_lo, dtype=float)
    hi = np.asarray(t_hi, dtype=float)
    m = np.asarray(counts, dtype=float)
    if lo.shape != hi.shape or lo.shape != m.shape:
        raise ValueError("t_lo, t_hi and counts must have the same length")
    n = float(n_inputs) if n_inputs else float(m.sum())
    return float(np.sqrt((m * (hi - lo) ** 2 / 12.0).sum()) / n)


def wear_probabilities(
    out_min: Sequence[float],
    out_span: Sequence[float],
    w: Sequence[float] | float,
    w_sd: Sequence[float] | float,
    floor: float = 0.0,
) -> np.ndarray:
    """P(each outcome lands in each wear tier), shape (outcomes, contracts, 5).

    The output float of outcome j is min_j + w * span_j. With w known exactly
    (`w_sd` 0) that is one tier with probability 1, a boundary float going to
    the upper tier. With w uncertain it is treated as normal around `w` (w is
    a mean of ten independent floats, so the normal is a good fit) and the
    mass is split across the tiers the float can reach. No mass is put outside
    the outcome's own float range. Tiers below `floor` are dropped and the
    rest renormalized, so a one-in-a-million tail cannot make a contract
    unpriced.
    """
    if not 0.0 <= floor < 0.2:
        raise ValueError(f"floor must be in [0, 0.2), got {floor}")
    lo = np.asarray(out_min, dtype=float)[:, None, None]
    span = np.asarray(out_span, dtype=float)[:, None, None]
    w_arr = np.atleast_1d(np.asarray(w, dtype=float))
    sd_arr = np.broadcast_to(np.atleast_1d(np.asarray(w_sd, dtype=float)), w_arr.shape)
    mean = lo + w_arr[None, :, None] * span
    sd = sd_arr[None, :, None] * span
    bounds = np.asarray(WEAR_BOUNDARIES, dtype=float)
    spread = sd > 1e-12
    with np.errstate(divide="ignore", invalid="ignore"):
        cdf = np.where(spread, norm.cdf((bounds - mean) / np.where(spread, sd, 1.0)),
                       (mean < bounds).astype(float))
    cdf = np.where(spread & (bounds <= lo), 0.0, cdf)
    cdf = np.where(spread & (bounds >= lo + span), 1.0, cdf)
    shape = cdf.shape[:2] + (1,)
    probs = np.diff(np.concatenate([np.zeros(shape), cdf, np.ones(shape)], axis=2), axis=2)
    if floor > 0.0:
        probs = np.where(probs < floor, 0.0, probs)
        probs = probs / probs.sum(axis=2, keepdims=True)
    return probs


# ---- liquidity ------------------------------------------------------------

def liquidity_score(sale_counts: Sequence[float | None]) -> int:
    """Recent sales of the thinnest outcome. A contract is as liquid as that.

    A missing count is zero: an outcome nobody has sold cannot be assumed
    sellable. This is the number the minimum-sale-count filter reads.
    """
    return int(min((c or 0) for c in sale_counts))


def expected_days_to_sell(
    probabilities: Sequence[float],
    sale_counts: Sequence[float | None],
    window_days: float = 30.0,
) -> float:
    """Probability-weighted days between sales of the outcome you end up with.

    window / sales is the average gap between two sales of that item, a proxy
    for how long a fairly priced listing waits. An outcome with no sales is
    charged the whole window twice over, so it is visible, not infinite.
    """
    p = np.asarray(probabilities, dtype=float)
    gaps = np.array(
        [window_days / c if c and c > 0 else 2.0 * window_days for c in sale_counts]
    )
    return float((p * gaps).sum())


# ---- price uncertainty ----------------------------------------------------

def expected_max_normal(n: int) -> float:
    """E[max of n standard normals], by Blom's approximation.

    The cheapest of n sales sits about this many log-SDs below the median, so
    dividing the observed log gap by it recovers the SD.
    """
    if n < 2:
        raise ValueError("needs at least two observations")
    return float(norm.ppf((n - 0.375) / (n + 0.25)))


def sale_sigma(
    median: float | None,
    low: float | None,
    sale_count: int | None,
    *,
    default: float = 0.25,
    cap: float = 0.60,
) -> float:
    """Log SD of a single sale around the median, fitted to window aggregates.

    Skinport gives a median, a minimum, a maximum and a count, not the sales
    themselves. Treating log prices as normal, the minimum of n sales sits
    E[max of n normals] SDs below the median, so

        sigma = ln(median / min) / E[max of n standard normals].

    Only the lower half of the range is used. The maximum is dominated by
    stickered and low-float copies (an AK-47 Redline window ran 13 to 485 EUR
    around a 23 EUR median), a premium a generic copy does not earn.

    Falls back to `default` when there is no usable minimum, and is capped so
    one mispriced sale cannot make an item look like a lottery ticket.
    """
    if (
        median is None or low is None or sale_count is None
        or sale_count < 2 or median <= 0 or low <= 0 or low >= median
    ):
        return min(default, cap)
    sigma = math.log(median / low) / expected_max_normal(int(sale_count))
    return float(min(max(sigma, 0.0), cap))


def median_standard_error(sigma: float, sale_count: int | None) -> float:
    """Log standard error of the median price: 1.2533 * sigma / sqrt(n).

    With no count the median is no better known than a single sale.
    """
    if not sale_count or sale_count < 1:
        return sigma
    return MEDIAN_SE_FACTOR * sigma / math.sqrt(sale_count)


def ev_sd_analytic(
    probabilities: Sequence[float], values: Sequence[float], price_se: Sequence[float]
) -> float:
    """SD of the EV when each median has an independent lognormal error.

    Var(sum p_j v_j e_j) with E[e_j] = 1 and Var(e_j) = exp(se_j^2) - 1. The
    Monte Carlo estimates the same thing; this closed form is used to choose
    which contracts are worth simulating, and to test the simulation.
    """
    p, v = _check(probabilities, values)
    se = np.asarray(price_se, dtype=float)
    return float(math.sqrt(((p * v) ** 2 * np.expm1(se ** 2)).sum()))


@dataclass(frozen=True)
class MonteCarloResult:
    draws: int
    mean: float            # mean payoff
    sd: float              # SD of the payoff, price risk included
    p10: float             # 10th percentile payoff
    prob_profit: float
    ev_sd: float           # SD of the EV under median-price uncertainty
    ev_lo: float           # lower end of the EV interval
    ev_hi: float


def simulate(
    probabilities: Sequence[float],
    values: Sequence[float],
    cost: float,
    *,
    sale_sigmas: Sequence[float],
    price_se: Sequence[float],
    draws: int = 10_000,
    interval: tuple[float, float] = (0.05, 0.95),
    rng: np.random.Generator | None = None,
) -> MonteCarloResult:
    """Simulate a contract where the outcome and its price are both random.

    Each draw:
      1. shifts every outcome's price level by a lognormal error with log SD
         `price_se` (how well that median is known) and records the EV at those
         prices. The spread of this EV across draws is the EV uncertainty.
      2. draws one outcome from the odds and sells it at that level times a
         second lognormal with log SD `sale_sigmas` (one sale around the
         median). The spread of this payoff is the payoff risk.

    Both lognormals are mean-one (the exp(-s^2 / 2) correction), so the
    simulated mean converges on the point EV instead of drifting above it:
    the stored median is treated as the price you expect, with noise around
    it, not as the floor of a right-skewed distribution.
    """
    p, v = _check(probabilities, values)
    sigma = np.asarray(sale_sigmas, dtype=float)
    se = np.asarray(price_se, dtype=float)
    if sigma.shape != p.shape or se.shape != p.shape:
        raise ValueError("sale_sigmas and price_se must match the outcomes")
    if draws < 2:
        raise ValueError("draws must be at least 2")
    rng = rng or np.random.default_rng()

    level = v * np.exp(se * rng.standard_normal((draws, p.size)) - 0.5 * se ** 2)
    ev = level @ p

    picked = rng.choice(p.size, size=draws, p=p)
    rows = np.arange(draws)
    noise = np.exp(
        sigma[picked] * rng.standard_normal(draws) - 0.5 * sigma[picked] ** 2
    )
    payoff = level[rows, picked] * noise

    lo, hi = np.quantile(ev, interval)
    return MonteCarloResult(
        draws=draws,
        mean=float(payoff.mean()),
        sd=float(payoff.std(ddof=1)),
        p10=float(np.quantile(payoff, 0.10)),
        prob_profit=float((payoff > cost).mean()),
        ev_sd=float(ev.std(ddof=1)),
        ev_lo=float(lo),
        ev_hi=float(hi),
    )


def lower_bound_return(ev: float, ev_sd: float, cost: float) -> float:
    """The ranking key: expected return at the EV minus one SD of the EV."""
    return expected_return(ev - ev_sd, cost)
