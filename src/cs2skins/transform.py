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
  3. Apply the tier's venue preference from config/fees.yaml to pick a sell
     venue and a buy venue, in the order the config lists them.
  4. Value an output at the sell venue's price net of its seller fee, and an
     input at the buy venue's price plus its buyer fee. Those are two different
     numbers for the same skin, and the gap is what kills marginal contracts.

     The buy price uses the completed-sale median, not the lowest ask, even
     though the ask is literally what a buyer clicks. SCOPE.md rule 1 says the
     cheapest ask is often stale or a manipulation and the last few sales are
     the price, and it would be too flattering to cost inputs at a stale ask
     while valuing outputs at a real sale. The lowest ask is stored alongside in
     `lowest_ask_usd` so Phase 2 can measure the gap rather than assume it.
  5. Carry sale_count and a dispersion measure next to every price, plus the
     best reference-venue (Buff163-style) price as a cross-check that never
     enters the value itself.
  6. Flag everything that makes the number less trustworthy rather than
     dropping the row: thin volume, listing fallback, phase ambiguity, and
     whether the fee used was confirmed against the venue's own page.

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
            f"listing fallback {self.listing_fallback}, thin volume {self.thin_volume}"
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
    median = row.get("sale_median")
    low, high = row.get("sale_min"), row.get("sale_max")
    if not median or median <= 0 or pd.isna(low) or pd.isna(high):
        return None
    return float(high - low) / float(median)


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

    report = FairValueReport(as_of=target)
    report.names_in_universe = int(
        scalar(con, "SELECT COUNT(*) FROM pricing_universe")
    )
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

        sell_venue, sell_gross, sell_kind = _choose(group, tier.sell_venues)
        buy_venue, buy_gross, buy_kind = _choose(group, tier.buy_venues)

        # A tier whose venues are all missing still deserves a row: fall back to
        # any executable venue and say so in the notes.
        notes: list[str] = []
        if sell_venue is None:
            sell_venue, sell_gross, sell_kind = _choose(
                group, tuple(sorted(executable_venues))
            )
            if sell_venue:
                notes.append(
                    f"tier {tier.name} prefers {list(tier.sell_venues)}; "
                    f"fell back to {sell_venue}"
                )
        if buy_venue is None:
            buy_venue, buy_gross, buy_kind = sell_venue, sell_gross, sell_kind

        if sell_venue is None:
            continue

        used_listing = "listing" in {sell_kind, buy_kind}
        if used_listing and not allow_listing:
            continue

        sell_fees = cfg.fees(sell_venue)
        buy_fees = cfg.fees(buy_venue)

        sell_row = group.loc[sell_venue]
        sale_count = sell_row.get("sale_count")
        sale_count = None if pd.isna(sale_count) else int(sale_count)
        dispersion = sell_row.get("dispersion")
        dispersion = None if pd.isna(dispersion) else float(dispersion)

        cross_venue, cross_price = _best_reference(group, tier.cross_check)
        cross_spread = (
            None
            if not cross_price or not sell_gross
            else float(sell_gross) / float(cross_price) - 1.0
        )

        thin = sale_count is None or sale_count < min_sales
        ambiguous = bool(universe.get(name, False))
        fee_confirmed = sell_fees.confirmed and buy_fees.confirmed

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
        if sell_fees.listing_cap_usd and sell_gross > sell_fees.listing_cap_usd:
            notes.append(
                f"price exceeds the {sell_venue} listing cap "
                f"(${sell_fees.listing_cap_usd:,.0f})"
            )

        rows.append(
            {
                "as_of": target,
                "market_hash_name": name,
                "tier": tier.name,
                "reference_price_usd": float(reference_price),
                "buy_venue": buy_venue,
                "buy_price_usd": buy_fees.gross_buy(float(buy_gross)),
                "buy_kind": buy_kind,
                "sell_venue": sell_venue,
                "sell_gross_usd": float(sell_gross),
                "sell_net_usd": sell_fees.net_sell(float(sell_gross)),
                "sell_kind": sell_kind,
                "seller_fee": sell_fees.seller_fee,
                "lowest_ask_usd": _scalar(group, "listing_lowest_ask"),
                "steam_median_usd": _venue_median(group, "steam"),
                "csfloat_median_usd": _venue_median(group, "csfloat"),
                "skinport_median_usd": _venue_median(group, "skinport"),
                "sale_count": sale_count,
                "price_dispersion": dispersion,
                "n_venues": int(len(group)),
                "cross_check_usd": cross_price,
                "cross_check_venue": cross_venue,
                "cross_check_spread": cross_spread,
                "phase_ambiguous": ambiguous,
                "used_listing": used_listing,
                "thin_volume": thin,
                "fee_confirmed": fee_confirmed,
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
    if reference_venues and not frame["cross_check_usd"].notna().any():
        report.warnings.append(
            f"no reference-venue price available for cross-checks "
            f"({sorted(reference_venues)} have no client yet)"
        )
    return report


def _choose(
    group: pd.DataFrame, preference: tuple[str, ...]
) -> tuple[str | None, float | None, str]:
    """First venue in `preference` that has a usable price for this name."""
    for venue in preference:
        if venue in group.index:
            price = group.loc[venue, "best_price_usd"]
            if price is not None and not pd.isna(price):
                return venue, float(price), str(group.loc[venue, "best_kind"])
    return None, None, ""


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


def _scalar(group: pd.DataFrame, column: str) -> float | None:
    if column not in group.columns:
        return None
    series = group[column].dropna()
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
