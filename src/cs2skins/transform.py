"""Processing: price_observations into the analysis-ready fair_value table.

This is the "ready for analysis" half of the pipeline. It applies the SCOPE.md
fair-value rule and nothing else. There is no EV here, no ranking and no
regression: Phase 1 and Phase 2 read fair_value and decide those for themselves.

What the rule does, per market_hash_name per as-of date:

  1. Gather the most recent observation per (venue, kind, stat) inside the
     lookback window.
  2. Pick a reference price to decide the tier. It is the MEDIAN of the
     completed-sale medians across executable venues, so no single venue
     decides which tier an item lands in; if no venue has a completed sale, the
     median of listing medians is used and the row is flagged.
  3. Take the tier's venue list from config/fees.yaml and price each side on
     ONE venue. Venues are never blended (decision 2026-12-02, SCOPE.md rule
     6). Each venue's net (price less its seller fee) and buy price (price plus
     its buyer fee) are computed first, then:
       * an input is priced at the CHEAPER venue's buy price, because that is
         where you would buy it;
       * an output is priced at the LOWER of the venue nets
         (`fair_value.output_rule: lower_net`), because CSFloat's raw sale
         medians carry sticker and low-float premiums and the higher net would
         systematically pick the inflated number. Phase 2 measured that
         premium; the setting can be moved to `best_net` in config.
     With one venue available, that venue is the price. The venue used on each
     side is recorded on the row, next to both venues' medians.
  4. Value an output at the chosen net sell price and an input at the chosen
     buy price. Those are two different numbers for the same skin, and the gap
     is what kills marginal contracts.

     The buy price uses completed-sale medians, not the lowest ask, even though
     the ask is literally what a buyer clicks. SCOPE.md rule 1 says the
     cheapest ask is often stale or a manipulation and the last few sales are
     the price, and it would be too flattering to cost inputs at a stale ask
     while valuing outputs at a real sale. The lowest ask is stored alongside in
     `lowest_ask_usd` so Phase 2 can measure the gap rather than assume it.
  5. Carry sale_count (summed across the venues with a completed sale, since
     liquidity is the whole market) and the SELL venue's dispersion next to
     every price, plus the best reference-venue price as a cross-check that
     never enters the value itself.
  6. Flag everything that makes the number less trustworthy rather than
     dropping the row: thin volume, listing fallback, phase ambiguity, and
     whether every fee used was confirmed against the venue's own page.

Only executable venues (fees.yaml `executable: true`) can supply a value. Steam
is marked reference-only there, so the 406 names it was sampled on before the
2026-11-09 decision stay visible in `steam_median_usd` and can never enter EV.

A row is never silently discarded for being low quality. Phase 1 filters on the
flags, so the reasons stay visible in the data.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

import duckdb
import numpy as np
import pandas as pd

from .config import Config
from .db import scalar
from .http import utcnow

# The window the fair-value rule reads. Skinport publishes 24h/7d/30d/90d
# aggregates; the 30-day window is the one fees.yaml's lookback matches, with
# the shorter windows as fallbacks when an item had no sales in 30 days.
WINDOW_PREFERENCE: tuple[int | None, ...] = (30, 7, 90, 1, None)

CONFIDENCE_HIGH = "high"
CONFIDENCE_MEDIUM = "medium"
CONFIDENCE_LOW = "low"


@dataclass
class FairValueReport:
    as_of: date
    names_in_universe: int = 0
    names_with_observations: int = 0
    rows_written: int = 0
    by_tier: dict[str, int] = field(default_factory=dict)
    by_confidence: dict[str, int] = field(default_factory=dict)
    listing_fallback: int = 0
    thin_volume: int = 0
    phase_ambiguous: int = 0
    two_venue: int = 0
    missing_usd: int = 0
    warnings: list[str] = field(default_factory=list)

    def summary(self) -> str:
        coverage = (
            0.0
            if not self.names_in_universe
            else 100.0 * self.rows_written / self.names_in_universe
        )
        tiers = ", ".join(f"{k}={v}" for k, v in sorted(self.by_tier.items()))
        conf = ", ".join(f"{k}={v}" for k, v in sorted(self.by_confidence.items()))
        return (
            f"{self.as_of}: {self.rows_written}/{self.names_in_universe} names priced "
            f"({coverage:.1f}%); tiers [{tiers}]; confidence [{conf}]; "
            f"listing fallback {self.listing_fallback}, thin volume {self.thin_volume}, "
            f"two venues compared on {self.two_venue}"
        )


OBSERVATION_SQL = """
WITH scoped AS (
    SELECT
        o.market_hash_name,
        o.venue,
        o.kind,
        o.stat,
        o.window_days,
        o.price_usd,
        o.price_native,
        o.currency,
        o.sale_count,
        o.quantity_listed,
        o.observed_at,
        o.executable,
        ROW_NUMBER() OVER (
            PARTITION BY o.market_hash_name, o.venue, o.kind, o.stat, o.window_days
            ORDER BY o.observed_at DESC
        ) AS recency
    FROM price_observations o
    JOIN pricing_universe u USING (market_hash_name)
    WHERE o.observed_at <= ?
      AND o.observed_at >= ?
)
SELECT market_hash_name, venue, kind, stat, window_days,
       price_usd, price_native, currency, sale_count, quantity_listed,
       observed_at, executable
