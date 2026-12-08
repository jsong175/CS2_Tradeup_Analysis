"""Enumerate contracts against one day's fair values, evaluate, filter, rank.

This is the database-facing half of Phase 1. The math lives in contracts.py
(odds, floats) and evaluate.py (metrics, Monte Carlo); this module decides
which contracts to look at, prices them, and writes the result.

What is enumerated, per variant and input rarity:

  single   10 inputs from one pool: 10 copies of one item, or n of one item
           and 10 - n of another from the same pool (which moves the float
           without changing the odds).
  pair     n inputs from pool A and 10 - n from pool B, n = 1..9, one item
           from each. This is where the interesting EV shapes are: nine
           inputs from a collection with a cheap outcome plus one from a
           collection with an expensive one.

Inputs are items, meaning a skin at a wear, evaluated at a representative
float (config). A pool's candidate inputs are cut to its Pareto frontier:
an item is dropped when another item in the same pool is no dearer and has
no higher normalized float. The dropped item could only tie or lose, as long
as a better wear is never worth less, which is the pruning assumption.

Every candidate grid is evaluated with numpy at point prices. Contracts with
a positive point EV that clear the liquidity and buyability floors are kept (capped, best
first), plus the best contract of every single pool whatever its sign so the
daily history has a continuous series per pool. Only the kept contracts get a
Monte Carlo and a row in contract_evaluations.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from datetime import date

import duckdb
import numpy as np
import pandas as pd

from . import evaluate as ev
from .config import Config
from .db import scalar
from .http import utcnow
from .rarity import WEAR_BOUNDARIES, WEAR_ORDER, WEAR_TIERS, next_rarity

N_INPUTS = 10
WEAR_NAMES = [t.name for t in WEAR_TIERS]
BOUNDS = np.array(WEAR_BOUNDARIES)
CONFIDENCE_ORDER = {"low": 0, "medium": 1, "high": 2}


@dataclass
class Candidate:
    """One item a pool can contribute as an input."""

    name: str
    collection_id: str
    wear: str
    float_value: float
    t: float                   # normalized float at the representative float
    t_lo: float                # normalized float at the best float in the tier
    t_hi: float                # ... and at the worst
    cost: float
    lowest_ask: float | None   # cheapest current listing, None if nothing is listed
    sale_count: int
    buy_venue: str
    csfloat_median: float | None
    skinport_median: float | None
    confidence: str
    fee_confirmed: bool
    two_venues: bool


@dataclass
class Pool:
    """A feasible (collection, input rarity) pool with prices attached."""

    collection_id: str
    collection_name: str
    candidates: list[Candidate]
    out_names: np.ndarray      # (k, 5) market_hash_name per outcome skin and wear
    out_min: np.ndarray        # (k,)
    out_span: np.ndarray       # (k,)
    net: np.ndarray            # (k, 5) net sell price, NaN where unpriced
    sales: np.ndarray          # (k, 5) 30-day sale count, 0 where unknown
    sigma: np.ndarray          # (k, 5) log SD of one sale
    se: np.ndarray             # (k, 5) log SE of the median
    venue: np.ndarray          # (k, 5) sell venue
    confidence: np.ndarray     # (k, 5)
    fee_confirmed: np.ndarray  # (k, 5)
    two_venues: np.ndarray     # (k, 5)

    @property
    def k(self) -> int:
        return len(self.out_min)


@dataclass
class RankReport:
    as_of: date
    pools: int = 0
    candidates: int = 0
    enumerated: int = 0
    priced: int = 0            # every outcome had a completed-sale price
    liquid: int = 0            # ... and cleared the sale-count floors
    positive: int = 0          # ... and had a positive point EV
    stored: int = 0
    ranked: int = 0
    topup_queued: int = 0
    by_variant: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def summary(self) -> str:
        return (
            f"{self.as_of}: {self.enumerated:,} contracts enumerated over "
            f"{self.pools} pools ({self.candidates} candidate inputs); "
            f"{self.priced:,} fully priced, {self.liquid:,} liquid, "
            f"{self.positive:,} positive EV; stored {self.stored:,}, "
            f"ranked {self.ranked:,} after filters"
        )


# ---- loading --------------------------------------------------------------

def pareto_frontier(candidates: list[Candidate]) -> list[Candidate]:
    """Keep the candidates no other candidate beats on both cost and float."""
    kept: list[Candidate] = []
    best_cost = math.inf
    for cand in sorted(candidates, key=lambda c: (c.t, c.cost, c.name)):
        if cand.cost < best_cost:
            kept.append(cand)
            best_cost = cand.cost
    return kept


def load_pools(
    cfg: Config,
    con: duckdb.DuckDBPyConnection,
    as_of: date,
    variant: str,
    input_rarity: str,
) -> list[Pool]:
    """Every feasible pool at this rarity, with that day's fair values."""
    settings = cfg.evaluate
    mc = settings.get("monte_carlo", {})
    position = float(settings.get("representative_float_position", 0.5))
    need_sales = bool(settings.get("require_completed_sales", True))
    min_input_sales = int(settings.get("min_input_sales", 10))
    default_sigma = float(mc.get("default_sigma", 0.25))
    max_sigma = float(mc.get("max_sigma", 0.60))
    excluded = [
        str(entry["id"] if isinstance(entry, dict) else entry)
        for entry in settings.get("exclude_collections") or []
    ]

    inputs = con.execute(
        """
        SELECT p.collection_id, c.name AS collection_name,
               i.market_hash_name, i.wear, s.min_float, s.max_float,
               fv.buy_price_usd, fv.buy_venue, fv.buy_kind, fv.sale_count,
               fv.lowest_ask_usd,
               fv.csfloat_median_usd, fv.skinport_median_usd, fv.confidence,
               fv.fee_confirmed, fv.venues_compared, fv.phase_ambiguous
        FROM tradeup_pools p
        JOIN collections c USING (collection_id)
        JOIN collection_skins cs
          ON cs.collection_id = p.collection_id AND cs.rarity = p.input_rarity
        JOIN skins s ON s.skin_id = cs.skin_id
        JOIN items i ON i.skin_id = cs.skin_id AND i.variant = ? AND i.wear IS NOT NULL
        JOIN fair_value fv ON fv.market_hash_name = i.market_hash_name AND fv.as_of = ?
        WHERE p.route = 'standard' AND p.feasible AND p.input_rarity = ?
          AND p.collection_id NOT IN (SELECT UNNEST(?::VARCHAR[]))
        """,
        [variant, as_of, input_rarity, excluded],
    ).fetch_df()

    outcomes = con.execute(
        """
        SELECT o.collection_id, c.name AS collection_name, o.outcome_skin_id,
               o.min_float, o.max_float, i.market_hash_name, i.wear,
               fv.sell_net_usd, fv.sell_gross_usd, fv.sell_low_usd, fv.sell_kind,
               fv.sell_venue, fv.sale_count, fv.sell_sale_count, fv.confidence,
               fv.fee_confirmed, fv.venues_compared, fv.phase_ambiguous
        FROM tradeup_outcomes o
        JOIN collections c USING (collection_id)
        JOIN items i
          ON i.skin_id = o.outcome_skin_id AND i.variant = ? AND i.wear IS NOT NULL
        LEFT JOIN fair_value fv
          ON fv.market_hash_name = i.market_hash_name AND fv.as_of = ?
        WHERE o.route = 'standard' AND o.input_rarity = ?
          AND o.collection_id NOT IN (SELECT UNNEST(?::VARCHAR[]))
        ORDER BY o.collection_id, o.outcome_skin_id
        """,
        [variant, as_of, input_rarity, excluded],
    ).fetch_df()

    candidates_by_pool: dict[str, list[Candidate]] = {}
    for row in inputs.itertuples(index=False):
        if pd.isna(row.buy_price_usd) or row.buy_price_usd <= 0 or row.phase_ambiguous:
            continue
        if need_sales and row.buy_kind != "completed_sale":
            continue
        sales = 0 if pd.isna(row.sale_count) else int(row.sale_count)
        if sales < min_input_sales:
            continue
        low, high = ev.wear_float_range(row.wear, row.min_float, row.max_float)
        value = low + position * (high - low)
        span = row.max_float - row.min_float
        norm = (lambda f: (f - row.min_float) / span) if span > 1e-12 else (lambda f: 0.0)
        candidates_by_pool.setdefault(row.collection_id, []).append(
            Candidate(
                name=row.market_hash_name,
                collection_id=row.collection_id,
                wear=row.wear,
                float_value=float(value),
                t=float(norm(value)),
                t_lo=float(norm(low)),
                t_hi=float(norm(high)),
                cost=float(row.buy_price_usd),
                lowest_ask=_num(row.lowest_ask_usd),
                sale_count=sales,
                buy_venue=row.buy_venue,
                csfloat_median=_num(row.csfloat_median_usd),
                skinport_median=_num(row.skinport_median_usd),
                confidence=row.confidence,
                fee_confirmed=bool(row.fee_confirmed),
                two_venues=(_num(row.venues_compared) or 0) >= 2,
            )
        )

    pools: list[Pool] = []
    for collection_id, group in outcomes.groupby("collection_id", sort=True):
        candidates = pareto_frontier(candidates_by_pool.get(collection_id, []))
        if not candidates:
            continue
        skins = list(dict.fromkeys(group["outcome_skin_id"]))
        index = {skin: i for i, skin in enumerate(skins)}
        k = len(skins)
        names = np.full((k, 5), None, dtype=object)
        venue = np.full((k, 5), None, dtype=object)
        conf = np.full((k, 5), "low", dtype=object)
        net = np.full((k, 5), np.nan)
        sales = np.zeros((k, 5))
        sigma = np.full((k, 5), default_sigma)
        se = np.full((k, 5), default_sigma)
        confirmed = np.zeros((k, 5), dtype=bool)
        two = np.zeros((k, 5), dtype=bool)
        out_min = np.zeros(k)
        out_max = np.zeros(k)
        for row in group.itertuples(index=False):
            i, j = index[row.outcome_skin_id], WEAR_ORDER[row.wear]
            out_min[i], out_max[i] = row.min_float, row.max_float
            names[i, j] = row.market_hash_name
            usable = (
                not pd.isna(row.sell_net_usd)
                and row.sell_net_usd > 0
                and not row.phase_ambiguous
                and (row.sell_kind == "completed_sale" or not need_sales)
            )
            if not usable:
                continue
            net[i, j] = row.sell_net_usd
            sales[i, j] = 0 if pd.isna(row.sale_count) else row.sale_count
            sell_n = _num(row.sell_sale_count) or _num(row.sale_count)
            s = ev.sale_sigma(
                _num(row.sell_gross_usd), _num(row.sell_low_usd),
                None if sell_n is None else int(sell_n),
                default=default_sigma, cap=max_sigma,
            )
            sigma[i, j] = s
            se[i, j] = ev.median_standard_error(s, None if sell_n is None else int(sell_n))
            venue[i, j] = row.sell_venue
            conf[i, j] = row.confidence
            confirmed[i, j] = bool(row.fee_confirmed)
            two[i, j] = (_num(row.venues_compared) or 0) >= 2
        pools.append(
            Pool(
                collection_id=collection_id,
                collection_name=group["collection_name"].iloc[0],
                candidates=candidates,
                out_names=names, out_min=out_min, out_span=out_max - out_min,
                net=net, sales=sales, sigma=sigma, se=se, venue=venue,
                confidence=conf, fee_confirmed=confirmed, two_venues=two,
            )
        )
    return pools


