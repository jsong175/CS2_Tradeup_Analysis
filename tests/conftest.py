"""A tiny synthetic market shared by the Phase 1, 4 and 5 tests.

Two Mil-Spec pools built so the SCOPE.md example falls out of them:

  boring   one input skin (a1), one Restricted outcome worth 8 at Factory New
  lottery  one input skin (b1), three Restricted outcomes worth 120, 30 and 3

Nine a1 plus one b1 costs 9 * 1 + 2 = 11 and has the odds 90% / 3.33% x 3, so
its EV is 0.9 * 8 + (120 + 30 + 3) / 30 = 12.3: the numbers test_evaluate.py
works out by hand.
"""

from __future__ import annotations

from datetime import date, datetime

import pytest

from cs2skins import db
from cs2skins.config import load_config

AS_OF = date(2026, 12, 2)
WEARS = [("Factory New", "FN"), ("Minimal Wear", "MW"), ("Field-Tested", "FT"),
         ("Well-Worn", "WW"), ("Battle-Scarred", "BS")]

# skin_id -> (collection, rarity, {wear: price}); every skin spans float 0..1.
SKINS = {
    "a1": ("boring", "Mil-Spec Grade", {"Factory New": 1.0, "Field-Tested": 0.5}),
    "b1": ("lottery", "Mil-Spec Grade", {"Factory New": 2.0}),
    "a_out": ("boring", "Restricted",
              {"Factory New": 8.0, "Minimal Wear": 6.0, "Field-Tested": 4.5,
               "Well-Worn": 4.0, "Battle-Scarred": 3.0}),
    "jackpot": ("lottery", "Restricted",
                {"Factory New": 120.0, "Minimal Wear": 60.0, "Field-Tested": 40.0,
                 "Well-Worn": 30.0, "Battle-Scarred": 25.0}),
    "decent": ("lottery", "Restricted",
               {"Factory New": 30.0, "Minimal Wear": 20.0, "Field-Tested": 15.0,
                "Well-Worn": 12.0, "Battle-Scarred": 10.0}),
    "dud": ("lottery", "Restricted",
            {"Factory New": 3.0, "Minimal Wear": 2.5, "Field-Tested": 2.0,
             "Well-Worn": 1.5, "Battle-Scarred": 1.0}),
}
RANK = {"Mil-Spec Grade": 2, "Restricted": 3}


def name_of(skin: str, wear: str) -> str:
    return f"{skin} ({wear})"