FROM scoped
WHERE recency = 1
"""


def load_observations(
    con: duckdb.DuckDBPyConnection, as_of: date, lookback_days: int
) -> pd.DataFrame:
    """Latest observation per name/venue/kind/stat inside the lookback window."""
    end = pd.Timestamp(as_of) + pd.Timedelta(days=1)
    start = pd.Timestamp(as_of) - pd.Timedelta(days=lookback_days)
    return con.execute(OBSERVATION_SQL, [end, start]).fetch_df()


def _pick_window(frame: pd.DataFrame) -> pd.DataFrame:
    """Keep one row per (name, venue, kind, stat) using the window preference.

    An item with sales in both the 30-day and 7-day windows should be priced
    off the 30-day figure; one with sales only in the last 24 hours still gets
    a price, from the window that has them.
    """
    if frame.empty:
        return frame
    rank = {window: i for i, window in enumerate(WINDOW_PREFERENCE)}
    frame = frame.copy()
    frame["_window_rank"] = (
        frame["window_days"].map(rank).fillna(len(WINDOW_PREFERENCE)).astype(int)
    )
    frame = frame.sort_values(
        ["market_hash_name", "venue", "kind", "stat", "_window_rank"]
    )
    frame = frame.drop_duplicates(
        subset=["market_hash_name", "venue", "kind", "stat"], keep="first"
    )
    return frame.drop(columns=["_window_rank"])


def _wide(frame: pd.DataFrame) -> pd.DataFrame:
    """Pivot to one row per (name, venue) with the stats as columns."""
    if frame.empty:
        return pd.DataFrame()

    frame = frame.assign(
        field=frame["kind"].str.replace("completed_sale", "sale", regex=False)
        + "_"
        + frame["stat"]
    )
    wide = frame.pivot_table(
        index=["market_hash_name", "venue"],
        columns="field",
        values="price_usd",
        aggfunc="first",
    )
    meta = (
        frame.sort_values("observed_at")
        .groupby(["market_hash_name", "venue"])
        .agg(
            sale_count=("sale_count", "max"),
            quantity_listed=("quantity_listed", "max"),
            observed_at=("observed_at", "max"),
            window_days=("window_days", "min"),
            executable=("executable", "max"),
            n_missing_usd=("price_usd", lambda s: int(s.isna().sum())),
        )
    )
    return wide.join(meta, how="outer").reset_index()


def _dispersion(row: pd.Series) -> float | None:
    """(max - min) / median over recent sales. SCOPE.md's price-confidence input.

    IQR would be better but no free venue endpoint exposes quartiles; the
    min-max spread over the window is what is actually available, and it is
    stored so Phase 1 can propagate it through a Monte Carlo rather than
    pretending the price is a point.
    """
    median_price = row.get("sale_median")
    low, high = row.get("sale_min"), row.get("sale_max")
    if not median_price or median_price <= 0 or pd.isna(low) or pd.isna(high):
        return None
    return float(high - low) / float(median_price)


def _best_price(row: pd.Series) -> tuple[float | None, str]:
    """A venue's best available price and what kind it is.

    Completed sales beat listings, always. SCOPE.md rule 1: the cheapest ask is
    often stale or a manipulation, and the last few sales are the price.
    """
    for column, kind in (
        ("sale_median", "completed_sale"),
        ("sale_mean", "completed_sale"),
        ("listing_median", "listing"),
        ("listing_lowest_ask", "listing"),
    ):
        value = row.get(column)
        if value is not None and not pd.isna(value) and float(value) > 0:
            return float(value), kind
    return None, ""


OUTPUT_RULES = ("lower_net", "best_net")


@dataclass
class VenueQuote:
    """One venue's usable price for a name, with both sides already computed."""

    venue: str
    gross: float
    net: float                 # gross less this venue's seller fee
    buy: float                 # gross plus this venue's buyer fee
    kind: str                  # completed_sale | listing
    sale_count: int | None = None
    dispersion: float | None = None
    low: float | None = None   # cheapest sale in the window, for the spread
    fee_confirmed: bool = False