def _num(value) -> float | None:
    return None if value is None or pd.isna(value) else float(value)


# ---- vectorised point evaluation ------------------------------------------

def wear_index(floats: np.ndarray) -> np.ndarray:
    """Wear tier index 0..4 for an array of floats. A boundary is the upper tier."""
    return np.searchsorted(BOUNDS, floats, side="right")


FLOAT_MODELS = ("point", "uniform")


def float_model(settings: dict) -> tuple[float, float]:
    """(spread, tier floor) from the evaluate settings.

    point    every input sits exactly at its representative float (spread 0).
    uniform  every input's float is uniform inside its wear tier (spread 1),
             so an outcome near a wear boundary is priced as a mix of the two
             wears instead of the better one.
    """
    model = str(settings.get("input_float_model", "point"))
    if model not in FLOAT_MODELS:
        raise ValueError(f"evaluate.input_float_model must be one of {FLOAT_MODELS}, got {model!r}")
    return (1.0 if model == "uniform" else 0.0), float(settings.get("min_tier_probability", 0.01))


def _evaluate_grid(
    a: Pool, b: Pool, same: bool, spread: float = 0.0, floor: float = 0.0
) -> dict[str, np.ndarray] | None:
    """Point metrics for every (item from a, item from b, split n) combination.

    `same` means a and b are the same pool: the odds are 1 / k whatever the
    split, and the grid is item pairs i < j with n = 1..9 plus the pure
    contracts (n = 10).
    """
    ta = np.array([c.t for c in a.candidates])
    ca = np.array([c.cost for c in a.candidates])
    tb = np.array([c.t for c in b.candidates])
    cb = np.array([c.cost for c in b.candidates])

    ia, ib, n = np.meshgrid(
        np.arange(len(ta)), np.arange(len(tb)), np.arange(1, N_INPUTS), indexing="ij"
    )
    ia, ib, n = ia.ravel(), ib.ravel(), n.ravel()
    if same:
        keep = ia < ib
        ia, ib, n = ia[keep], ib[keep], n[keep]
        pure = np.arange(len(ta))
        ia = np.concatenate([pure, ia])
        ib = np.concatenate([pure, ib])
        n = np.concatenate([np.full(len(pure), N_INPUTS), n])
    if ia.size == 0:
        return None

    w = (n * ta[ia] + (N_INPUTS - n) * tb[ib]) / N_INPUTS
    # Variance of one input's normalized float, uniform inside its wear tier.
    va = np.array([(c.t_hi - c.t_lo) ** 2 / 12.0 for c in a.candidates])
    vb = np.array([(c.t_hi - c.t_lo) ** 2 / 12.0 for c in b.candidates])
    w_sd = spread * np.sqrt(n * va[ia] + (N_INPUTS - n) * vb[ib]) / N_INPUTS
    cost = n * ca[ia] + (N_INPUTS - n) * cb[ib]
    # NaN where an input has no current listing, which propagates to the sum.
    aa = np.array([np.nan if c.lowest_ask is None else c.lowest_ask for c in a.candidates])
    ab = np.array([np.nan if c.lowest_ask is None else c.lowest_ask for c in b.candidates])
    cost_at_ask = n * aa[ia] + (N_INPUTS - n) * ab[ib]

    if same:
        out_min, out_span = a.out_min, a.out_span
        net, sales, se = a.net, a.sales, a.se
        prob = np.full((a.k, w.size), 1.0 / a.k)
    else:
        out_min = np.concatenate([a.out_min, b.out_min])
        out_span = np.concatenate([a.out_span, b.out_span])
        net = np.vstack([a.net, b.net])
        sales = np.vstack([a.sales, b.sales])
        se = np.vstack([a.se, b.se])
        share_a = n / N_INPUTS
        prob = np.vstack(
            [
                np.repeat(share_a[None, :] / a.k, a.k, axis=0),
                np.repeat((1.0 - share_a)[None, :] / b.k, b.k, axis=0),
            ]
        )

    # (outcome, contract, wear): where each outcome's float can land. With
    # spread 0 this is one wear per outcome, the point model.
    tiers = ev.wear_probabilities(out_min, out_span, w, w_sd, floor)
    live = tiers > 0
    priced = ~(live & np.isnan(net)[:, None, :]).any(axis=(0, 2))
    weighted = prob[:, :, None] * tiers * np.nan_to_num(net)[:, None, :]
    ev_point = weighted.sum(axis=(0, 2))
    return {
        "ia": ia, "ib": ib, "n": n, "w": w, "cost": cost,
        "cost_at_ask": cost_at_ask,
        "priced": priced,
        "ev": ev_point,
        "min_sales": np.where(live, sales[:, None, :], np.inf).min(axis=(0, 2)),
        "ev_sd": np.sqrt(
            (weighted ** 2 * np.expm1(se ** 2)[:, None, :]).sum(axis=(0, 2))
        ),
    }


