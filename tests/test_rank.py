"""Enumeration, filtering and ranking against the synthetic market in conftest."""

from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from cs2skins import rank
from cs2skins.prices import csfloat
from cs2skins.rank import Candidate

from conftest import AS_OF, name_of, seed_market


def _cand(name: str, t: float, cost: float) -> Candidate:
    return Candidate(
        name=name, collection_id="c", wear="Factory New", float_value=t, t=t,
        t_lo=t, t_hi=t, cost=cost, lowest_ask=cost, sale_count=50,
        buy_venue="skinport", csfloat_median=None, skinport_median=cost,
        confidence="high", fee_confirmed=True, two_venues=False,
    )


def _row(con, like: str) -> dict:
    frame = con.execute(
        "SELECT * FROM contract_evaluations WHERE description LIKE ?", [like]
    ).fetch_df()
    assert len(frame) == 1, f"{len(frame)} rows match {like!r}"
    return frame.iloc[0].to_dict()


# ---- pure pieces ----------------------------------------------------------

def test_pareto_frontier_drops_items_beaten_on_both_price_and_float():
    kept = rank.pareto_frontier([
        _cand("fn-dear", 0.03, 5.0),
        _cand("mw-mid", 0.10, 2.0),
        _cand("mw-worse", 0.12, 2.5),    # worse float AND dearer than mw-mid
        _cand("ft-cheap", 0.26, 1.0),
        _cand("bs-dear", 0.70, 1.5),     # worse float AND dearer than ft-cheap
    ])
    assert [c.name for c in kept] == ["fn-dear", "mw-mid", "ft-cheap"]


def test_wear_index_puts_a_boundary_float_in_the_upper_tier():
    floats = np.array([0.0, 0.0699, 0.07, 0.15, 0.38, 0.45, 1.0])
    assert rank.wear_index(floats).tolist() == [0, 0, 1, 2, 3, 4, 4]


def test_contract_id_ignores_the_order_of_the_parts():
    a = rank.contract_id("normal", [("x", 9), ("y", 1)])
    assert a == rank.contract_id("normal", [("y", 1), ("x", 9)])
    assert a != rank.contract_id("normal", [("x", 8), ("y", 2)])
    assert a != rank.contract_id("stattrak", [("x", 9), ("y", 1)])


def test_apply_filters_ranks_survivors_by_lower_bound_return():
    frame = pd.DataFrame({
        "contract_id": ["a", "b", "c", "d", "e"],
        "mc_prob_profit": [0.9, 0.2, 0.8, 0.7, 0.9],
        "min_outcome_sales": [50, 50, 3, 50, 50],
        "lower_bound_return": [0.10, 0.90, 0.80, 0.30, 0.20],
        "ask_premium": [0.0, 0.0, 0.0, 0.05, 0.50],
    })
    out = rank.apply_filters(frame, prob_floor=0.3, min_sales=8, max_ask_premium=0.10)
    # b fails the probability floor, c the sale count, e is 50% dearer at ask.
    assert out.set_index("contract_id")["passes_filters"].to_dict() == {
        "a": True, "b": False, "c": False, "d": True, "e": False}
    ranks = out.set_index("contract_id")["rank"]
    assert (ranks["d"], ranks["a"]) == (1, 2)
    assert ranks[["b", "c", "e"]].isna().all()


def test_an_unlisted_input_fails_the_buyability_filter():
    frame = pd.DataFrame({
        "contract_id": ["a"], "mc_prob_profit": [0.9], "min_outcome_sales": [50],
        "lower_bound_return": [0.1], "ask_premium": [None],
    })
    assert not rank.apply_filters(frame, 0.3, 8, 0.10)["passes_filters"].iloc[0]
    assert rank.apply_filters(frame, 0.3, 8, None)["passes_filters"].iloc[0]


# ---- end to end -----------------------------------------------------------

def test_the_scope_example_contract_is_found_and_priced(market):
    cfg, con = market
    report = rank.evaluate_contracts(cfg, con, AS_OF)
    assert report.stored > 0 and not report.warnings

    row = _row(con, "9x a1 (FN) + 1x b1 (FN)%")
    assert row["kind"] == "pair"
    assert row["cost_usd"] == pytest.approx(11.0)
    assert row["ev_usd"] == pytest.approx(12.3)
    assert row["expected_return"] == pytest.approx(1.3 / 11.0)
    assert row["prob_profit"] == pytest.approx(2 / 30)
    assert row["worst_usd"] == pytest.approx(3.0)
    assert row["p10_usd"] == pytest.approx(8.0)
    assert row["n_outcomes"] == 4
    # All inputs sit at the Factory New midpoint, 0.035, on 0..1 skins.
    assert row["w"] == pytest.approx(0.035)
    assert row["mc_mean_usd"] == pytest.approx(12.3, rel=0.15)
    assert row["lower_bound_return"] < row["expected_return"]

    odds = dict(con.execute(
        "SELECT market_hash_name, probability FROM contract_outcomes WHERE contract_id = ?",
        [row["contract_id"]],
    ).fetchall())
    assert odds[name_of("a_out", "Factory New")] == pytest.approx(0.9)
    assert odds[name_of("jackpot", "Factory New")] == pytest.approx(1 / 30)
    assert sum(odds.values()) == pytest.approx(1.0)