@dataclass
class VenueChoice:
    """The venue each side of a name is priced on, and what it was chosen from."""

    quotes: list[VenueQuote]   # every venue that was compared
    sell: VenueQuote
    buy: VenueQuote
    kind: str                  # completed_sale, or listing if every venue fell back
    sale_count: int | None     # summed over the compared venues

    @property
    def compared(self) -> int:
        return len(self.quotes)


def venue_quotes(
    cfg: Config,
    group: pd.DataFrame,
    venues: tuple[str, ...],
    rates: dict[str, float] | None = None,
) -> list[VenueQuote]:
    """The listed venues that have a usable price, each at its own fee.

    Venues with a completed sale are used; listing-only venues are used only
    when no venue has a sale, and the result is then flagged as a listing.
    """
    candidates: list[VenueQuote] = []
    for venue in venues:
        if venue not in group.index:
            continue
        row = group.loc[venue]
        price, kind = _best_price(row)
        if price is None:
            continue
        fees = cfg.fees(venue)
        count = row.get("sale_count")
        spread = row.get("dispersion")
        low = row.get("sale_min")
        candidates.append(
            VenueQuote(
                venue=venue,
                gross=price,
                net=fees.net_sell(price, (rates or {}).get(fees.currency, 1.0)),
                buy=fees.gross_buy(price),
                kind=kind,
                sale_count=None if count is None or pd.isna(count) else int(count),
                dispersion=None if spread is None or pd.isna(spread) else float(spread),
                low=None if low is None or pd.isna(low) else float(low),
                fee_confirmed=fees.confirmed,
            )
        )
    with_sales = [q for q in candidates if q.kind == "completed_sale"]
    return with_sales or candidates


def choose_venues(
    quotes: list[VenueQuote], output_rule: str = "lower_net"
) -> VenueChoice | None:
    """Pick one venue per side. Pure: no config, no database.

    Input side: the venue with the lowest buy price. Output side: the venue
    with the lowest net under `lower_net` (the default, conservative while
    CSFloat medians carry sticker premiums) or the highest under `best_net`.
    Ties go to the venue listed first, so the result is deterministic.
    """
    if output_rule not in OUTPUT_RULES:
        raise ValueError(f"output_rule must be one of {OUTPUT_RULES}, got {output_rule!r}")
    if not quotes:
        return None
    buy = min(quotes, key=lambda q: q.buy)
    pick = min if output_rule == "lower_net" else max
    sell = pick(quotes, key=lambda q: q.net)
    counts = [q.sale_count for q in quotes if q.sale_count is not None]
    kinds = {q.kind for q in quotes}
    return VenueChoice(
        quotes=quotes,
        sell=sell,
        buy=buy,
        kind="completed_sale" if kinds == {"completed_sale"} else "listing",
        # Volume adds across venues: liquidity is the total market, not one pool.
        sale_count=sum(counts) if counts else None,
    )