# ---- one contract in full -------------------------------------------------

def _hash(text: str, length: int) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:length]


def contract_id(variant: str, parts: list[tuple[str, int]]) -> str:
    """Stable id from the variant and the (item, count) pairs."""
    body = "|".join(f"{name}x{count}" for name, count in sorted(parts))
    return _hash(f"{variant}|{body}", 14)


def family_id(variant: str, input_rarity: str, collections: list[str]) -> str:
    return _hash(f"{variant}|{input_rarity}|{'+'.join(sorted(set(collections)))}", 12)


def _short(name: str) -> str:
    for tier in WEAR_TIERS:
        name = name.replace(f"({tier.name})", f"({tier.short})")
    return name


def build_contract(
    cfg: Config,
    as_of: date,
    variant: str,
    input_rarity: str,
    a: Pool,
    b: Pool,
    cand_a: Candidate,
    cand_b: Candidate,
    n: int,
) -> tuple[dict, list[dict], list[dict]]:
    """Full metrics, inputs and outcomes for one contract, Monte Carlo included."""
    mc_cfg = cfg.evaluate.get("monte_carlo", {})
    same_pool = a.collection_id == b.collection_id
    parts = [(cand_a, n)] + ([(cand_b, N_INPUTS - n)] if n < N_INPUTS else [])
    if len(parts) == 2 and parts[0][0].name == parts[1][0].name:
        parts = [(cand_a, N_INPUTS)]

    cost = ev.contract_cost([c.cost for c, _ in parts], [m for _, m in parts])
    # What the same ten inputs cost at today's lowest asks. A sale median can
    # sit below every current listing, in which case the modeled cost is not a
    # price anyone can pay today.
    listed = all(c.lowest_ask is not None for c, _ in parts)
    cost_at_ask = (
        ev.contract_cost([c.lowest_ask for c, _ in parts], [m for _, m in parts])
        if listed else None
    )
    w = sum(c.t * m for c, m in parts) / N_INPUTS
    w_lo = sum(c.t_lo * m for c, m in parts) / N_INPUTS
    w_hi = sum(c.t_hi * m for c, m in parts) / N_INPUTS
    spread, floor = float_model(cfg.evaluate)
    w_sd = spread * ev.input_float_sd(
        [c.t_lo for c, _ in parts], [c.t_hi for c, _ in parts],
        [m for _, m in parts], N_INPUTS,
    )

    shares = {a.collection_id: (N_INPUTS if same_pool else n) / N_INPUTS}
    if not same_pool:
        shares[b.collection_id] = (N_INPUTS - n) / N_INPUTS

    cid = contract_id(variant, [(c.name, m) for c, m in parts])
    outcome_rows: list[dict] = []
    for pool in (a,) if same_pool else (a, b):
        floats = pool.out_min + w * pool.out_span
        # One row per wear the outcome can land in. The point model gives one
        # wear per outcome; the uniform model splits the outcome's probability
        # across the wears its float can reach. float_value is the expected
        # float either way.
        tiers = ev.wear_probabilities(pool.out_min, pool.out_span, w, w_sd, floor)[:, 0, :]
        changes = wear_index(pool.out_min + w_lo * pool.out_span) != wear_index(
            pool.out_min + w_hi * pool.out_span
        )
        for i in range(pool.k):
            for j in map(int, np.flatnonzero(tiers[i] > 0)):
                outcome_rows.append(
                    {
                        "as_of": as_of,
                        "contract_id": cid,
                        "market_hash_name": pool.out_names[i, j],
                        "collection_id": pool.collection_id,
                        "probability": shares[pool.collection_id] / pool.k * float(tiers[i, j]),
                        "float_value": float(floats[i]),
                        "wear": WEAR_NAMES[j],
                        "float_headroom": float(np.abs(floats[i] - BOUNDS).min()),
                        "wear_can_change": bool(changes[i]),
                        "sell_venue": pool.venue[i, j],
                        "sell_net_usd": float(pool.net[i, j]),
                        "sale_count": int(pool.sales[i, j]),
                        "price_sigma": float(pool.sigma[i, j]),
                        "price_se": float(pool.se[i, j]),
                        "_confidence": pool.confidence[i, j],
                        "_fee_confirmed": bool(pool.fee_confirmed[i, j]),
                        "_two_venues": bool(pool.two_venues[i, j]),
                    }
                )

    p = [o["probability"] for o in outcome_rows]
    v = [o["sell_net_usd"] for o in outcome_rows]
    counts = [o["sale_count"] for o in outcome_rows]
    ev_point = ev.expected_value(p, v)
    sd = ev.payoff_sd(p, v)

    seed = int(_hash(f"{mc_cfg.get('seed', 0)}|{cid}", 12), 16)
    interval = tuple(mc_cfg.get("ev_interval", (0.05, 0.95)))
    sim = ev.simulate(
        p, v, cost,
        sale_sigmas=[o["price_sigma"] for o in outcome_rows],
        price_se=[o["price_se"] for o in outcome_rows],
        draws=int(mc_cfg.get("draws", 10_000)),
        interval=(float(interval[0]), float(interval[1])),
        rng=np.random.default_rng(seed),
    )

    confidences = [c.confidence for c, _ in parts] + [o["_confidence"] for o in outcome_rows]
    kind = "single" if same_pool else "pair"
    collections = [a.collection_id] if same_pool else [a.collection_id, b.collection_id]
    names = [a.collection_name] if same_pool else [a.collection_name, b.collection_name]
    description = " + ".join(f"{m}x {_short(c.name)}" for c, m in parts)

    evaluation = {
        "as_of": as_of,
        "contract_id": cid,
        "family_id": family_id(variant, input_rarity, collections),
        "variant": variant,
        "kind": kind,
        "input_rarity": input_rarity,
        "output_rarity": next_rarity(input_rarity),
        "description": f"{description} [{' / '.join(names)}]",
        "cost_usd": cost,
        "cost_at_ask_usd": cost_at_ask,
        "ask_premium": None if cost_at_ask is None else cost_at_ask / cost - 1.0,
        "ev_usd": ev_point,
        "expected_profit_usd": ev_point - cost,
        "expected_return": ev.expected_return(ev_point, cost),
        "prob_profit": ev.probability_of_profit(p, v, cost),
        "worst_usd": ev.worst_outcome(v),
        "p10_usd": ev.payoff_quantile(p, v, 0.10),
        "sd_usd": sd,
        "return_per_risk": ev.return_per_unit_risk(ev_point, cost, sd),
        "w": w,
        "min_float_headroom": min(o["float_headroom"] for o in outcome_rows),
        "float_sensitive": any(o["wear_can_change"] for o in outcome_rows),
        "n_outcomes": len(outcome_rows),
        "min_outcome_sales": ev.liquidity_score(counts),
        "exp_days_to_sell": ev.expected_days_to_sell(
            p, counts, float(cfg.fair_value.get("lookback_days", 30))
        ),
        "min_input_sales": min(c.sale_count for c, _ in parts),
        "mc_mean_usd": sim.mean,
        "mc_sd_usd": sim.sd,
        "mc_p10_usd": sim.p10,
        "mc_prob_profit": sim.prob_profit,
        "ev_sd_usd": sim.ev_sd,
        "ev_lo_usd": sim.ev_lo,
        "ev_hi_usd": sim.ev_hi,
        "lower_bound_return": ev.lower_bound_return(ev_point, sim.ev_sd, cost),
        "confidence": min(confidences, key=lambda c: CONFIDENCE_ORDER.get(c, 0)),
        "fee_confirmed": all(c.fee_confirmed for c, _ in parts)
        and all(o["_fee_confirmed"] for o in outcome_rows),
        "venues_compared_all": all(c.two_venues for c, _ in parts)
        and all(o["_two_venues"] for o in outcome_rows),
        "passes_filters": False,
        "rank": None,
    }
    input_rows = [
        {
            "as_of": as_of,
            "contract_id": cid,
            "market_hash_name": c.name,
            "collection_id": c.collection_id,
            "n": m,
            "wear": c.wear,
            "float_value": c.float_value,
            "normalized_float": c.t,
            "buy_venue": c.buy_venue,
            "buy_price_usd": c.cost,
            "lowest_ask_usd": c.lowest_ask,
            "sale_count": c.sale_count,
            "csfloat_median_usd": c.csfloat_median,
            "skinport_median_usd": c.skinport_median,
        }
        for c, m in parts
    ]
    for row in outcome_rows:
        for key in ("_confidence", "_fee_confirmed", "_two_venues"):
            row.pop(key)
    return evaluation, input_rows, outcome_rows


