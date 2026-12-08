"""Phase 5: write the dashboard's data files from the ranked contracts.

`cs2skins export-site` writes three small JSON files under site/data/:

  contracts.json   the top ranked contracts after the Phase 1 filters, each
                   with its inputs, outcome distribution, metrics and flags
  meta.json        when the prices were taken, fee status, counts, caveats
  optimizer.json   the optimizer's best mix for each configured budget

These are the only generated data that is ever committed (CLAUDE.md guard
rail). Nothing from data/, no raw venue payload and nothing from .env is read
into them: every value is derived from the analysis tables.

Per-item prices of a venue listed in `site.withhold_item_prices` are left out
of the published files. CSFloat is listed there because its terms of service
restrict redistribution of its data (docs/PRICING_VALIDATION.md); the contract
level figures, which are this project's own derived numbers, stay.

The output is deterministic for a given database state: keys sorted, floats
rounded, so a refresh that changed nothing produces no diff apart from the
generated-at time in meta.json.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import duckdb
import pandas as pd

from . import dynamics
from .config import Config
from .db import scalar
from .http import utcnow


def _r(value, digits: int = 4):
    """Round for JSON; NaN and None both become null."""
    if value is None or pd.isna(value):
        return None
    return round(float(value), digits)


def _i(value):
    return None if value is None or pd.isna(value) else int(value)


def select_contracts(
    frame: pd.DataFrame, max_contracts: int, max_per_family: int
) -> pd.DataFrame:
    """Top ranked contracts, at most a few per family.

    Without the family cap the page would be the same pair of collections at
    nine different splits. Pure: takes and returns a DataFrame.
    """
    ranked = frame[frame["passes_filters"].astype(bool)].sort_values("rank")
    position = ranked.groupby("family_id").cumcount()
    return ranked[position < max_per_family].head(max_contracts)


def build_contracts(
    cfg: Config, con: duckdb.DuckDBPyConnection, as_of: date
) -> list[dict]:
    settings = cfg.settings.get("site", {})
    withheld = set(settings.get("withhold_item_prices") or [])
    history_days = int(settings.get("history_days", 30))

    frame = con.execute(
        "SELECT * FROM contract_evaluations WHERE as_of = ?", [as_of]
    ).fetch_df()
    chosen = select_contracts(
        frame, int(settings.get("max_contracts", 300)), int(settings.get("max_per_family", 2))
    )
    if chosen.empty:
        return []

    ids = chosen["contract_id"].tolist()
    inputs = con.execute(
        """
        SELECT i.*, c.name AS collection_name FROM contract_inputs i
        JOIN collections c USING (collection_id)
        WHERE i.as_of = ? AND i.contract_id IN (SELECT UNNEST(?::VARCHAR[]))
        ORDER BY i.n DESC, i.market_hash_name
        """,
        [as_of, ids],
    ).fetch_df()
    outcomes = con.execute(
        """
        SELECT o.*, c.name AS collection_name FROM contract_outcomes o
        JOIN collections c USING (collection_id)
        WHERE o.as_of = ? AND o.contract_id IN (SELECT UNNEST(?::VARCHAR[]))
        ORDER BY o.probability DESC, o.sell_net_usd DESC, o.market_hash_name
        """,
        [as_of, ids],
    ).fetch_df()
    inputs_by = {k: g for k, g in inputs.groupby("contract_id")}
    outcomes_by = {k: g for k, g in outcomes.groupby("contract_id")}

    history = dynamics.family_history(con)
    history["as_of"] = pd.to_datetime(history["as_of"]).dt.date
    streaks = dynamics.current_streaks(history, "positive")
    recent = history[history["as_of"] >= as_of - pd.Timedelta(days=history_days)]
    series_by = {k: g for k, g in recent.groupby("family_id")}

    contracts = []
    for row in chosen.itertuples(index=False):
        series = series_by.get(row.family_id)
        contracts.append(
            {
                "id": row.contract_id,
                "rank": _i(row.rank),
                "variant": row.variant,
                "kind": row.kind,
                "input_rarity": row.input_rarity,
                "output_rarity": row.output_rarity,
                "cost": _r(row.cost_usd),
                "cost_at_ask": _r(row.cost_at_ask_usd),
                "ev": _r(row.ev_usd),
                "profit": _r(row.expected_profit_usd),
                "ret": _r(row.expected_return),
                "lower_ret": _r(row.lower_bound_return),
                "p_profit": _r(row.mc_prob_profit),
                "p_profit_point": _r(row.prob_profit),
                "worst": _r(row.worst_usd),
                "p10": _r(row.mc_p10_usd),
                "sd": _r(row.mc_sd_usd),
                "ret_per_risk": _r(row.return_per_risk),
                "ev_lo": _r(row.ev_lo_usd),
                "ev_hi": _r(row.ev_hi_usd),
                "w": _r(row.w, 5),
                "headroom": _r(row.min_float_headroom, 5),
                "liquidity": _i(row.min_outcome_sales),
                "days_to_sell": _r(row.exp_days_to_sell, 2),
                "float_sensitive": bool(row.float_sensitive),
                "confidence": row.confidence,
                "fee_confirmed": bool(row.fee_confirmed),
                "two_venues": bool(row.venues_compared_all),
                "days_positive": streaks.get(row.family_id, 0),
                "history": []
                if series is None
                else [
                    {"d": h.as_of.isoformat(), "r": _r(h.best_return)}
                    for h in series.itertuples(index=False)
                ],
                "inputs": [
                    {
                        "name": i.market_hash_name,
                        "collection": i.collection_name,
                        "n": int(i.n),
                        "wear": i.wear,
                        "float": _r(i.float_value, 5),
                        "venue": i.buy_venue,
                        "price": None if i.buy_venue in withheld else _r(i.buy_price_usd),
                        "ask": None if i.buy_venue in withheld else _r(i.lowest_ask_usd),
                        "sales": _i(i.sale_count),
                    }
                    for i in inputs_by[row.contract_id].itertuples(index=False)
                ],
                "outcomes": [
                    {
                        "name": o.market_hash_name,
                        "collection": o.collection_name,
                        "p": _r(o.probability, 5),
                        "float": _r(o.float_value, 5),
                        "wear": o.wear,
                        "wear_can_change": bool(o.wear_can_change),
                        "venue": o.sell_venue,
                        "net": None if o.sell_venue in withheld else _r(o.sell_net_usd),
                        "beats_cost": bool(o.sell_net_usd > row.cost_usd),
                        "sales": _i(o.sale_count),
                    }
                    for o in outcomes_by[row.contract_id].itertuples(index=False)
                ],
            }
        )
    return contracts


def build_optimizer(cfg: Config, con: duckdb.DuckDBPyConnection, as_of: date) -> list[dict]:
    """The optimizer's best mix for each configured budget, normal variant."""
    from .optimize import optimize

    withheld = set(cfg.settings.get("site", {}).get("withhold_item_prices") or [])
    results = []
    for budget in cfg.settings.get("optimize", {}).get("budgets_usd", []):
        result = optimize(cfg, con, float(budget), as_of=as_of)
        best, greedy = result["milp"], result["greedy"]
        if best is None:
            results.append({"budget": budget, "found": False})
            continue
        results.append(
            {
                "budget": budget,
                "found": True,
                "input_rarity": result.get("milp_rarity"),
                "cost": _r(best.cost),
                "ev": _r(best.ev),
                "ret": _r(best.expected_return),
                "lower_profit": _r(best.objective),
                "w": _r(best.w, 5),
                "w_lo": _r(best.w_range[0], 5),
                "w_hi": _r(min(best.w_range[1], 1.0), 5),
                "greedy_lower_profit": None if greedy is None else _r(greedy.objective),
                "inputs": [
                    {
                        "name": c.name, "n": n, "venue": c.buy_venue,
                        "price": None if c.buy_venue in withheld else _r(c.cost),
                        "float": _r(c.float_value, 5),
                    }
                    for c, n in best.parts
                ],
                "outcomes": [
                    {"name": o["name"], "p": _r(o["probability"], 5), "wear": o["wear"]}
                    for o in best.outcomes
                ],
            }
        )
    return results