def _choose(
    cfg: Config,
    group: pd.DataFrame,
    venues: tuple[str, ...],
    output_rule: str,
    rates: dict[str, float] | None = None,
) -> VenueChoice | None:
    return choose_venues(venue_quotes(cfg, group, venues, rates), output_rule)


def currency_rates(con: duckdb.DuckDBPyConnection, as_of: date) -> dict[str, float]:
    """USD per unit of each currency, the latest rate on or before `as_of`.

    Only used to round a venue's fee in its own currency. A missing rate
    falls back to 1.0 in the caller, which rounds in USD instead.
    """
    rows = con.execute(
        """
        SELECT currency, usd_per_unit FROM fx_rates
        WHERE rate_date <= ?
        QUALIFY ROW_NUMBER() OVER (PARTITION BY currency ORDER BY rate_date DESC) = 1
        """,
        [as_of],
    ).fetchall()
    return {"USD": 1.0, **{currency: float(rate) for currency, rate in rows}}


def build_fair_value(
    cfg: Config,
    con: duckdb.DuckDBPyConnection,
    as_of: date | None = None,
) -> FairValueReport:
    """Rebuild fair_value for one as-of date. Replaces that date's rows."""
    target = as_of or utcnow().date()
    settings = cfg.fair_value
    lookback = int(settings.get("lookback_days", 30))
    min_sales = int(settings.get("min_sale_count", 5))
    allow_listing = bool(settings.get("allow_listing_fallback", True))
    output_rule = str(settings.get("output_rule", "lower_net"))

    report = FairValueReport(as_of=target)
    report.names_in_universe = int(scalar(con, "SELECT COUNT(*) FROM pricing_universe"))
    if report.names_in_universe == 0:
        report.warnings.append(
            "pricing universe is empty; run `cs2skins build-universe` first"
        )
        return report

    observations = _pick_window(load_observations(con, target, lookback))
    if observations.empty:
        report.warnings.append(
            f"no price observations in the {lookback} days before {target}; "
            "run `cs2skins snapshot-prices` first"
        )
        return report

    wide = _wide(observations)
    report.names_with_observations = wide["market_hash_name"].nunique()
    report.missing_usd = int(wide["n_missing_usd"].sum())
    if report.missing_usd:
        report.warnings.append(
            f"{report.missing_usd} observations had no FX rate and so no USD price; "
            "run `cs2skins fetch-fx` and rebuild"
        )

    # Per (name, venue): the best price and what kind it is.
    best = wide.apply(_best_price, axis=1, result_type="expand")
    wide["best_price_usd"] = best[0]
    wide["best_kind"] = best[1]
    wide["dispersion"] = wide.apply(_dispersion, axis=1)
    wide = wide[wide["best_price_usd"].notna()]
    if wide.empty:
        report.warnings.append("no observation had a usable USD price")
        return report

    executable_venues = set(cfg.executable_venues())
    reference_venues = set(cfg.reference_venues())
    rates = currency_rates(con, target)

    # Step 2: the tier-deciding reference price. Median across executable
    # venues' completed sales, so no single venue decides the tier.
    sales = wide[
        wide["venue"].isin(executable_venues) & (wide["best_kind"] == "completed_sale")
    ]
    reference = sales.groupby("market_hash_name")["best_price_usd"].median()
    fallback = (
        wide[wide["venue"].isin(executable_venues)]
        .groupby("market_hash_name")["best_price_usd"]
        .median()
    )
    reference = reference.reindex(fallback.index).fillna(fallback)

    by_name = {
        name: group.set_index("venue")
        for name, group in wide.groupby("market_hash_name")
    }
    universe = con.execute(
        "SELECT market_hash_name, phase_ambiguous FROM pricing_universe"
    ).fetch_df().set_index("market_hash_name")["phase_ambiguous"].to_dict()

    rows: list[dict] = []
    for name, reference_price in reference.items():
        if pd.isna(reference_price):
            continue
        group = by_name[name]
        tier = cfg.tier_for(float(reference_price))
        notes: list[str] = []

        sell_side = _choose(cfg, group, tier.sell_venues, output_rule, rates)
        buy_side = _choose(cfg, group, tier.buy_venues, output_rule, rates)

        # A tier whose venues are all missing still deserves a row: fall back to
        # any executable venue and say so in the notes.
        if sell_side is None:
            sell_side = _choose(
                cfg, group, tuple(sorted(executable_venues)), output_rule, rates
            )
            if sell_side is not None:
                notes.append(
                    f"tier {tier.name} prefers {list(tier.sell_venues)}; "
                    f"fell back to {sell_side.sell.venue}"
                )
        if sell_side is None:
            continue
        if buy_side is None:
            buy_side = sell_side
        sell, buy = sell_side.sell, buy_side.buy

        used_listing = "listing" in {sell.kind, buy.kind}
        if used_listing and not allow_listing:
            continue

        cross_venue, cross_price = _best_reference(group, tier.cross_check)
        cross_spread = (
            None
            if not cross_price or not sell.gross
            else sell.gross / float(cross_price) - 1.0
        )

        sale_count = sell_side.sale_count
        thin = sale_count is None or sale_count < min_sales
        ambiguous = bool(universe.get(name, False))

        if used_listing or sale_count is None:
            confidence = CONFIDENCE_LOW
        elif thin or ambiguous:
            confidence = CONFIDENCE_MEDIUM
        else:
            confidence = CONFIDENCE_HIGH

        if ambiguous:
            notes.append(
                "market_hash_name covers several Doppler phases; this price is a "
                "blend and must not be used as a variant price"
            )
        if sell_side.compared > 1:
            report.two_venue += 1

        rows.append(
            {
                "as_of": target,
                "market_hash_name": name,
                "tier": tier.name,
                "reference_price_usd": float(reference_price),
                "buy_venue": buy.venue,
                "buy_price_usd": buy.buy,
                "buy_kind": buy.kind,
                "sell_venue": sell.venue,
                "sell_gross_usd": sell.gross,
                "sell_net_usd": sell.net,
                "sell_kind": sell.kind,
                "seller_fee": 1.0 - sell.net / sell.gross if sell.gross else 0.0,
                "sell_low_usd": sell.low,
                "venues_compared": sell_side.compared,
                "lowest_ask_usd": _lowest_ask(group, executable_venues),
                "steam_median_usd": _venue_median(group, "steam"),
                "csfloat_median_usd": _venue_median(group, "csfloat"),
                "skinport_median_usd": _venue_median(group, "skinport"),
                "sale_count": sale_count,
                "sell_sale_count": sell.sale_count,
                "price_dispersion": sell.dispersion,
                "n_venues": int(len(group)),
                "cross_check_usd": cross_price,
                "cross_check_venue": cross_venue,
                "cross_check_spread": cross_spread,
                "phase_ambiguous": ambiguous,
                "used_listing": used_listing,
                "thin_volume": thin,
                "fee_confirmed": sell.fee_confirmed and buy.fee_confirmed,
                "confidence": confidence,
                "notes": "; ".join(notes) or None,
            }
        )

    if not rows:
        report.warnings.append("no name produced a fair value")
        return report

    frame = pd.DataFrame(rows)
    _write_fair_value(con, frame, target)

    report.rows_written = len(frame)
    report.by_tier = frame["tier"].value_counts().to_dict()
    report.by_confidence = frame["confidence"].value_counts().to_dict()
    report.listing_fallback = int(frame["used_listing"].sum())
    report.thin_volume = int(frame["thin_volume"].sum())
    report.phase_ambiguous = int(frame["phase_ambiguous"].sum())

    if not frame["fee_confirmed"].any():
        report.warnings.append(
            "every fee used is still unconfirmed (config/fees.yaml marks them "
            "confirmed: false); treat net values as provisional"
        )
    pending = sorted(v for v in reference_venues if v != "steam")
    if pending and not frame["cross_check_usd"].notna().any():
        report.warnings.append(
            f"no reference-venue price available for cross-checks ({pending} have no client yet)"
        )
    return report