# ---- the daily run --------------------------------------------------------

def apply_filters(
    frame: pd.DataFrame,
    prob_floor: float,
    min_sales: int,
    max_ask_premium: float | None = None,
) -> pd.DataFrame:
    """Filter, then rank (SCOPE.md "How to rank"). Pure, on a DataFrame.

    A contract passes when its simulated probability of profit is at or above
    the floor and its thinnest outcome has at least `min_sales` recent sales.
    With `max_ask_premium` set it must also be buyable: every input listed
    today, and the inputs at their lowest asks costing no more than that
    fraction above the modeled cost. Survivors are ranked by lower-bound
    expected return, best first.
    """
    frame = frame.copy()
    frame["passes_filters"] = (frame["mc_prob_profit"] >= prob_floor) & (
        frame["min_outcome_sales"] >= min_sales
    )
    if max_ask_premium is not None:
        premium = pd.to_numeric(frame["ask_premium"], errors="coerce")
        frame["passes_filters"] &= premium.notna() & (premium <= max_ask_premium)
    order = frame[frame["passes_filters"]].sort_values(
        ["lower_bound_return", "contract_id"], ascending=[False, True]
    )
    frame["rank"] = pd.Series(
        np.arange(1, len(order) + 1), index=order.index, dtype="Int64"
    ).reindex(frame.index)
    return frame


