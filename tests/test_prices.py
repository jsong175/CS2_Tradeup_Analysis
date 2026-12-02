"""Venue parsers and the fair-value rule, on fixtures rather than live APIs.

The Skinport fixtures are trimmed copies of real responses captured on
2026-11-08, so the parser is pinned to shapes that actually occurred.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from cs2skins import db
from cs2skins.config import load_config
from cs2skins.prices import skinport
from cs2skins.prices.base import Kind, PriceObservation, Stat, write_observations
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


def _sale(venue: str, name: str, median_usd: float, count: int,
          low: float | None = None, high: float | None = None) -> list[PriceObservation]:
    """Completed-sale median (plus optional min/max) for a USD venue."""
    common = dict(market_hash_name=name, venue=venue, observed_at=OBSERVED_AT,
                  kind=Kind.COMPLETED_SALE, currency="USD", sale_count=count,
                  window_days=None)
    rows = [PriceObservation(stat=Stat.MEDIAN, price_native=median_usd, **common)]
    if low is not None and high is not None:
        rows.append(PriceObservation(stat=Stat.MIN, price_native=low, **common))
        rows.append(PriceObservation(stat=Stat.MAX, price_native=high, **common))
    return rows


def test_cheap_item_is_priced_off_skinport(pipeline):
    """Under about $5 the fair-value rule uses the Skinport median sale."""
    cfg, con = pipeline
    _seed_universe(con, [("Cheap | Thing (Field-Tested)", False)])

    observations = skinport.parse_sales_history(
        [
            {
                "market_hash_name": "Cheap | Thing (Field-Tested)",
                "currency": "EUR",
                "last_30_days": {
                    "min": 1.50, "max": 3.00, "avg": 2.10,
                    "median": 2.00, "volume": 900,
                },
            }
        ],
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
    assert sell_venue == "skinport"
    assert gross == pytest.approx(2.00 * 1.12)
    # Skinport withholds a seller fee, so the output is worth less than the headline.
    assert net == pytest.approx(cfg.fees("skinport").net_sell(gross))
    assert net < gross
    assert buy == pytest.approx(gross)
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
    # A legacy Steam observation (the venue is reference-only since 2026-11-09).
    write_observations(cfg, con, _sale("steam", name, 30.00, 40), ingest_id=None, fx=_Fx())

    report = build_fair_value(cfg, con, OBSERVED_AT.date())
    assert report.rows_written == 1

    (tier, sell_venue, gross, net, dispersion, cross_venue, steam_median) = con.execute(
        "SELECT tier, sell_venue, sell_gross_usd, sell_net_usd, price_dispersion, "
        "       cross_check_venue, steam_median_usd FROM fair_value"
    ).fetchone()

    assert tier == "mid"
    # Steam never becomes the venue, even when it has the only other price.
    assert sell_venue == "skinport"
    # The 30-day window is preferred over 24h/7d/90d.
    assert gross == pytest.approx(23.09 * 1.12)
    assert net == pytest.approx(cfg.fees("skinport").net_sell(gross))
    # (max - min) / median over the 30-day window.
    assert dispersion == pytest.approx((485.0 - 13.33) / 23.09)
    # Steam is not a cross-check any more; its median is carried for the record only.
    assert cross_venue is None
    assert steam_median == pytest.approx(30.00)


def test_two_venues_are_not_blended_each_side_takes_one(pipeline):
    """SCOPE rule 6 (2026-12-02): no cross-venue median.

    The input is priced at the cheaper venue's buy price and the output at the
    lower of the two venue nets, each venue at its own fee. Both venues'
    medians stay on the row, the chosen venue is recorded per side, and volume
    still adds across venues.
    """
    cfg, con = pipeline
    name = "Two | Venues (Field-Tested)"
    _seed_universe(con, [(name, False)])
    write_observations(cfg, con, _sale("csfloat", name, 50.00, 12, 45.0, 55.0),
                       ingest_id=None, fx=_Fx())
    write_observations(cfg, con, _sale("skinport", name, 40.00, 30, 30.0, 50.0),
                       ingest_id=None, fx=_Fx())

    report = build_fair_value(cfg, con, OBSERVED_AT.date())
    assert report.rows_written == 1
    assert report.two_venue == 1

    (buy_venue, buy, sell_venue, gross, net, fee, count, sell_count, low,
     dispersion, compared, cs_median, sp_median, confidence) = con.execute(
        "SELECT buy_venue, buy_price_usd, sell_venue, sell_gross_usd, sell_net_usd, "
        "       seller_fee, sale_count, sell_sale_count, sell_low_usd, "
        "       price_dispersion, venues_compared, csfloat_median_usd, "
        "       skinport_median_usd, confidence FROM fair_value"
    ).fetchone()
    cs, sp = cfg.fees("csfloat"), cfg.fees("skinport")
    # Skinport is cheaper to buy on and also nets less, so it takes both sides.
    assert buy_venue == "skinport"
    assert buy == pytest.approx(sp.gross_buy(40.0))
    assert sell_venue == "skinport"
    assert gross == pytest.approx(40.0)
    assert net == pytest.approx(min(cs.net_sell(50.0), sp.net_sell(40.0)))
    assert fee == pytest.approx(1 - sp.net_sell(40.0) / 40.0)
    assert count == 42                 # liquidity is the whole market
    assert sell_count == 30            # the sales behind the price actually used
    assert low == pytest.approx(30.0)
    assert dispersion == pytest.approx((50 - 30) / 40)
    assert compared == 2
    assert (cs_median, sp_median) == (pytest.approx(50.0), pytest.approx(40.0))
    assert confidence == "high"


def test_the_sides_can_land_on_different_venues(pipeline):
    """Cheaper to buy on CSFloat, yet Skinport's 12% fee makes its net lower."""
    cfg, con = pipeline
    name = "Split | Sides (Field-Tested)"
    _seed_universe(con, [(name, False)])
    write_observations(cfg, con, _sale("csfloat", name, 50.00, 12), ingest_id=None, fx=_Fx())
    write_observations(cfg, con, _sale("skinport", name, 52.00, 30), ingest_id=None, fx=_Fx())

    build_fair_value(cfg, con, OBSERVED_AT.date())
    buy_venue, buy, sell_venue, net = con.execute(
        "SELECT buy_venue, buy_price_usd, sell_venue, sell_net_usd FROM fair_value"
    ).fetchone()
    cs, sp = cfg.fees("csfloat"), cfg.fees("skinport")
    assert sp.net_sell(52.0) < cs.net_sell(50.0)      # the premise of the test
    assert (buy_venue, sell_venue) == ("csfloat", "skinport")
    assert buy == pytest.approx(cs.gross_buy(50.0))
    assert net == pytest.approx(sp.net_sell(52.0))