def test_a_lottery_ticket_is_stored_but_not_ranked(market):
    """Positive EV with a 7% hit rate is exactly what the probability floor drops."""
    cfg, con = market
    rank.evaluate_contracts(cfg, con, AS_OF)
    row = _row(con, "9x a1 (FN) + 1x b1 (FN)%")
    assert row["expected_profit_usd"] > 0
    assert not row["passes_filters"]
    assert pd.isna(row["rank"])


def test_ranked_contracts_are_ordered_by_lower_bound_return(market):
    cfg, con = market
    rank.evaluate_contracts(cfg, con, AS_OF)
    table = rank.ranked_table(con, AS_OF, limit=50)
    assert len(table) > 0
    assert table["rank"].tolist() == list(range(1, len(table) + 1))
    assert table["lower_bound_return"].is_monotonic_decreasing
    # Ten lottery inputs: every outcome is in the lottery pool, P(profit) = 2/3.
    best = table.iloc[0]
    assert best["description"].startswith("10x b1 (FN)")
    assert best["expected_return"] == pytest.approx((51.0 - 20.0) / 20.0)


def test_mixing_wears_moves_the_float_and_the_outcome_wear(market):
    """5 FN + 5 FT of the same skin averages to w = 0.15: a Field-Tested output."""
    cfg, con = market
    rank.evaluate_contracts(cfg, con, AS_OF)
    wears = dict(con.execute(
        """
        SELECT e.description, o.wear FROM contract_evaluations e
        JOIN contract_outcomes o USING (as_of, contract_id)
        WHERE e.kind = 'single' AND e.description LIKE '%a1%'
        """
    ).fetchall())
    pure_fn = [w for d, w in wears.items() if d.startswith("10x a1 (FN)")]
    pure_ft = [w for d, w in wears.items() if d.startswith("10x a1 (FT)")]
    assert not pure_fn or pure_fn == ["Factory New"]
    assert not pure_ft or pure_ft == ["Field-Tested"]


def test_every_single_pool_keeps_its_best_contract_even_at_a_loss(market):
    """The boring pool cannot make money, and is stored anyway for the history."""
    cfg, con = market
    rank.evaluate_contracts(cfg, con, AS_OF)
    boring = con.execute(
        "SELECT expected_profit_usd FROM contract_evaluations "
        "WHERE kind = 'single' AND description LIKE '%Boring%'"
    ).fetchall()
    assert len(boring) == 1 and boring[0][0] < 0


def test_inputs_that_cannot_be_bought_near_the_model_price_are_not_ranked(tmp_path, market):
    cfg, con = market
    con.execute("DELETE FROM fair_value")
    con.execute("DELETE FROM price_observations")
    seed_market(con, overrides={name_of("b1", "Factory New"): {"lowest_ask_usd": 9.0}})
    rank.evaluate_contracts(cfg, con, AS_OF)
    ranked = con.execute(
        "SELECT COUNT(*) FROM contract_evaluations e JOIN contract_inputs i "
        "USING (as_of, contract_id) WHERE e.passes_filters AND i.market_hash_name LIKE 'b1%'"
    ).fetchall()[0][0]
    assert ranked == 0


def test_an_unpriced_outcome_drops_the_contract(market):
    cfg, con = market
    con.execute("DELETE FROM fair_value WHERE market_hash_name = ?",
                [name_of("dud", "Factory New")])
    rank.evaluate_contracts(cfg, con, AS_OF)
    # Anything that could land a Factory New dud is gone.
    uses_lottery_fn = con.execute(
        "SELECT COUNT(*) FROM contract_outcomes WHERE market_hash_name = ?",
        [name_of("jackpot", "Factory New")],
    ).fetchall()[0][0]
    assert uses_lottery_fn == 0


def test_excluded_collections_never_enter_a_contract(market, monkeypatch):
    cfg, con = market
    monkeypatch.setitem(cfg.evaluate, "exclude_collections", [{"id": "lottery", "reason": "x"}])
    rank.evaluate_contracts(cfg, con, AS_OF)
    assert con.execute(
        "SELECT COUNT(*) FROM contract_inputs WHERE collection_id = 'lottery'"
    ).fetchall()[0][0] == 0


def test_rerunning_a_date_replaces_its_rows(market):
    cfg, con = market
    first = rank.evaluate_contracts(cfg, con, AS_OF)
    second = rank.evaluate_contracts(cfg, con, AS_OF)
    assert first.stored == second.stored
    total = con.execute("SELECT COUNT(*) FROM contract_evaluations").fetchall()[0][0]
    assert total == second.stored


def test_monte_carlo_is_reproducible_across_runs(market):
    cfg, con = market
    rank.evaluate_contracts(cfg, con, AS_OF)
    a = con.execute("SELECT contract_id, mc_mean_usd FROM contract_evaluations ORDER BY 1").fetchall()
    rank.evaluate_contracts(cfg, con, AS_OF)
    b = con.execute("SELECT contract_id, mc_mean_usd FROM contract_evaluations ORDER BY 1").fetchall()
    assert a == b