def seed_market(con, as_of: date = AS_OF, overrides: dict | None = None) -> None:
    """Metadata, pools and one day's fair values. `overrides` patches fair-value
    columns per market_hash_name, e.g. {"a1 (Factory New)": {"lowest_ask_usd": 9}}."""
    overrides = overrides or {}
    now = datetime(2026, 12, 2, 1, 0, 0)
    for collection in ("boring", "lottery"):
        con.execute(
            "INSERT INTO collections (collection_id, name) VALUES (?, ?) "
            "ON CONFLICT DO NOTHING",
            [collection, f"The {collection.title()} Collection"],
        )
    for skin, (collection, rarity, prices) in SKINS.items():
        con.execute(
            "INSERT INTO skins (skin_id, name, rarity, rarity_rank, min_float, max_float) "
            "VALUES (?, ?, ?, ?, 0.0, 1.0) ON CONFLICT DO NOTHING",
            [skin, skin, rarity, RANK[rarity]],
        )
        con.execute(
            "INSERT INTO collection_skins VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
            [collection, skin, rarity, RANK[rarity]],
        )
        for wear, short in WEARS:
            if wear not in prices:
                continue
            name = name_of(skin, wear)
            con.execute(
                "INSERT INTO items (item_id, skin_id, variant, wear, wear_short, "
                "market_hash_name, min_float, max_float, rarity, rarity_rank) "
                "VALUES (?, ?, 'normal', ?, ?, ?, 0.0, 1.0, ?, ?) ON CONFLICT DO NOTHING",
                [f"{skin}|normal|{short}", skin, wear, short, name, rarity, RANK[rarity]],
            )
            price = prices[wear]
            row = {
                "as_of": as_of, "market_hash_name": name, "tier": "cheap",
                "reference_price_usd": price,
                "buy_venue": "skinport", "buy_price_usd": price, "buy_kind": "completed_sale",
                "sell_venue": "skinport", "sell_gross_usd": price, "sell_net_usd": price,
                "sell_kind": "completed_sale", "seller_fee": 0.0,
                "sell_low_usd": price * 0.8, "venues_compared": 1, "sell_sale_count": 100,
                "lowest_ask_usd": price, "skinport_median_usd": price,
                "sale_count": 100, "price_dispersion": 0.4, "n_venues": 1,
                "phase_ambiguous": False, "used_listing": False, "thin_volume": False,
                "fee_confirmed": True, "confidence": "high",
            }
            row.update(overrides.get(name, {}))
            columns = ", ".join(row)
            marks = ", ".join("?" for _ in row)
            con.execute(f"INSERT INTO fair_value ({columns}) VALUES ({marks})", list(row.values()))
    for collection, k in (("boring", 1), ("lottery", 3)):
        con.execute(
            "INSERT INTO tradeup_pools VALUES (?, 'standard', 'Mil-Spec Grade', "
            "'Restricted', 1, ?, TRUE, NULL) ON CONFLICT DO NOTHING",
            [collection, k],
        )
    for skin, (collection, rarity, _) in SKINS.items():
        if rarity == "Restricted":
            k = 1 if collection == "boring" else 3
            con.execute(
                "INSERT INTO tradeup_outcomes VALUES (?, 'standard', 'Mil-Spec Grade', "
                "?, 'Restricted', 0.0, 1.0, ?) ON CONFLICT DO NOTHING",
                [collection, skin, 1.0 / k],
            )
    for skin, (_, rarity, prices) in SKINS.items():
        for wear in prices:
            con.execute(
                "INSERT INTO pricing_universe VALUES (?, 'both', 'normal', ?, ?, ?, 1, "
                "FALSE, 1, ?) ON CONFLICT DO NOTHING",
                [name_of(skin, wear), wear, rarity, RANK[rarity], now],
            )
    # One Skinport observation so "prices as of" has something to report.
    con.execute(
        "INSERT INTO price_observations VALUES (nextval('price_observation_seq'), ?, "
        "'skinport', ?, 'completed_sale', 'median', 30, 1.0, 'EUR', 1.0, 1.0, 100, "
        "NULL, TRUE, NULL) ON CONFLICT DO NOTHING",
        [name_of("a1", "Factory New"), datetime.combine(as_of, datetime.min.time())],
    )


@pytest.fixture
def market(tmp_path, monkeypatch):
    """(cfg, con) against a temporary database holding the synthetic market."""
    load_config.cache_clear()
    cfg = load_config()
    monkeypatch.setattr(
        type(cfg), "database", property(lambda self: tmp_path / "market.duckdb")
    )
    monkeypatch.setattr(type(cfg), "site_dir", property(lambda self: tmp_path / "site"))
    # The synthetic market is normal-only and Mil-Spec only.
    monkeypatch.setitem(cfg.evaluate, "variants", {"normal": True})
    monkeypatch.setitem(cfg.evaluate, "input_rarities", ["Mil-Spec Grade"])
    monkeypatch.setitem(cfg.evaluate["monte_carlo"], "draws", 4000)
    # Keep every positive contract of a family, so tests can look up any split.
    monkeypatch.setitem(cfg.evaluate, "max_stored_per_family", 500)
    # Exact floats, so one outcome is one wear. The uniform model has its own tests.
    monkeypatch.setitem(cfg.evaluate, "input_float_model", "point")
    con = db.connect(cfg.database)
    seed_market(con)
    yield cfg, con
    con.close()
    load_config.cache_clear()