def evaluate_contracts(
    cfg: Config, con: duckdb.DuckDBPyConnection, as_of: date | None = None
) -> RankReport:
    """Enumerate, evaluate, filter, rank and store one as-of date."""
    settings = cfg.evaluate
    target = as_of or scalar(con, "SELECT MAX(as_of) FROM fair_value")
    report = RankReport(as_of=target)
    if target is None or not scalar(
        con, "SELECT COUNT(*) FROM fair_value WHERE as_of = ?", [target]
    ):
        report.warnings.append(
            f"no fair value for {target}; run `cs2skins build-fair-value` first"
        )
        return report

    variants = [v for v, on in settings.get("variants", {"normal": True}).items() if on]
    rarities = list(settings.get("input_rarities", []))
    min_sales = cfg.min_outcome_sales
    max_stored = int(settings.get("max_stored", 4000))
    per_family = int(settings.get("max_stored_per_family", 12))
    max_premium = settings.get("max_ask_premium")
    max_premium = None if max_premium is None else float(max_premium)
    spread, floor = float_model(settings)

    # (lower-bound return, variant, rarity, pool a, pool b, cand a, cand b, n)
    selected: list[tuple] = []
    pool_sets: dict[tuple[str, str], list[Pool]] = {}

    for variant in variants:
        for rarity in rarities:
            pools = load_pools(cfg, con, target, variant, rarity)
            pool_sets[(variant, rarity)] = pools
            report.pools += len(pools)
            report.candidates += sum(len(p.candidates) for p in pools)
            for i, a in enumerate(pools):
                for j in range(i, len(pools)):
                    b = pools[j]
                    grid = _evaluate_grid(a, b, same=(i == j), spread=spread, floor=floor)
                    if grid is None:
                        continue
                    report.enumerated += grid["ev"].size
                    priced = grid["priced"]
                    liquid = priced & (grid["min_sales"] >= min_sales)
                    if max_premium is not None:
                        # Not buyable today at anything near the modeled cost.
                        with np.errstate(invalid="ignore"):
                            liquid &= grid["cost_at_ask"] <= grid["cost"] * (1 + max_premium)
                    positive = liquid & (grid["ev"] > grid["cost"])
                    report.priced += int(priced.sum())
                    report.liquid += int(liquid.sum())
                    report.positive += int(positive.sum())

                    lower = (grid["ev"] - grid["ev_sd"] - grid["cost"]) / grid["cost"]
                    keep = np.flatnonzero(positive)
                    keep = keep[np.argsort(-lower[keep])][:per_family]
                    forced = None
                    if i == j and priced.any():
                        # Best contract of every single pool, whatever its sign,
                        # so Phase 3 has an unbroken series per pool.
                        candidates = np.flatnonzero(priced)
                        forced = int(candidates[np.argmax(lower[candidates])])
                    for g in keep:
                        selected.append(
                            (float(lower[g]), False, variant, rarity, i, j,
                             int(grid["ia"][g]), int(grid["ib"][g]), int(grid["n"][g]))
                        )
                    if forced is not None and forced not in set(keep.tolist()):
                        selected.append(
                            (float(lower[forced]), True, variant, rarity, i, j,
                             int(grid["ia"][forced]), int(grid["ib"][forced]),
                             int(grid["n"][forced]))
                        )

    # Forced single-pool rows are always kept; the cap applies to the rest.
    forced_rows = [s for s in selected if s[1]]
    ranked_rows = sorted((s for s in selected if not s[1]), key=lambda s: -s[0])
    chosen = forced_rows + ranked_rows[: max(max_stored - len(forced_rows), 0)]
    if len(ranked_rows) > max_stored - len(forced_rows):
        report.warnings.append(
            f"{len(ranked_rows):,} positive-EV candidates after the per-family cap; "
            f"kept the best {max_stored - len(forced_rows):,} (evaluate.max_stored)"
        )

    evaluations, inputs, outcomes = [], [], []
    seen: set[str] = set()
    for _, _, variant, rarity, i, j, ia, ib, n in chosen:
        pools = pool_sets[(variant, rarity)]
        a, b = pools[i], pools[j]
        row, input_rows, outcome_rows = build_contract(
            cfg, target, variant, rarity, a, b, a.candidates[ia], b.candidates[ib], n
        )
        if row["contract_id"] in seen:
            continue
        seen.add(row["contract_id"])
        evaluations.append(row)
        inputs.extend(input_rows)
        outcomes.extend(outcome_rows)

    if not evaluations:
        report.warnings.append("no contract could be fully priced")
        return report

    frame = apply_filters(
        pd.DataFrame(evaluations),
        float(settings.get("prob_profit_floor", 0.30)),
        min_sales,
        max_premium,
    )
    _replace(con, "contract_evaluations", frame, target)
    _replace(con, "contract_inputs", pd.DataFrame(inputs), target)
    _replace(con, "contract_outcomes", pd.DataFrame(outcomes), target)

    report.stored = len(frame)
    report.ranked = int(frame["passes_filters"].sum())
    report.by_variant = frame[frame["passes_filters"]]["variant"].value_counts().to_dict()
    if target == scalar(con, "SELECT MAX(as_of) FROM fair_value"):
        report.topup_queued = queue_csfloat_topup(cfg, con, target)
    return report


