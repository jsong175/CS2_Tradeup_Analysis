"""Phase 2 fitting functions, on synthetic data with a known answer."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from cs2skins import validate


def test_loglog_fit_recovers_a_known_slope_and_scatter():
    rng = np.random.default_rng(3)
    x = np.exp(rng.uniform(np.log(5), np.log(200), 400))
    # Skinport 4% below CSFloat with 10% lognormal scatter and slope exactly 1.
    y = 0.96 * x * np.exp(0.10 * rng.standard_normal(400))
    fit = validate.loglog_fit(x, y, n_boot=400, rng=rng)
    assert fit.n == 400
    assert fit.slope == pytest.approx(1.0, abs=0.02)
    assert fit.slope_ci[0] < 1.0 < fit.slope_ci[1]
    assert fit.resid_sd == pytest.approx(0.10, rel=0.15)
    assert fit.resid_sd_ci[0] < 0.10 < fit.resid_sd_ci[1]
    assert np.exp(fit.intercept) == pytest.approx(0.96, abs=0.05)
    assert fit.median_ratio == pytest.approx(0.96, abs=0.02)
    assert fit.r2 > 0.98


def test_loglog_fit_detects_a_slope_that_is_not_one():
    """A premium that shrinks with price, like Steam's: slope below 1."""
    rng = np.random.default_rng(4)
    x = np.exp(rng.uniform(0, 5, 300))
    y = 1.5 * x ** 0.92 * np.exp(0.05 * rng.standard_normal(300))
    fit = validate.loglog_fit(x, y, n_boot=300, rng=rng)
    assert fit.slope == pytest.approx(0.92, abs=0.01)
    assert fit.slope_ci[1] < 1.0


def test_loglog_fit_refuses_too_few_or_unusable_points():
    assert validate.loglog_fit(np.array([1.0, 2.0]), np.array([1.0, 2.0])) is None
    assert validate.loglog_fit(np.full(20, 5.0), np.arange(1.0, 21.0)) is None
    # Non-positive and missing prices are dropped before fitting.
    x = np.array([0.0, np.nan] + [float(v) for v in range(1, 21)])
    fit = validate.loglog_fit(x, x.copy(), n_boot=50)
    assert fit.n == 20 and fit.slope == pytest.approx(1.0)


def _pairs(n: int, premium: float, seed: int = 0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    base = np.exp(rng.uniform(np.log(6), np.log(150), n))
    raw = base * premium * np.exp(0.03 * rng.standard_normal(n))
    return pd.DataFrame({
        "market_hash_name": [f"n{i}" for i in range(n)],
        "tier": "mid",
        "csfloat_usd": raw,
        "csfloat_base_usd": base,
        "csfloat_sales": 20,
        "skinport_usd": base * 0.97,
        "skinport_sales": 40,
    })


def test_csfloat_premium_measures_the_raw_over_base_ratio():
    summary = validate.csfloat_premium(_pairs(200, 1.08), n_boot=300)["mid"]
    assert summary.n == 200
    assert summary.median == pytest.approx(1.08, abs=0.01)
    low, high = summary.median_ci
    assert low <= summary.median <= high and high - low < 0.03
    assert summary.share_above_5pct > 0.7
    # No premium: the ratio sits at 1 and few names clear 5%.
    flat = validate.csfloat_premium(_pairs(200, 1.0), n_boot=300)["mid"]
    assert flat.median == pytest.approx(1.0, abs=0.01)
    assert flat.share_above_5pct < 0.1
    # A tier with too few names is reported as missing, not as a number.
    assert validate.csfloat_premium(_pairs(200, 1.0), n_boot=50)["high"] is None


def test_thin_medians_are_left_out_of_the_venue_comparison():
    pairs = _pairs(100, 1.0)
    pairs.loc[:79, "csfloat_sales"] = 2
    fits = validate.cross_venue_agreement(pairs, min_sales=5)
    assert fits["mid"].n == 20
    assert fits["cheap"] is None


def test_tracking_says_which_csfloat_price_skinport_follows():
    result = validate.which_csfloat_price_tracks_skinport(_pairs(200, 1.10))
    # Skinport was built 3% under base, so base is the closer of the two.
    assert result["mad_base"] < result["mad_raw"]
    assert result["median_gap_base"] == pytest.approx(np.log(0.97), abs=0.005)


def _windows(seed: int = 1) -> pd.DataFrame:
    """7-day medians whose error shrinks like 1 / sqrt(n) onto a 3% floor."""
    rng = np.random.default_rng(seed)
    rows = []
    for n in [1, 2, 3, 4, 5, 6, 8, 10, 15, 20, 30, 50, 100]:
        for _ in range(400):
            error = np.hypot(0.25 / np.sqrt(n), 0.03) * rng.standard_normal()
            rows.append({"sales_7": n, "sales_30": 200, "median_30": 10.0,
                         "median_7": 10.0 * np.exp(error)})
    return pd.DataFrame(rows)


def test_median_noise_falls_with_sale_count_and_flattens():
    noise = validate.median_noise_by_sale_count(_windows())
    gaps = noise.set_index("min_sales_in_bin")["median_gap"]
    assert gaps[1] > gaps[5] > gaps[20]
    assert gaps[1] == pytest.approx(0.6745 * np.hypot(0.25, 0.03), rel=0.2)
    assert gaps[100] == pytest.approx(0.6745 * np.hypot(0.025, 0.03), rel=0.25)
    assert (noise["n"] == 400).all()


def test_reference_medians_must_be_deep():
    windows = _windows()
    windows["sales_30"] = 10
    assert validate.median_noise_by_sale_count(windows, reference_min_sales=60).empty


def test_recommended_minimum_is_where_the_curve_reaches_its_floor():
    noise = pd.DataFrame({
        "min_sales_in_bin": [1, 2, 3, 4, 5, 6, 8, 10, 15, 20, 30, 50],
        "n": [100] * 12,
        "median_gap": [.30, .20, .15, .12, .10, .074, .050, .037, .036, .037, .036, .030],
        "p90_gap": [0.5] * 12,
    })
    assert validate.noise_floor(noise) == pytest.approx((0.037 + 0.036 + 0.030) / 3)
    assert validate.recommend_min_sale_count(noise, floor_ratio=1.5) == 8
    assert validate.recommend_min_sale_count(noise, floor_ratio=1.1) == 10
    # A lucky thin bin cannot set the answer once a worse bin sits above it.
    noise.loc[noise["min_sales_in_bin"] == 3, "median_gap"] = 0.01
    assert validate.recommend_min_sale_count(noise, floor_ratio=1.5) == 8
    # Bins too small to judge are skipped.
    noise.loc[noise["min_sales_in_bin"] == 8, "n"] = 5
    assert validate.recommend_min_sale_count(noise, floor_ratio=1.5) == 10


def test_no_recommendation_without_deep_bins():
    noise = pd.DataFrame({"min_sales_in_bin": [1, 2], "n": [50, 50],
                          "median_gap": [0.3, 0.2], "p90_gap": [0.5, 0.4]})
    assert validate.recommend_min_sale_count(noise) is None