def build_meta(
    cfg: Config, con: duckdb.DuckDBPyConnection, as_of: date, n_exported: int
) -> dict:
    settings = cfg.settings.get("site", {})
    counts = con.execute(
        """
        SELECT COUNT(*), SUM(CASE WHEN passes_filters THEN 1 ELSE 0 END),
               SUM(CASE WHEN passes_filters AND expected_profit_usd > 0 THEN 1 ELSE 0 END)
        FROM contract_evaluations WHERE as_of = ?
        """,
        [as_of],
    ).fetchall()[0]
    price_as_of = scalar(
        con,
        "SELECT MAX(observed_at) FROM price_observations WHERE executable "
        "AND kind = 'completed_sale' AND CAST(observed_at AS DATE) <= ?",
        [as_of],
    )
    used = {
        row[0]
        for row in con.execute(
            "SELECT DISTINCT buy_venue FROM contract_inputs WHERE as_of = ? "
            "UNION SELECT DISTINCT sell_venue FROM contract_outcomes WHERE as_of = ?",
            [as_of, as_of],
        ).fetchall()
    }
    cover = dynamics.coverage(con)
    spells = dynamics.profit_spells(dynamics.family_history(con), "positive_ranked")
    curve = dynamics.kaplan_meier([s.days for s in spells], [s.censored for s in spells])
    return {
        "generated_at": utcnow().isoformat(timespec="seconds") + "Z",
        "price_as_of": None if price_as_of is None
        else price_as_of.isoformat(timespec="seconds") + "Z",
        "as_of": as_of.isoformat(),
        "stale_after_hours": int(settings.get("stale_after_hours", 36)),
        "fees": {
            "version": cfg.fees_version,
            "all_confirmed": all(cfg.fees(v).confirmed for v in used if v),
            "venues": {
                name: {
                    "display_name": cfg.fees(name).display_name,
                    "seller_fee": cfg.fees(name).seller_fee,
                    "confirmed": cfg.fees(name).confirmed,
                }
                for name in sorted(v for v in used if v)
            },
        },
        "odds_model_verified": False,
        "output_rule": cfg.fair_value.get("output_rule", "lower_net"),
        "withheld_item_prices": sorted(settings.get("withhold_item_prices") or []),
        "filters": {
            "prob_profit_floor": cfg.evaluate.get("prob_profit_floor"),
            "min_outcome_sales": cfg.min_outcome_sales,
            "min_input_sales": cfg.evaluate.get("min_input_sales"),
            "max_ask_premium": cfg.evaluate.get("max_ask_premium"),
            "representative_float_position": cfg.evaluate.get(
                "representative_float_position"
            ),
            "input_float_model": cfg.evaluate.get("input_float_model", "point"),
        },
        "counts": {
            "stored": _i(counts[0]),
            "ranked": _i(counts[1]),
            "ranked_positive": _i(counts[2]),
            "exported": n_exported,
        },
        "history": {
            "first_day": None if cover["first"] is None else cover["first"].isoformat(),
            "days_with_data": cover["days_with_data"],
            "missing_days": len(cover["missing"]),
            "profit_half_life_days": dynamics.half_life(curve) if not curve.empty else None,
        },
    }