def _best_reference(
    group: pd.DataFrame, cross_check: tuple[str, ...]
) -> tuple[str | None, float | None]:
    """The first cross-check venue with a price. Never enters the value."""
    for venue in cross_check:
        if venue in group.index:
            price = group.loc[venue, "best_price_usd"]
            if price is not None and not pd.isna(price):
                return venue, float(price)
    return None, None


def _lowest_ask(group: pd.DataFrame, executable_venues: set[str]) -> float | None:
    """Cheapest current listing on any executable venue, as a cross-check."""
    if "listing_lowest_ask" not in group.columns:
        return None
    series = group.loc[group.index.isin(executable_venues), "listing_lowest_ask"].dropna()
    return None if series.empty else float(series.min())


def _venue_median(group: pd.DataFrame, venue: str) -> float | None:
    if venue not in group.index:
        return None
    for column in ("sale_median", "listing_median", "best_price_usd"):
        if column in group.columns:
            value = group.loc[venue, column]
            if value is not None and not pd.isna(value):
                return float(value)
    return None


FAIR_VALUE_COLUMNS = (
    "as_of", "market_hash_name", "tier", "reference_price_usd",
    "buy_venue", "buy_price_usd", "buy_kind",
    "sell_venue", "sell_gross_usd", "sell_net_usd", "sell_kind", "seller_fee",
    "sell_low_usd", "venues_compared", "sell_sale_count",
    "lowest_ask_usd", "steam_median_usd", "csfloat_median_usd",
    "skinport_median_usd",
    "sale_count", "price_dispersion", "n_venues",
    "cross_check_usd", "cross_check_venue", "cross_check_spread",
    "phase_ambiguous", "used_listing", "thin_volume", "fee_confirmed",
    "confidence", "notes",
)