def test_top_contract_names_are_queued_for_csfloat(market, monkeypatch):
    cfg, con = market
    report = rank.evaluate_contracts(cfg, con, AS_OF)
    queued = dict(con.execute(
        "SELECT market_hash_name, role FROM csfloat_topup_queue"
    ).fetchall())
    assert report.topup_queued == len(queued) > 0
    assert queued[name_of("b1", "Factory New")] == "input"
    assert queued[name_of("jackpot", "Factory New")] == "outcome"

    # ... and the CSFloat queue picks them up although they are cheap-tier.
    monkeypatch.setattr(csfloat, "utcnow", lambda: pd.Timestamp(AS_OF).to_pydatetime())
    chosen, summary = csfloat.queue(cfg, con, list(queued))
    assert set(chosen) == set(queued)
    assert "contract top-up" in summary


def test_an_older_date_does_not_touch_the_top_up_queue(market):
    cfg, con = market
    earlier = AS_OF - timedelta(days=1)
    seed_market(con, as_of=earlier)
    rank.evaluate_contracts(cfg, con, AS_OF)
    before = con.execute("SELECT COUNT(*) FROM csfloat_topup_queue").fetchall()[0][0]
    con.execute("DELETE FROM csfloat_topup_queue")
    rank.evaluate_contracts(cfg, con, earlier)
    assert before > 0
    assert con.execute("SELECT COUNT(*) FROM csfloat_topup_queue").fetchall()[0][0] == 0


def test_no_fair_value_is_reported_not_raised(market):
    cfg, con = market
    report = rank.evaluate_contracts(cfg, con, date(2020, 1, 1))
    assert report.stored == 0
    assert any("no fair value" in w for w in report.warnings)


# ---- input float model ----------------------------------------------------

def _knife_edge_pool(t_lo: float, t_hi: float) -> rank.Pool:
    """One input whose midpoint lands the single outcome just under 0.07:
    Factory New pays 10, Minimal Wear pays 2."""
    cand = Candidate(
        name="in (Factory New)", collection_id="c", wear="Factory New",
        float_value=0.069, t=0.069, t_lo=t_lo, t_hi=t_hi, cost=0.5, lowest_ask=0.5,
        sale_count=50, buy_venue="skinport", csfloat_median=None,
        skinport_median=0.5, confidence="high", fee_confirmed=True, two_venues=False,
    )
    grid = lambda fill, dtype=float: np.full((1, 5), fill, dtype=dtype)
    net = np.array([[10.0, 2.0, np.nan, np.nan, np.nan]])
    return rank.Pool(
        collection_id="c", collection_name="C", candidates=[cand],
        out_names=np.array([["out (FN)", "out (MW)", None, None, None]], dtype=object),
        out_min=np.array([0.0]), out_span=np.array([1.0]),
        net=net, sales=grid(100.0), sigma=grid(0.2), se=grid(0.02),
        venue=grid("skinport", object), confidence=grid("high", object),
        fee_confirmed=grid(True, bool), two_venues=grid(False, bool),
    )


def test_point_model_prices_a_knife_edge_contract_at_the_better_wear():
    pool = _knife_edge_pool(0.049, 0.089)
    grid = rank._evaluate_grid(pool, pool, same=True)
    assert grid["ev"][0] == pytest.approx(10.0)


def test_uniform_model_prices_a_knife_edge_contract_as_a_mix_of_wears():
    pool = _knife_edge_pool(0.049, 0.089)
    grid = rank._evaluate_grid(pool, pool, same=True, spread=1.0, floor=0.01)
    # w is normal around 0.069 with SD 0.04 / sqrt(120); the boundary is 0.001 away.
    from scipy.stats import norm
    p_fn = norm.cdf(0.001 / (0.04 / np.sqrt(120)))
    assert grid["priced"][0]
    assert grid["ev"][0] == pytest.approx(p_fn * 10.0 + (1 - p_fn) * 2.0)
    assert 2.0 < grid["ev"][0] < 10.0


def test_uniform_model_matches_the_point_model_away_from_a_boundary():
    pool = _knife_edge_pool(0.068, 0.070)     # a tier too narrow to reach 0.07
    point = rank._evaluate_grid(pool, pool, same=True)
    spread = rank._evaluate_grid(pool, pool, same=True, spread=1.0, floor=0.01)
    assert spread["ev"][0] == pytest.approx(point["ev"][0])
    assert spread["ev_sd"][0] == pytest.approx(point["ev_sd"][0])


def test_uniform_model_stores_outcome_probabilities_that_sum_to_one(market, monkeypatch):
    cfg, con = market
    monkeypatch.setitem(cfg.evaluate, "input_float_model", "uniform")
    report = rank.evaluate_contracts(cfg, con, AS_OF)
    assert report.stored > 0
    totals = con.execute(
        "SELECT SUM(probability) FROM contract_outcomes GROUP BY contract_id"
    ).fetchall()
    assert totals and all(abs(total - 1.0) < 1e-9 for (total,) in totals)