def _write(path: Path, payload, compact: bool = False) -> None:
    """Sorted keys for stable diffs; the large file is written without indent."""
    layout = {"separators": (",", ":")} if compact else {"indent": 1}
    path.write_text(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, **layout) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def export_site(
    cfg: Config, con: duckdb.DuckDBPyConnection, as_of: date | None = None
) -> dict:
    """Write site/data/*.json. Returns a small summary for the CLI."""
    day = as_of or scalar(con, "SELECT MAX(as_of) FROM contract_evaluations")
    if day is None:
        raise RuntimeError("no contract evaluations; run `cs2skins evaluate-contracts` first")
    out = cfg.site_dir / "data"
    out.mkdir(parents=True, exist_ok=True)

    contracts = build_contracts(cfg, con, day)
    optimizer = build_optimizer(cfg, con, day)
    meta = build_meta(cfg, con, day, len(contracts))
    _write(out / "contracts.json", contracts, compact=True)
    _write(out / "optimizer.json", optimizer)
    _write(out / "meta.json", meta)
    return {
        "dir": out,
        "as_of": day,
        "contracts": len(contracts),
        "budgets": len(optimizer),
        "bytes": sum((out / f).stat().st_size for f in
                     ("contracts.json", "optimizer.json", "meta.json")),
    }