def test_choose_venues_is_pure_and_honours_the_output_rule():
    from cs2skins.transform import VenueQuote, choose_venues

    quotes = [
        VenueQuote("csfloat", gross=50.0, net=49.0, buy=50.0, kind="completed_sale", sale_count=4),
        VenueQuote("skinport", gross=40.0, net=35.2, buy=40.0, kind="completed_sale", sale_count=9),
    ]
    lower = choose_venues(quotes, "lower_net")
    assert (lower.buy.venue, lower.sell.venue, lower.sale_count) == ("skinport", "skinport", 13)
    best = choose_venues(quotes, "best_net")
    assert (best.buy.venue, best.sell.venue) == ("skinport", "csfloat")
    # One venue available: that venue is the price on both sides.
    alone = choose_venues(quotes[:1])
    assert (alone.buy.venue, alone.sell.venue, alone.compared) == ("csfloat", "csfloat", 1)
    assert choose_venues([]) is None
    with pytest.raises(ValueError):
        choose_venues(quotes, "median")


def test_listing_only_venue_does_not_dilute_a_venue_with_sales(pipeline):
    """A venue that only has an ask is ignored when another venue has a sale."""
    cfg, con = pipeline
    name = "Mixed | Thing (Field-Tested)"
    _seed_universe(con, [(name, False)])
    write_observations(cfg, con, _sale("csfloat", name, 50.00, 12), ingest_id=None, fx=_Fx())
    write_observations(
        cfg, con,
        skinport.parse_items(
            [{"market_hash_name": name, "currency": "EUR", "min_price": 10.0,
              "median_price": 12.0, "mean_price": 12.0, "max_price": 15.0, "quantity": 5}],
            OBSERVED_AT,
        ),
        ingest_id=None, fx=_Fx(),
    )

    build_fair_value(cfg, con, OBSERVED_AT.date())
    sell_venue, gross, used_listing, lowest_ask = con.execute(
        "SELECT sell_venue, sell_gross_usd, used_listing, lowest_ask_usd FROM fair_value"
    ).fetchone()
    assert sell_venue == "csfloat"
    assert gross == pytest.approx(50.0)
    assert used_listing is False
    # The ask is still carried as a cross-check.
    assert lowest_ask == pytest.approx(10.0 * 1.12)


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