def _replace(
    con: duckdb.DuckDBPyConnection, table: str, frame: pd.DataFrame, as_of: date
) -> None:
    """Replace one as-of date's rows in a per-date table."""
    columns = [
        row[0]
        for row in con.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = ? ORDER BY ordinal_position",
            [table],
        ).fetchall()
    ]
    frame = frame.reindex(columns=columns)
    frame = frame.astype(object).where(frame.notna(), None)
    con.execute(f"DELETE FROM {table} WHERE as_of = ?", [as_of])
    con.register("_staging", frame)
    con.execute(
        f"INSERT INTO {table} ({', '.join(columns)}) SELECT {', '.join(columns)} FROM _staging"
    )
    con.unregister("_staging")


def queue_csfloat_topup(
    cfg: Config, con: duckdb.DuckDBPyConnection, as_of: date
) -> int:
    """Queue the names of the top contracts for a CSFloat check.

    The 500 requests a day cannot cover the cheap tier, so cheap inputs are
    priced on Skinport alone. This asks for a second venue on exactly the names
    where the cheaper-venue rule could change the ranking. The queue is
    replaced on every run; csfloat.queue() applies the freshness window.
    """
    top = int(cfg.evaluate.get("csfloat_topup", {}).get("contracts", 40))
    con.execute("DELETE FROM csfloat_topup_queue")
    con.execute(
        """
        INSERT INTO csfloat_topup_queue
        WITH top AS (
            SELECT contract_id, rank FROM contract_evaluations
            WHERE as_of = ? AND passes_filters AND rank <= ?
        ),
        names AS (
            SELECT i.market_hash_name, t.rank, 'input' AS role
            FROM contract_inputs i JOIN top t USING (contract_id) WHERE i.as_of = ?
            UNION ALL
            SELECT o.market_hash_name, t.rank, 'outcome'
            FROM contract_outcomes o JOIN top t USING (contract_id) WHERE o.as_of = ?
        )
        SELECT market_hash_name, ?::TIMESTAMP, MIN(rank),
               CASE WHEN COUNT(DISTINCT role) > 1 THEN 'both' ELSE MIN(role) END
        FROM names GROUP BY market_hash_name
        """,
        [as_of, top, as_of, as_of, utcnow()],
    )
    return int(scalar(con, "SELECT COUNT(*) FROM csfloat_topup_queue"))


def ranked_table(
    con: duckdb.DuckDBPyConnection, as_of: date | None = None, limit: int = 25
) -> pd.DataFrame:
    """The ranked table for one date, best first."""
    target = as_of or scalar(con, "SELECT MAX(as_of) FROM contract_evaluations")
    return con.execute(
        """
        SELECT rank, variant, input_rarity, description, cost_usd, ev_usd,
               expected_return, lower_bound_return, mc_prob_profit, p10_usd,
               sd_usd, min_outcome_sales, float_sensitive, confidence
        FROM contract_evaluations
        WHERE as_of = ? AND passes_filters
        ORDER BY rank LIMIT ?
        """,
        [target, limit],
    ).fetch_df()
