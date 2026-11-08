"""Venue parsers and the fair-value rule, on fixtures rather than live APIs.

The Skinport and Steam fixtures are trimmed copies of real responses captured on
2026-11-08, so the parsers are pinned to shapes that actually occurred.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from cs2skins import db
from cs2skins.config import load_config
from cs2skins.prices import skinport, steam
from cs2skins.prices.base import Kind, Stat, write_observations
from cs2skins.transform import build_fair_value

OBSERVED_AT = datetime(2026, 11, 8, 12, 0, 0)

# A real /v1/sales/history row.
SKINPORT_SALES = [
    {
        "market_hash_name": "AK-47 | Redline (Field-Tested)",
        "currency": "EUR",
        "last_24_hours": {"min": 22.53, "max": 350, "avg": 55.67, "median": 22.86, "volume": 10},
        "last_7_days": {"min": 13.33, "max": 350, "avg": 35.47, "median": 22.93, "volume": 87},
        "last_30_days": {"min": 13.33, "max": 485, "avg": 32.24, "median": 23.09, "volume": 301},
        "last_90_days": {"min": 13.33, "max": 1896.33, "avg": 37.79, "median": 25, "volume": 947},
    },
    {
        "market_hash_name": "Nothing | Ever Sold (Factory New)",
        "currency": "EUR",
        "last_24_hours": {"min": None, "max": None, "avg": None, "median": None, "volume": 0},
        "last_30_days": {"min": None, "max": None, "avg": None, "median": None, "volume": 0},
    },
]

# A real /v1/items row, including the all-null shape for an unlisted item.
SKINPORT_ITEMS = [
    {
        "market_hash_name": "AK-47 | Redline (Field-Tested)",
        "currency": "EUR",
        "min_price": 21.0,
        "max_price": 400.0,
        "mean_price": 30.0,
        "median_price": 24.0,
        "quantity": 42,
    },
    {
        "market_hash_name": "Sticker Slab | Hot Wings",
        "currency": "EUR",
        "min_price": None,
        "max_price": None,
        "mean_price": None,
        "median_price": None,
        "quantity": 0,
    },
]


# ---- Skinport -------------------------------------------------------------

def test_skinport_sales_parse_into_completed_sales():
    observations = skinport.parse_sales_history(SKINPORT_SALES, OBSERVED_AT)
    assert observations
    assert {o.kind for o in observations} == {Kind.COMPLETED_SALE}
    assert {o.currency for o in observations} == {"EUR"}

    thirty = [o for o in observations if o.window_days == 30]
    by_stat = {o.stat: o for o in thirty}
    assert by_stat[Stat.MEDIAN].price_native == pytest.approx(23.09)
    assert by_stat[Stat.MIN].price_native == pytest.approx(13.33)
    assert by_stat[Stat.MAX].price_native == pytest.approx(485.0)
    assert by_stat[Stat.MEDIAN].sale_count == 301


def test_skinport_skips_windows_with_no_volume():
    """Zero sales in a window is not a price."""
    observations = skinport.parse_sales_history(SKINPORT_SALES, OBSERVED_AT)
    names = {o.market_hash_name for o in observations}
    assert "Nothing | Ever Sold (Factory New)" not in names


def test_skinport_name_filter_applies():
    observations = skinport.parse_sales_history(
        SKINPORT_SALES, OBSERVED_AT, wanted={"AK-47 | Redline (Field-Tested)"}
    )
    assert {o.market_hash_name for o in observations} == {
        "AK-47 | Redline (Field-Tested)"
    }


def test_skinport_items_parse_as_listings_not_sales():
    observations = skinport.parse_items(SKINPORT_ITEMS, OBSERVED_AT)
    assert {o.kind for o in observations} == {Kind.LISTING}
    by_stat = {o.stat: o for o in observations}
    assert by_stat[Stat.LOWEST_ASK].price_native == pytest.approx(21.0)
    assert by_stat[Stat.LOWEST_ASK].quantity_listed == 42
    # Nothing listed means no ask at all.
    assert all(o.market_hash_name != "Sticker Slab | Hot Wings" for o in observations)


# ---- Steam ----------------------------------------------------------------

@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("$23.45", 23.45),
        ("$1,234.56", 1234.56),
        ("$0.03", 0.03),
        ("23,45€", 23.45),
        ("1.234,56€", 1234.56),
        (None, None),
        ("", None),
        ("--", None),
    ],
)
def test_steam_money_parsing(raw, expected):
    result = steam.parse_money(raw)
    if expected is None:
        assert result is None
    else:
        assert result == pytest.approx(expected)


def test_steam_priceoverview_splits_ask_from_sale():
    """lowest_price is an ask; median_price is completed sales over 24h.

    Keeping them distinct is what lets the fair-value rule prefer sales, per
    SCOPE.md rule 1.
    """
    payload = {
        "success": True,
        "lowest_price": "$24.99",
        "volume": "1,234",
        "median_price": "$23.45",
    }
    observations = steam.parse_priceoverview(
        payload, "AK-47 | Redline (Field-Tested)", OBSERVED_AT
    )
    by_kind = {o.kind: o for o in observations}
    assert by_kind[Kind.COMPLETED_SALE].stat is Stat.MEDIAN
    assert by_kind[Kind.COMPLETED_SALE].price_native == pytest.approx(23.45)
    assert by_kind[Kind.COMPLETED_SALE].sale_count == 1234
    assert by_kind[Kind.LISTING].stat is Stat.LOWEST_ASK
    assert by_kind[Kind.LISTING].price_native == pytest.approx(24.99)
    assert all(o.currency == "USD" for o in observations)


def test_steam_unsuccessful_payload_yields_nothing():
    assert steam.parse_priceoverview({"success": False}, "x", OBSERVED_AT) == []
    assert steam.parse_priceoverview({}, "x", OBSERVED_AT) == []
    # A rate-limited Steam response is a bare null.
    assert steam.parse_priceoverview(None, "x", OBSERVED_AT) == []


def test_steam_item_with_no_sales_still_gives_an_ask():
    payload = {"success": True, "lowest_price": "$0.05"}
    observations = steam.parse_priceoverview(payload, "cheap", OBSERVED_AT)
    assert len(observations) == 1
    assert observations[0].kind is Kind.LISTING


# ---- fair value -----------------------------------------------------------

@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    """A real config against a temporary database, with a seeded universe."""
    load_config.cache_clear()
    cfg = load_config()
    monkeypatch.setattr(
        type(cfg), "database", property(lambda self: tmp_path / "test.duckdb")
    )
    con = db.connect(cfg.database)
    yield cfg, con
    con.close()
    load_config.cache_clear()


def _seed_universe(con, names: list[tuple[str, bool]]) -> None:
    con.executemany(
        """
        INSERT INTO pricing_universe (
            market_hash_name, role, variant, wear, rarity, rarity_rank,
            n_items, phase_ambiguous, n_collections, built_at
        ) VALUES (?, 'both', 'normal', 'Field-Tested', 'Classified', 4, 1, ?, 1, ?)
        """,
        [(name, ambiguous, OBSERVED_AT) for name, ambiguous in names],
    )


class _Fx:
    """Fixed EUR rate, so the test does not depend on a live FX pull."""

    def usd_per_unit(self, currency, on):
        return {"USD": 1.0, "EUR": 1.12, "CNY": 0.14}.get(currency)


def test_cheap_item_is_priced_off_steam(pipeline):
    """Under about $5 the fair-value rule uses the Steam median sale."""
    cfg, con = pipeline
    _seed_universe(con, [("Cheap | Thing (Field-Tested)", False)])

    observations = steam.parse_priceoverview(
        {"success": True, "median_price": "$2.50", "lowest_price": "$2.90", "volume": "900"},
        "Cheap | Thing (Field-Tested)",
        OBSERVED_AT,
    )
    write_observations(cfg, con, observations, ingest_id=None, fx=_Fx())

    report = build_fair_value(cfg, con, OBSERVED_AT.date())
    assert report.rows_written == 1

    row = con.execute(
        "SELECT tier, sell_venue, sell_gross_usd, sell_net_usd, buy_price_usd, "
        "       sale_count, confidence, used_listing, thin_volume "
        "FROM fair_value"
    ).fetchone()
    tier, sell_venue, gross, net, buy, sale_count, confidence, listing, thin = row
    assert tier == "cheap"
    assert sell_venue == "steam"
    assert gross == pytest.approx(2.50)
    # Steam takes about 15%, so the output is worth less than the headline.
    assert net == pytest.approx(2.50 * (1 - cfg.fees("steam").seller_fee))
    assert buy == pytest.approx(2.50)
    assert sale_count == 900
    assert confidence == "high"
    assert listing is False
    assert thin is False


def test_mid_tier_item_is_priced_off_skinport_in_usd(pipeline):
    """$5 to $200 prices against CSFloat or Skinport, converted from EUR."""
    cfg, con = pipeline
    name = "AK-47 | Redline (Field-Tested)"
    _seed_universe(con, [(name, False)])

    write_observations(
        cfg,
        con,
        skinport.parse_sales_history(SKINPORT_SALES, OBSERVED_AT, wanted={name}),
        ingest_id=None,
        fx=_Fx(),
    )
    write_observations(
        cfg,
        con,
        steam.parse_priceoverview(
            {"success": True, "median_price": "$30.00", "volume": "40"},
            name,
            OBSERVED_AT,
        ),
        ingest_id=None,
        fx=_Fx(),
    )

    report = build_fair_value(cfg, con, OBSERVED_AT.date())
    assert report.rows_written == 1

    (tier, sell_venue, gross, net, dispersion, cross_venue, steam_median) = con.execute(
        "SELECT tier, sell_venue, sell_gross_usd, sell_net_usd, price_dispersion, "
        "       cross_check_venue, steam_median_usd FROM fair_value"
    ).fetchone()

    assert tier == "mid"
    assert sell_venue == "skinport"
    # The 30-day window is preferred over 24h/7d/90d.
    assert gross == pytest.approx(23.09 * 1.12)
    assert net == pytest.approx(gross * (1 - cfg.fees("skinport").seller_fee))
    # (max - min) / median over the 30-day window.
    assert dispersion == pytest.approx((485.0 - 13.33) / 23.09)
    # Steam is the cross-check at this tier, carried but not used for value.
    assert cross_venue == "steam"
    assert steam_median == pytest.approx(30.00)


def test_listing_only_item_is_flagged_low_confidence(pipeline):
    """A listing may stand in for a sale, but never silently."""
    cfg, con = pipeline
    name = "Illiquid | Thing (Field-Tested)"
    _seed_universe(con, [(name, False)])

    write_observations(
        cfg,
        con,
        skinport.parse_items(
            [
                {
                    "market_hash_name": name,
                    "currency": "EUR",
                    "min_price": 40.0,
                    "median_price": 45.0,
                    "mean_price": 46.0,
                    "max_price": 60.0,
                    "quantity": 3,
                }
            ],
            OBSERVED_AT,
        ),
        ingest_id=None,
        fx=_Fx(),
    )

    build_fair_value(cfg, con, OBSERVED_AT.date())
    used_listing, confidence, thin, sell_kind = con.execute(
        "SELECT used_listing, confidence, thin_volume, sell_kind FROM fair_value"
    ).fetchone()
    assert used_listing is True
    assert sell_kind == "listing"
    assert confidence == "low"
    assert thin is True


def test_phase_ambiguous_name_is_capped_at_medium_confidence(pipeline):
    """A Doppler name blends phases, so it can never be high confidence."""
    cfg, con = pipeline
    name = "★ Bayonet | Doppler (Factory New)"
    _seed_universe(con, [(name, True)])

    write_observations(
        cfg,
        con,
        skinport.parse_sales_history(
            [
                {
                    "market_hash_name": name,
                    "currency": "EUR",
                    "last_30_days": {
                        "min": 400.0, "max": 3000.0, "avg": 900.0,
                        "median": 700.0, "volume": 60,
                    },
                }
            ],
            OBSERVED_AT,
        ),
        ingest_id=None,
        fx=_Fx(),
    )

    build_fair_value(cfg, con, OBSERVED_AT.date())
    tier, confidence, ambiguous, notes = con.execute(
        "SELECT tier, confidence, phase_ambiguous, notes FROM fair_value"
    ).fetchone()
    assert tier == "high"
    assert ambiguous is True
    assert confidence == "medium"
    assert "Doppler" in notes


def test_unconfirmed_fees_are_recorded_on_every_row(pipeline):
    """config/fees.yaml marks every fee unconfirmed, and rows must say so."""
    cfg, con = pipeline
    _seed_universe(con, [("Cheap | Thing (Field-Tested)", False)])
    write_observations(
        cfg,
        con,
        steam.parse_priceoverview(
            {"success": True, "median_price": "$1.00", "volume": "500"},
            "Cheap | Thing (Field-Tested)",
            OBSERVED_AT,
        ),
        ingest_id=None,
        fx=_Fx(),
    )
    report = build_fair_value(cfg, con, OBSERVED_AT.date())
    (fee_confirmed,) = con.execute("SELECT fee_confirmed FROM fair_value").fetchone()
    assert fee_confirmed is False
    assert any("unconfirmed" in w for w in report.warnings)


def test_observations_are_idempotent(pipeline):
    """Re-running a snapshot must not double-count."""
    cfg, con = pipeline
    name = "AK-47 | Redline (Field-Tested)"
    observations = skinport.parse_sales_history(
        SKINPORT_SALES, OBSERVED_AT, wanted={name}
    )
    first = write_observations(cfg, con, observations, ingest_id=None, fx=_Fx())
    second = write_observations(cfg, con, observations, ingest_id=None, fx=_Fx())
    assert first > 0
    assert second == 0


def test_reference_venue_price_never_becomes_the_value(pipeline):
    """Buff163 is a benchmark. It must not be the sell venue for anything."""
    cfg, con = pipeline
    assert cfg.fees("buff163").executable is False
    for tier in cfg.tiers:
        assert "buff163" not in tier.sell_venues
        assert "buff163" not in tier.buy_venues


def test_missing_fx_rate_leaves_usd_null_rather_than_guessing(pipeline):
    """An unconvertible price is still a fact; it just has no USD value."""
    cfg, con = pipeline
    name = "AK-47 | Redline (Field-Tested)"
    _seed_universe(con, [(name, False)])

    class _NoRates:
        def usd_per_unit(self, currency, on):
            return None

    write_observations(
        cfg,
        con,
        skinport.parse_sales_history(SKINPORT_SALES, OBSERVED_AT, wanted={name}),
        ingest_id=None,
        fx=_NoRates(),
    )
    native, usd = con.execute(
        "SELECT price_native, price_usd FROM price_observations LIMIT 1"
    ).fetchone()
    assert native is not None
    assert usd is None

    report = build_fair_value(cfg, con, OBSERVED_AT.date())
    assert report.rows_written == 0
    assert any("no FX rate" in w for w in report.warnings)


def test_observations_outside_the_lookback_are_ignored(pipeline):
    cfg, con = pipeline
    name = "Cheap | Thing (Field-Tested)"
    _seed_universe(con, [(name, False)])
    stale = OBSERVED_AT - timedelta(days=120)
    write_observations(
        cfg,
        con,
        steam.parse_priceoverview(
            {"success": True, "median_price": "$2.00", "volume": "100"}, name, stale
        ),
        ingest_id=None,
        fx=_Fx(),
    )
    report = build_fair_value(cfg, con, OBSERVED_AT.date())
    assert report.rows_written == 0
    assert any("no price observations" in w for w in report.warnings)
