"""CSFloat: the windowed sales parser and the bounded, prioritised queue.

Fixtures mirror the real response shape captured 2026-11-10: a list of sales
with price in cents, sold_at, the item's float, and a `reference` block with
CSFloat's base_price.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from cs2skins import db
from cs2skins.config import load_config
from cs2skins.prices import csfloat
from cs2skins.prices.base import Kind, PriceObservation, Stat, write_observations

NOW = datetime(2026, 11, 10, 12, 0, 0)


def _sale(cents: int, days_ago: float, base_cents: int = 2400) -> dict:
    sold = (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
    return {
        "id": "x",
        "price": cents,
        "state": "sold",
        "sold_at": sold,
        "reference": {"base_price": base_cents, "predicted_price": 2532},
        "item": {"float_value": 0.25, "paint_seed": 508},
    }


# ---- parser ---------------------------------------------------------------

def test_parser_applies_the_lookback_window_to_sold_at():
    """40 most-recent sales can span months; only the window counts."""
    payload = [_sale(3000, 1), _sale(2000, 5), _sale(1000, 45), _sale(500, 60)]
    observations = csfloat.parse_sales(payload, "X", NOW, lookback_days=30)
    sales = [o for o in observations if o.kind is Kind.COMPLETED_SALE]
    by_stat = {o.stat: o for o in sales}
    assert by_stat[Stat.MEDIAN].price_native == pytest.approx(25.0)
    assert by_stat[Stat.MIN].price_native == pytest.approx(20.0)
    assert by_stat[Stat.MAX].price_native == pytest.approx(30.0)
    assert by_stat[Stat.MEDIAN].sale_count == 2       # the two inside 30 days
    assert by_stat[Stat.MEDIAN].window_days == 30
    assert all(o.currency == "USD" for o in sales)


def test_parser_keeps_base_price_as_a_reference_model_not_a_sale():
    observations = csfloat.parse_sales([_sale(2712, 1, base_cents=2400)], "X", NOW)
    model = [o for o in observations if o.kind is Kind.REFERENCE_MODEL]
    assert len(model) == 1
    assert model[0].price_native == pytest.approx(24.00)
    assert model[0].sale_count is None


def test_parser_with_no_sales_in_window_emits_only_the_reference():
    observations = csfloat.parse_sales([_sale(1000, 90)], "X", NOW)
    assert [o.kind for o in observations] == [Kind.REFERENCE_MODEL]


def test_parser_handles_empty_and_malformed_payloads():
    assert csfloat.parse_sales([], "X", NOW) == []
    assert csfloat.parse_sales(None, "X", NOW) == []
    assert csfloat.parse_sales({"data": [{"nonsense": 1}]}, "X", NOW) == []


# ---- queue ----------------------------------------------------------------

@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    load_config.cache_clear()
    cfg = load_config()
    monkeypatch.setattr(
        type(cfg), "database", property(lambda self: tmp_path / "csfloat.duckdb")
    )
    con = db.connect(cfg.database)
    monkeypatch.setattr(csfloat, "utcnow", lambda: NOW)
    yield cfg, con
    con.close()
    load_config.cache_clear()


def _seed(con, names: list[tuple[str, str | None, float | None]]) -> None:
    """(name, tier, reference price); tier None = no fair value yet."""
    for name, tier, ref in names:
        con.execute(
            """
            INSERT INTO pricing_universe (
                market_hash_name, role, variant, wear, rarity, rarity_rank,
                n_items, phase_ambiguous, n_collections, built_at
            ) VALUES (?, 'both', 'normal', 'Field-Tested', 'Classified', 4, 1, FALSE, 1, ?)
            """,
            [name, NOW],
        )
        if tier is not None:
            con.execute(
                """
                INSERT INTO fair_value (
                    as_of, market_hash_name, tier, reference_price_usd,
                    phase_ambiguous, used_listing, thin_volume, fee_confirmed, confidence
                ) VALUES (?, ?, ?, ?, FALSE, FALSE, FALSE, FALSE, 'high')
                """,
                [NOW.date(), name, tier, ref],
            )


def _seen(cfg, con, name: str, when: datetime) -> None:
    write_observations(
        cfg, con,
        [PriceObservation(market_hash_name=name, venue="csfloat", observed_at=when,
                          kind=Kind.COMPLETED_SALE, stat=Stat.MEDIAN, price_native=1.0,
                          currency="USD", sale_count=5, window_days=30)],
        ingest_id=None,
    )


def test_queue_takes_all_due_high_tier_first_then_a_mid_sample(pipeline, monkeypatch):
    cfg, con = pipeline
    monkeypatch.setitem(cfg.venue_settings("csfloat"), "max_requests_per_run", 4)
    _seed(con, [
        ("knife-a", "high", 900.0), ("knife-b", "high", 2500.0),
        ("mid-1", "mid", 30.0), ("mid-2", "mid", 40.0), ("mid-3", "mid", 50.0),
        ("cheap-1", "cheap", 1.0),
    ])
    _seen(cfg, con, "mid-2", NOW - timedelta(days=1))     # sampled yesterday: skip
    _seen(cfg, con, "mid-3", NOW - timedelta(days=40))    # sampled long ago: due

    chosen, summary = csfloat.queue(cfg, con, [n for n, _, _ in [
        ("knife-a", 0, 0), ("knife-b", 0, 0), ("mid-1", 0, 0), ("mid-2", 0, 0),
        ("mid-3", 0, 0), ("cheap-1", 0, 0)]])

    # High tier first, dearest first; then never-seen mid before stale mid.
    assert chosen == ["knife-b", "knife-a", "mid-1", "mid-3"]
    assert "cheap-1" not in chosen
    assert "4 names this run (cap 4)" in summary
    assert "2 high-tier due of 2 due / 2 total" in summary


def test_queue_skips_high_tier_names_seen_today(pipeline):
    cfg, con = pipeline
    _seed(con, [("knife-a", "high", 900.0), ("knife-b", "high", 800.0)])
    _seen(cfg, con, "knife-a", NOW - timedelta(hours=3))
    chosen, _ = csfloat.queue(cfg, con, ["knife-a", "knife-b"])
    assert chosen == ["knife-b"]


def test_queue_never_requests_cheap_tier(pipeline):
    cfg, con = pipeline
    _seed(con, [("cheap-1", "cheap", 0.5), ("cheap-2", "cheap", 3.0)])
    chosen, _ = csfloat.queue(cfg, con, ["cheap-1", "cheap-2"])
    assert chosen == []


def test_queue_is_empty_before_the_first_fair_value(pipeline):
    """No tiers yet means nothing to prioritise; the summary says why."""
    cfg, con = pipeline
    _seed(con, [("a", None, None), ("b", None, None)])
    chosen, summary = csfloat.queue(cfg, con, ["a", "b"])
    assert chosen == []
    assert "run build-fair-value first" in summary


def test_queue_spends_leftover_quota_on_the_contract_top_up(pipeline, monkeypatch):
    """After the high tier, names in the best-ranked contracts come next, even
    cheap ones, ahead of the mid-tier sample; fresh ones are skipped."""
    cfg, con = pipeline
    monkeypatch.setitem(cfg.venue_settings("csfloat"), "max_requests_per_run", 4)
    _seed(con, [
        ("knife-a", "high", 900.0),
        ("cheap-input", "cheap", 0.4), ("mid-outcome", "mid", 30.0),
        ("cheap-fresh", "cheap", 0.5),
        ("mid-1", "mid", 20.0), ("mid-2", "mid", 25.0),
    ])
    con.executemany(
        "INSERT INTO csfloat_topup_queue VALUES (?, ?, ?, ?)",
        [("mid-outcome", NOW, 1, "outcome"), ("cheap-input", NOW, 2, "input"),
         ("cheap-fresh", NOW, 1, "input")],
    )
    _seen(cfg, con, "cheap-fresh", NOW - timedelta(hours=5))    # checked today

    chosen, summary = csfloat.queue(
        cfg, con, ["knife-a", "cheap-input", "mid-outcome", "cheap-fresh", "mid-1", "mid-2"]
    )
    assert chosen == ["knife-a", "mid-outcome", "cheap-input", "mid-1"]
    assert "2 contract top-up of 2 due" in summary


# ---- pass -----------------------------------------------------------------

class _Resp:
    def __init__(self, payload, remaining):
        self.json_data = payload
        self.requested_at = NOW
        self.status = 200
        self.headers = {"x-ratelimit-remaining": str(remaining), "x-ratelimit-limit": "500"}

    def header_int(self, name):
        return int(self.headers[name.lower()])


class _Client:
    def __init__(self, remaining_sequence):
        self.remaining = list(remaining_sequence)
        self.calls: list[str] = []

    def get_json(self, url, params=None, allow_empty=False):
        self.calls.append(url)
        return _Resp([_sale(2500, 1)], self.remaining.pop(0))


def _universe(con, names):
    for n in names:
        con.execute(
            "INSERT INTO pricing_universe VALUES (?, 'both', 'normal', 'Field-Tested', "
            "'Classified', 4, 1, FALSE, 1, ?)", [n, NOW],
        )


def test_pass_stops_after_several_low_quota_readings(pipeline, monkeypatch):
    """The remaining-quota header bounces between backend nodes, so one low
    reading is ignored; three in a row stop the run with the work saved."""
    cfg, con = pipeline
    monkeypatch.setitem(cfg.venue_settings("csfloat"), "quota_reserve", 20)
    monkeypatch.setattr(csfloat.Config, "secret", staticmethod(lambda name: "key"))
    client = _Client([100, 20, 19, 18, 17, 16])
    monkeypatch.setattr(csfloat, "build_client", lambda cfg, venue, extra_headers=None: client)
    names = [f"n{i}" for i in range(6)]
    _universe(con, names)

    result = csfloat.snapshot(cfg, con, names)

    # Readings 20, 19, 18 are the third consecutive low one at name 4: stop there.
    assert len(client.calls) == 4
    assert result.names_returned == 4
    assert "last 3 responses" in result.skip_reason
    assert "carry over" in result.skip_reason
    (count,) = con.execute(
        "SELECT COUNT(DISTINCT market_hash_name) FROM price_observations WHERE venue='csfloat'"
    ).fetchall()[0]
    assert count == 4


def test_a_single_low_quota_reading_does_not_stop_the_pass(pipeline, monkeypatch):
    cfg, con = pipeline
    monkeypatch.setitem(cfg.venue_settings("csfloat"), "quota_reserve", 20)
    monkeypatch.setattr(csfloat.Config, "secret", staticmethod(lambda name: "key"))
    client = _Client([467, 69, 476, 5, 499, 480])   # the bounce seen live, plus one dip
    monkeypatch.setattr(csfloat, "build_client", lambda cfg, venue, extra_headers=None: client)
    names = [f"n{i}" for i in range(6)]
    _universe(con, names)

    result = csfloat.snapshot(cfg, con, names)
    assert len(client.calls) == 6
    assert result.skip_reason == ""


def test_pass_skips_cleanly_without_a_key(pipeline, monkeypatch):
    cfg, con = pipeline
    monkeypatch.setattr(csfloat.Config, "secret", staticmethod(lambda name: None))
    result = csfloat.snapshot(cfg, con, ["a"])
    assert result.skipped is True
    assert "CSFLOAT_API_KEY" in result.skip_reason
