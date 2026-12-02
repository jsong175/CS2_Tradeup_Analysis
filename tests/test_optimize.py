"""Phase 4: the MILP against brute force on a problem small enough to enumerate."""

from __future__ import annotations

import itertools

import numpy as np
import pytest

from cs2skins import optimize as opt
from cs2skins.rank import Candidate, Pool

from conftest import AS_OF


def _cand(name: str, collection: str, t: float, cost: float, ask: float | None = -1) -> Candidate:
    return Candidate(
        name=name, collection_id=collection, wear="Factory New", float_value=t, t=t,
        t_lo=t, t_hi=t, cost=cost, lowest_ask=cost if ask == -1 else ask, sale_count=50,
        buy_venue="skinport", csfloat_median=None, skinport_median=cost,
        confidence="high", fee_confirmed=True, two_venues=False,
    )


def _pool(collection: str, candidates: list[Candidate], values: list[list[float]],
          ranges: list[tuple[float, float]] | None = None) -> Pool:
    """`values` is one row of five wear prices per outcome skin."""
    k = len(values)
    ranges = ranges or [(0.0, 1.0)] * k
    net = np.array(values, dtype=float)
    names = np.array([[f"{collection}-out{i} ({w})" for w in ("FN", "MW", "FT", "WW", "BS")]
                      for i in range(k)], dtype=object)
    return Pool(
        collection_id=collection, collection_name=collection, candidates=candidates,
        out_names=names,
        out_min=np.array([r[0] for r in ranges]),
        out_span=np.array([r[1] - r[0] for r in ranges]),
        net=net, sales=np.full((k, 5), 50.0), sigma=np.full((k, 5), 0.2),
        se=np.zeros((k, 5)),          # no shrinkage: lower bound = point value
        venue=np.full((k, 5), "skinport", dtype=object),
        confidence=np.full((k, 5), "high", dtype=object),
        fee_confirmed=np.ones((k, 5), dtype=bool), two_venues=np.zeros((k, 5), dtype=bool),
    )


def _pools() -> list[Pool]:
    """Cheap filler with a dull outcome, dear inputs with a valuable one."""
    filler = _pool(
        "filler",
        [_cand("filler-fn", "filler", 0.03, 1.0), _cand("filler-ft", "filler", 0.25, 0.3)],
        [[4.0, 3.0, 2.0, 1.5, 1.0]],
    )
    prize = _pool(
        "prize",
        [_cand("prize-fn", "prize", 0.04, 6.0), _cand("prize-mw", "prize", 0.11, 3.0)],
        [[100.0, 40.0, 20.0, 10.0, 5.0], [30.0, 15.0, 8.0, 4.0, 2.0]],
    )
    return [filler, prize]


def _brute_force(pools, budget, w_range=(0.0, 1.01), required=None, min_required=1):
    """Every way to split ten inputs over the candidates, scored from scratch."""
    cands = [(g, c) for g, p in enumerate(pools) for c in p.candidates]
    best = None
    for counts in itertools.product(range(11), repeat=len(cands)):
        if sum(counts) != 10:
            continue
        parts = [(c, n) for (_, c), n in zip(cands, counts) if n]
        solution = opt._solution("brute", pools, parts, w_range)
        if solution.cost > budget + 1e-9 or not w_range[0] <= solution.w < w_range[1]:
            continue
        if required is not None:
            got = sum(n for (g, _), n in zip(cands, counts) if g == required)
            if got < min_required:
                continue
        if best is None or solution.objective > best.objective + 1e-12:
            best = solution
    return best


def test_segments_cut_where_an_outcome_changes_wear():
    pool = _pool("p", [_cand("c", "p", 0.1, 1.0)], [[5, 4, 3, 2, 1]], ranges=[(0.0, 0.5)])
    cuts = opt.segments([pool], 0.0, 1.0)
    # A 0..0.5 skin crosses FN/MW/FT/WW/BS at w = 0.14, 0.30, 0.76, 0.90.
    edges = [round(a, 6) for a, _ in cuts] + [round(cuts[-1][1], 6)]
    assert edges == [0.0, 0.14, 0.30, 0.76, 0.90, 1.0]


def test_target_w_range_maps_a_wear_tier_onto_w():
    pool = _pool("p", [_cand("c", "p", 0.1, 1.0)], [[5, 4, 3, 2, 1]], ranges=[(0.10, 0.60)])
    lo, hi = opt.target_w_range(pool, 0, "Field-Tested")
    assert (lo, hi) == (pytest.approx(0.10), pytest.approx(0.56))
    # This skin starts at 0.10, so it can never be Factory New.
    assert opt.target_w_range(pool, 0, "Factory New") is None


