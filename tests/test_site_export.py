"""Phase 5: the dashboard's data files."""

from __future__ import annotations

import json

import pandas as pd
import pytest

from cs2skins import rank, site_export

from conftest import AS_OF, name_of, seed_market


def test_select_contracts_caps_each_family():
    frame = pd.DataFrame({
        "contract_id": list("abcdef"),
        "family_id": ["x", "x", "x", "y", "y", "z"],
        "rank": [1, 2, 3, 4, 5, None],
        "passes_filters": [True, True, True, True, True, False],
    })
    chosen = site_export.select_contracts(frame, max_contracts=10, max_per_family=2)
    assert chosen["contract_id"].tolist() == ["a", "b", "d", "e"]
    assert site_export.select_contracts(frame, 3, 2)["contract_id"].tolist() == ["a", "b", "d"]


def _export(cfg, con) -> dict:
    rank.evaluate_contracts(cfg, con, AS_OF)
    summary = site_export.export_site(cfg, con, AS_OF)
    out = summary["dir"]
    return {
        "summary": summary,
        **{name: json.loads((out / f"{name}.json").read_text(encoding="utf-8"))
           for name in ("contracts", "meta", "optimizer")},
    }


def test_export_writes_three_valid_files(market):
    cfg, con = market
    data = _export(cfg, con)
    assert data["summary"]["contracts"] == len(data["contracts"]) > 0
    assert {p.name for p in data["summary"]["dir"].iterdir()} == {
        "contracts.json", "meta.json", "optimizer.json"}


def test_contracts_carry_everything_the_page_shows(market):
    cfg, con = market
    contracts = _export(cfg, con)["contracts"]
    assert [c["rank"] for c in contracts] == sorted(c["rank"] for c in contracts)
    top = contracts[0]
    for key in ("cost", "ev", "ret", "lower_ret", "p_profit", "p10", "liquidity",
                "float_sensitive", "confidence", "fee_confirmed", "days_positive",
                "history", "inputs", "outcomes", "variant", "input_rarity"):
        assert key in top, key
    assert sum(i["n"] for i in top["inputs"]) == 10
    assert sum(o["p"] for o in top["outcomes"]) == pytest.approx(1.0, abs=1e-4)
    first = top["inputs"][0]
    assert {"name", "wear", "venue", "price", "ask", "float", "collection"} <= first.keys()
    assert {"name", "p", "float", "wear", "net", "venue", "beats_cost"} <= top["outcomes"][0].keys()
    # One evaluated day: a one-point history and a one-day streak.
    assert top["history"] == [{"d": AS_OF.isoformat(), "r": top["ret"]}]
    assert top["days_positive"] == 1


def test_only_filtered_contracts_are_published(market):
    cfg, con = market
    data = _export(cfg, con)
    published = {c["id"] for c in data["contracts"]}
    failing = {row[0] for row in con.execute(
        "SELECT contract_id FROM contract_evaluations WHERE NOT passes_filters").fetchall()}
    assert failing and not (published & failing)


def test_meta_states_freshness_fees_and_caveats(market):
    cfg, con = market
    meta = _export(cfg, con)["meta"]
    assert meta["as_of"] == AS_OF.isoformat()
    assert meta["price_as_of"].startswith(AS_OF.isoformat())
    assert meta["stale_after_hours"] == 36
    assert meta["odds_model_verified"] is False
    assert meta["fees"]["version"] == cfg.fees_version
    assert meta["fees"]["venues"]["skinport"]["confirmed"] is cfg.fees("skinport").confirmed
    assert meta["counts"]["exported"] > 0
    assert meta["filters"]["prob_profit_floor"] == cfg.evaluate["prob_profit_floor"]


def test_a_venue_with_restricted_terms_has_its_item_prices_withheld(market):
    cfg, con = market
    con.execute("DELETE FROM fair_value")
    con.execute("DELETE FROM price_observations")
    seed_market(con, overrides={
        name_of("b1", "Factory New"): {"buy_venue": "csfloat"},
        name_of("jackpot", "Factory New"): {"sell_venue": "csfloat"},
    })
    assert "csfloat" in cfg.settings["site"]["withhold_item_prices"]
    contracts = _export(cfg, con)["contracts"]
    inputs = [i for c in contracts for i in c["inputs"]]
    outcomes = [o for c in contracts for o in c["outcomes"]]
    assert any(i["venue"] == "csfloat" for i in inputs)
    assert all(i["price"] is None and i["ask"] is None for i in inputs if i["venue"] == "csfloat")
    assert all(i["price"] is not None for i in inputs if i["venue"] == "skinport")
    assert all(o["net"] is None for o in outcomes if o["venue"] == "csfloat")
    # The contract's own totals are still there.
    assert all(c["cost"] is not None and c["ev"] is not None for c in contracts)


def test_export_is_deterministic_apart_from_the_generated_time(market):
    cfg, con = market
    first = _export(cfg, con)
    second = _export(cfg, con)
    assert first["contracts"] == second["contracts"]
    assert first["optimizer"] == second["optimizer"]
    first["meta"].pop("generated_at"), second["meta"].pop("generated_at")
    assert first["meta"] == second["meta"]


def test_optimizer_results_cover_every_configured_budget(market):
    cfg, con = market
    optimizer = _export(cfg, con)["optimizer"]
    assert [o["budget"] for o in optimizer] == cfg.settings["optimize"]["budgets_usd"]
    found = [o for o in optimizer if o["found"]]
    assert found and all(o["cost"] <= o["budget"] for o in found)
    assert all(sum(i["n"] for i in o["inputs"]) == 10 for o in found)


def test_export_without_evaluations_fails_loudly(market):
    cfg, con = market
    with pytest.raises(RuntimeError, match="evaluate-contracts"):
        site_export.export_site(cfg, con)