def _write_fair_value(
    con: duckdb.DuckDBPyConnection, frame: pd.DataFrame, as_of: date
) -> None:
    """Replace this as-of date's rows. Earlier dates are left alone."""
    for column in FAIR_VALUE_COLUMNS:
        if column not in frame.columns:
            frame[column] = None
    frame = frame[list(FAIR_VALUE_COLUMNS)].replace({np.nan: None})
    con.execute("DELETE FROM fair_value WHERE as_of = ?", [as_of])
    con.register("_fv_staging", frame)
    con.execute(
        f"INSERT INTO fair_value ({', '.join(FAIR_VALUE_COLUMNS)}) "
        f"SELECT {', '.join(FAIR_VALUE_COLUMNS)} FROM _fv_staging"
    )
    con.unregister("_fv_staging")


def export_analysis_tables(
    cfg: Config, con: duckdb.DuckDBPyConnection
) -> list[tuple[str, int]]:
    """Dump the analysis-ready tables to parquet for notebooks.

    Parquet rather than CSV: it keeps dtypes, so a float does not come back as
    a string and a NULL does not come back as the text "None".
    """
    cfg.export_dir.mkdir(parents=True, exist_ok=True)
    targets = [
        "fair_value",
        "pricing_universe",
        "tradeup_pools",
        "tradeup_outcomes",
        "collection_rarity_counts",
        "items",
        "skins",
        "collections",
        "collection_skins",
        "crate_rare_pool",
        "events",
        "contract_evaluations",
        "contract_inputs",
        "contract_outcomes",
        "v_contract_outcomes",
        "v_price_coverage",
    ]
    written: list[tuple[str, int]] = []
    for name in targets:
        count = int(scalar(con, f'SELECT COUNT(*) FROM "{name}"'))
        path = cfg.export_dir / f"{name}.parquet"
        con.execute(
            f"COPY (SELECT * FROM \"{name}\") TO '{path.as_posix()}' (FORMAT PARQUET)"
        )
        written.append((name, count))
    return written