def test_fee_confirmation_is_recorded_on_every_row(pipeline):
    """A row is fee_confirmed only when every fee behind it is confirmed."""
    cfg, con = pipeline
    confirmed = "Confirmed | Venue (Field-Tested)"
    unconfirmed = "Unconfirmed | Venue (Field-Tested)"
    _seed_universe(con, [(confirmed, False), (unconfirmed, False)])
    # Skinport's fee was confirmed against its own page on 2026-12-02;
    # CSFloat's was not (its terms give only a 5% ceiling).
    assert cfg.fees("skinport").confirmed is True
    assert cfg.fees("csfloat").confirmed is False
    write_observations(cfg, con, _sale("skinport", confirmed, 20.00, 50), ingest_id=None, fx=_Fx())
    write_observations(cfg, con, _sale("csfloat", unconfirmed, 20.00, 50), ingest_id=None, fx=_Fx())

    build_fair_value(cfg, con, OBSERVED_AT.date())
    flags = dict(con.execute(
        "SELECT market_hash_name, fee_confirmed FROM fair_value"
    ).fetchall())
    assert flags == {confirmed: True, unconfirmed: False}


def test_a_fee_rounded_up_to_the_cent_bites_on_cent_priced_items():
    """Skinport rounds its fee up to the eurocent, so the minimum fee is 0.01."""
    load_config.cache_clear()
    sp = load_config().fees("skinport")
    assert sp.fee_increment == pytest.approx(0.01)
    # 8% of 0.04 is 0.0032, charged as 0.01: a quarter of the price.
    assert sp.net_sell(0.04) == pytest.approx(0.03)
    # A fee that is already a whole cent is not rounded further.
    assert sp.net_sell(1.00) == pytest.approx(0.92)
    # Rounding happens in the venue's currency: one eurocent is 1.12 US cents.
    assert sp.net_sell(0.0448, usd_per_unit=1.12) == pytest.approx(0.0448 - 0.0112)
    # On a normal price the rounding is noise.
    assert sp.net_sell(100.0) == pytest.approx(92.0)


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
        [
            PriceObservation(
                market_hash_name=name, venue="skinport", observed_at=stale,
                kind=Kind.COMPLETED_SALE, stat=Stat.MEDIAN, price_native=2.00,
                currency="EUR", sale_count=100, window_days=30,
            )
        ],
        ingest_id=None,
        fx=_Fx(),
    )
    report = build_fair_value(cfg, con, OBSERVED_AT.date())
    assert report.rows_written == 0
    assert any("no price observations" in w for w in report.warnings)