@pytest.mark.parametrize("budget", [8.0, 20.0, 35.0, 60.0])
def test_milp_matches_brute_force(budget):
    pools = _pools()
    best, greedy = opt.solve(pools, budget)
    truth = _brute_force(pools, budget)
    assert best.objective == pytest.approx(truth.objective, abs=1e-6)
    assert best.cost <= budget + 1e-9
    assert sum(n for _, n in best.parts) == 10
    assert best.w_range[0] <= best.w < best.w_range[1]
    if greedy is not None:
        assert best.objective >= greedy.objective - 1e-9


def test_mixing_beats_the_best_pure_contract_when_the_budget_binds():
    best, greedy = opt.solve(_pools(), 20.0)
    assert len(best.parts) > 1
    assert best.objective > greedy.objective


def test_an_impossible_budget_has_no_solution():
    best, greedy = opt.solve(_pools(), 1.0)
    assert best is None and greedy is None


def test_a_target_forces_inputs_from_its_collection_and_its_wear():
    pools = _pools()
    w_range = opt.target_w_range(pools[1], 0, "Minimal Wear")     # prize out0 at MW
    best, _ = opt.solve(pools, 25.0, w_range=w_range, required_pool=1, min_required=2)
    truth = _brute_force(pools, 25.0, w_range, required=1, min_required=2)
    assert best.objective == pytest.approx(truth.objective, abs=1e-6)
    assert sum(n for c, n in best.parts if c.collection_id == "prize") >= 2
    target = next(o for o in best.outcomes if o["name"].startswith("prize-out0"))
    assert target["wear"] == "Minimal Wear"
    assert best.target_probability("prize-out0") >= 0.1


def test_the_margin_keeps_w_clear_of_the_boundary_above():
    pools = _pools()
    tight, _ = opt.solve(pools, 60.0)
    safe, _ = opt.solve(pools, 60.0, w_margin=0.01)
    for solution in (tight, safe):
        assert solution is not None
    # With a margin, w sits at least that far under the top of its segment
    # (the reported range is already the narrowed one).
    assert safe.w < safe.w_range[1]
    assert safe.objective <= tight.objective + 1e-9


def test_an_unpriced_outcome_makes_its_pool_unusable_not_free():
    pools = _pools()
    pools[1].net[0, :] = np.nan
    best, _ = opt.solve(pools, 60.0)
    assert all(c.collection_id == "filler" for c, _ in best.parts)


def test_lower_bound_values_shrink_thinly_traded_outcomes():
    pool = _pools()[1]
    pool.se[:] = 0.2
    assert opt.lower_bound_values(pool)[0, 0] == pytest.approx(100.0 * np.exp(-0.2))


def test_buyable_pools_drops_unlisted_and_overpriced_inputs():
    pool = _pool("p", [
        _cand("ok", "p", 0.1, 1.0, ask=1.05),
        _cand("dear", "p", 0.1, 1.0, ask=1.50),
        _cand("unlisted", "p", 0.1, 1.0, ask=None),
    ], [[5, 4, 3, 2, 1]])
    kept = opt.buyable_pools([pool], 0.10)[0]
    assert [c.name for c in kept.candidates] == ["ok"]
    assert len(opt.buyable_pools([pool], None)[0].candidates) == 3


# ---- against the synthetic database ---------------------------------------

def test_optimize_from_the_database(market):
    cfg, con = market
    result = opt.optimize(cfg, con, budget=20.0, as_of=AS_OF)
    best = result["milp"]
    # Ten lottery inputs cost exactly 20 and return 51: nothing beats it.
    assert [(c.name, n) for c, n in best.parts] == [("b1 (Factory New)", 10)]
    assert best.ev == pytest.approx(51.0)
    assert result["milp_rarity"] == "Mil-Spec Grade"


def test_optimize_with_a_target_and_wear(market):
    cfg, con = market
    result = opt.optimize(cfg, con, budget=20.0, target="jackpot", wear="Factory New",
                          as_of=AS_OF)
    best = result["milp"]
    assert best is not None and best.target_probability("jackpot") >= 0.1
    assert next(o for o in best.outcomes if o["name"].startswith("jackpot"))["wear"] == "Factory New"


def test_optimize_reports_an_unknown_target_or_unreachable_wear(market):
    cfg, con = market
    missing = opt.optimize(cfg, con, budget=20.0, target="No Such Skin", as_of=AS_OF)
    assert missing["milp"] is None and "not found" in missing["note"]
    tiny = opt.optimize(cfg, con, budget=0.5, as_of=AS_OF)
    assert tiny["milp"] is None and "budget" in tiny["note"]
