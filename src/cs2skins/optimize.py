"""Phase 4: choose the ten inputs, given a budget and optionally a target.

The evaluator (rank.py) scores contracts it is handed: one or two items. The
optimizer searches the whole space of ten-input mixes at one rarity, any number
of collections, for the mix with the best lower-bound expected profit that
fits the budget and, if a target outcome is named, lands the average
normalized float w inside the target's wanted wear tier.

Why this is an integer program and where the trick is:

  variables    x_i = how many copies of candidate input i to buy (integer 0..10)
  constraints  sum x_i = 10
               sum cost_i * x_i <= budget
               10 * w_lo <= sum t_i * x_i < 10 * w_hi     (t_i = normalized float)
               sum of x_i over the target's collection >= a minimum
  objective    expected value - cost

Expected value is sum over collections of (n_c / 10) * (mean value of that
collection's outcomes), which is linear in x as long as each outcome's value is
a constant. It is not: an outcome's value depends on its wear tier, which
depends on w, which depends on x. But it is a step function of w, so the w
axis is cut at every point where any outcome changes tier. Inside one segment
every outcome's wear is fixed, the objective is linear, and scipy's `milp`
solves it exactly. The best segment wins.

"Lower-bound" value: each outcome is valued at its net price shrunk by one
standard error of its median, so thinly traded outcomes count for less. This
is harsher than the ranking's EV-minus-one-SD because it shrinks every outcome
at once, as if all the price errors went the wrong way together.

The greedy baseline is the best contract made of ten copies of one item. The
gap between it and the MILP answer is what mixing buys.

Input floats are representative (rank.py), so a solution's w is where the mix
lands if each input sits mid-tier. Buying real items means checking the actual
floats against the reported w range.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date

import duckdb
import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp

from . import evaluate as ev
from .config import Config
from .db import scalar
from dataclasses import replace

from .rank import BOUNDS, N_INPUTS, WEAR_NAMES, Candidate, Pool, load_pools, wear_index
from .rarity import WEAR_ORDER, WEAR_TIERS, next_rarity

EPS = 1e-6


@dataclass
class Solution:
    method: str                          # milp | greedy
    parts: list[tuple[Candidate, int]]
    cost: float
    w: float
    w_range: tuple[float, float]         # the segment the float must stay inside
    objective: float                     # lower-bound expected profit
    ev: float                            # point expected value
    outcomes: list[dict] = field(default_factory=list)

    @property
    def expected_return(self) -> float:
        return ev.expected_return(self.ev, self.cost)

    @property
    def lower_bound_return(self) -> float:
        return self.objective / self.cost

    def target_probability(self, name: str) -> float:
        return sum(o["probability"] for o in self.outcomes if o["name"].startswith(name))

    def describe(self) -> str:
        mix = " + ".join(f"{n}x {c.name}" for c, n in self.parts)
        return (
            f"{self.method}: {mix}; cost {self.cost:.2f}, EV {self.ev:.2f} "
            f"({self.expected_return:+.1%}), lower-bound profit {self.objective:+.2f}, "
            f"w {self.w:.4f} in [{self.w_range[0]:.4f}, {self.w_range[1]:.4f})"
        )


def lower_bound_values(pool: Pool) -> np.ndarray:
    """(k, 5) outcome values shrunk by one standard error. NaN where unpriced."""
    return pool.net * np.exp(-pool.se)


def segments(pools: list[Pool], w_lo: float, w_hi: float) -> list[tuple[float, float]]:
    """Cut [w_lo, w_hi) wherever any outcome of any pool changes wear tier."""
    cuts = {w_lo, w_hi}
    for pool in pools:
        for low, span in zip(pool.out_min, pool.out_span):
            if span <= 1e-12:
                continue
            for boundary in BOUNDS:
                point = (boundary - low) / span
                if w_lo < point < w_hi:
                    cuts.add(round(float(point), 12))
    ordered = sorted(cuts)
    return [(a, b) for a, b in zip(ordered, ordered[1:]) if b - a > 1e-9]


def pool_values(pools: list[Pool], w: float, lower_bound: bool = True) -> np.ndarray:
    """Mean outcome value of each pool at normalized float w. NaN if unpriced."""
    values = np.empty(len(pools))
    for g, pool in enumerate(pools):
        idx = wear_index(pool.out_min + w * pool.out_span)
        table = lower_bound_values(pool) if lower_bound else pool.net
        values[g] = np.take_along_axis(table, idx[:, None], axis=1).mean()
    return values


def target_w_range(pool: Pool, skin_index: int, wear: str) -> tuple[float, float] | None:
    """The w interval that lands one outcome skin in the wanted wear tier."""
    tier = WEAR_TIERS[WEAR_ORDER[wear]]
    low, span = pool.out_min[skin_index], pool.out_span[skin_index]
    if span <= 1e-12:
        return (0.0, 1.0) if tier.lower <= low < tier.upper else None
    lo = max((tier.lower - low) / span, 0.0)
    hi = min((tier.upper - low) / span, 1.0 + EPS)
    return (lo, hi) if lo < hi else None


def solve(
    pools: list[Pool],
    budget: float,
    *,
    w_range: tuple[float, float] = (0.0, 1.0 + EPS),
    required_pool: int | None = None,
    min_required: int = 1,
    w_margin: float = 0.0,
    time_limit: float = 5.0,
) -> tuple[Solution | None, Solution | None]:
    """Best mix by MILP and the best pure contract. Either may be None.

    Pure given the pools: no database, no config.
    """
    cands = [(g, c) for g, pool in enumerate(pools) for c in pool.candidates]
    if not cands:
        return None, None
    group = np.array([g for g, _ in cands])
    cost = np.array([c.cost for _, c in cands])
    t = np.array([c.t for _, c in cands])

    best: Solution | None = None
    greedy: Solution | None = None
    for lo, seg_hi in segments(pools, *w_range):
        mid = (lo + seg_hi) / 2.0
        # Stay `w_margin` clear of the boundary above, where a slightly worse
        # real float would tip an outcome into the next wear tier. Segments
        # narrower than the margin are skipped: nothing lands in them safely.
        hi = seg_hi - w_margin if seg_hi < 1.0 else seg_hi
        if hi <= lo:
            continue
        value = pool_values(pools, mid)                  # per pool, may be NaN
        usable = ~np.isnan(value[group])
        score = np.where(usable, np.nan_to_num(value)[group] / N_INPUTS - cost, -np.inf)

        # Greedy baseline: ten copies of one item whose own float is in range.
        ok = usable & (t >= lo) & (t < hi) & (N_INPUTS * cost <= budget + EPS)
        if required_pool is not None:
            ok &= group == required_pool
        if ok.any():
            i = int(np.argmax(np.where(ok, score, -np.inf)))
            if greedy is None or N_INPUTS * score[i] > greedy.objective:
                greedy = _solution("greedy", pools, [(cands[i][1], N_INPUTS)], (lo, hi))

        # No mix can beat ten copies of the best-scoring item, so a segment
        # whose bound is below the incumbent is not worth a solve.
        if not usable.any() or (best and N_INPUTS * score[usable].max() <= best.objective):
            continue

        rows = [np.ones(len(cands)), cost, t]
        lower = [N_INPUTS, 0.0, N_INPUTS * lo]
        upper = [N_INPUTS, budget, N_INPUTS * hi - 1e-7]
        if required_pool is not None:
            rows.append((group == required_pool).astype(float))
            lower.append(min_required)
            upper.append(N_INPUTS)
        result = milp(
            c=-np.where(usable, score, 0.0),
            constraints=LinearConstraint(np.vstack(rows), lower, upper),
            integrality=np.ones(len(cands)),
            bounds=Bounds(0, np.where(usable, N_INPUTS, 0)),
            options={"time_limit": time_limit},
        )
        if result.x is None:
            continue
        counts = np.rint(result.x).astype(int)
        parts = [(cands[i][1], int(n)) for i, n in enumerate(counts) if n > 0]
        candidate = _solution("milp", pools, parts, (lo, hi))
        if best is None or candidate.objective > best.objective:
            best = candidate
    return best, greedy


def _solution(
    method: str, pools: list[Pool], parts: list[tuple[Candidate, int]],
    w_range: tuple[float, float],
) -> Solution:
    """Recompute a mix from scratch, so the report never trusts the solver."""
    cost = ev.contract_cost([c.cost for c, _ in parts], [n for _, n in parts])
    w = sum(c.t * n for c, n in parts) / N_INPUTS
    shares: dict[str, float] = {}
    for cand, n in parts:
        shares[cand.collection_id] = shares.get(cand.collection_id, 0.0) + n / N_INPUTS

    outcomes: list[dict] = []
    objective = -cost
    for pool in pools:
        share = shares.get(pool.collection_id)
        if not share:
            continue
        floats = pool.out_min + w * pool.out_span
        idx = wear_index(floats)
        shrunk = lower_bound_values(pool)
        for i in range(pool.k):
            j = int(idx[i])
            p = share / pool.k
            objective += p * float(shrunk[i, j])
            outcomes.append(
                {
                    "name": pool.out_names[i, j],
                    "collection_id": pool.collection_id,
                    "probability": p,
                    "float_value": float(floats[i]),
                    "wear": WEAR_NAMES[j],
                    "sell_net_usd": float(pool.net[i, j]),
                    "sale_count": int(pool.sales[i, j]),
                }
            )
    point = sum(o["probability"] * o["sell_net_usd"] for o in outcomes)
    outcomes.sort(key=lambda o: -o["probability"])
    return Solution(method, parts, cost, w, w_range, objective, point, outcomes)


# ---- database-facing entry points -----------------------------------------

def buyable_pools(pools: list[Pool], max_ask_premium: float | None) -> list[Pool]:
    """Drop inputs that cannot be bought today near the modeled price.

    The optimizer proposes a shopping list, so it applies the evaluator's
    buyability rule per item: a candidate is kept only if it is listed and its
    lowest ask is within `max_ask_premium` of the modeled buy price. Pools
    keep their outcomes even if they lose every candidate.
    """
    if max_ask_premium is None:
        return pools
    kept = []
    for pool in pools:
        candidates = [
            c for c in pool.candidates
            if c.lowest_ask is not None and c.lowest_ask <= c.cost * (1 + max_ask_premium)
        ]
        kept.append(replace(pool, candidates=candidates))
    return kept


def find_target(
    pools: list[Pool], skin_name: str
) -> tuple[int, int] | None:
    """(pool index, outcome index) of the pool that can produce `skin_name`."""
    wanted = skin_name.strip().lower()
    for g, pool in enumerate(pools):
        for i in range(pool.k):
            name = next((n for n in pool.out_names[i] if n), "")
            base = name.rsplit(" (", 1)[0].replace("StatTrak™ ", "").lower()
            if base == wanted:
                return g, i
    return None


def optimize(
    cfg: Config,
    con: duckdb.DuckDBPyConnection,
    budget: float,
    *,
    target: str | None = None,
    wear: str | None = None,
    variant: str = "normal",
    input_rarity: str | None = None,
    as_of: date | None = None,
) -> dict:
    """Best inputs for a budget, with or without a target outcome.

    With `target` (a skin name without wear, e.g. "AK-47 | Redline") the input
    rarity is found from the target and, if `wear` is given, w is confined to
    the range that produces it. Without a target every input rarity in the
    evaluator's config is searched and the best overall mix is returned.
    """
    day = as_of or scalar(con, "SELECT MAX(as_of) FROM fair_value")
    rarities = [input_rarity] if input_rarity else list(cfg.evaluate.get("input_rarities", []))
    min_prob = float(cfg.settings.get("optimize", {}).get("min_target_probability", 0.1))
    result: dict = {
        "as_of": day, "budget": budget, "variant": variant,
        "target": target, "wear": wear, "milp": None, "greedy": None, "note": None,
    }

    for rarity in rarities:
        premium = cfg.evaluate.get("max_ask_premium")
        pools = buyable_pools(
            load_pools(cfg, con, day, variant, rarity),
            None if premium is None else float(premium),
        )
        if not pools:
            continue
        kwargs: dict = {}
        if target:
            found = find_target(pools, target)
            if found is None:
                continue
            g, i = found
            if wear:
                w_range = target_w_range(pools[g], i, wear)
                if w_range is None:
                    result["note"] = f"{target} cannot be {wear}: outside its float range"
                    return result
                kwargs["w_range"] = w_range
            kwargs["required_pool"] = g
            kwargs["min_required"] = min(
                N_INPUTS, max(1, math.ceil(min_prob * pools[g].k * N_INPUTS - 1e-9))
            )
        kwargs["w_margin"] = float(
            cfg.settings.get("optimize", {}).get("w_margin", 0.0)
        )
        best, greedy = solve(pools, budget, **kwargs)
        for key, solution in (("milp", best), ("greedy", greedy)):
            if solution and (
                result[key] is None or solution.objective > result[key].objective
            ):
                result[key] = solution
                result[f"{key}_rarity"] = rarity
                result[f"{key}_output_rarity"] = next_rarity(rarity)
        if target:
            break

    if target and result["milp"] is None and result["note"] is None:
        result["note"] = (
            f"no feasible mix: {target!r} was not found as a priced outcome, or the "
            "budget and float range cannot both be met"
        )
    elif result["milp"] is None and result["note"] is None:
        result["note"] = "no feasible mix within the budget"
    return result
