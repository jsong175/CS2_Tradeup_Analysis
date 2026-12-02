"""The shared price observation model and the write path into DuckDB.

Every venue client, whatever its endpoint shape, emits PriceObservation rows.
That is what makes a cross-venue fair-value rule possible: one schema, with the
native currency and the sale count preserved, and a hard distinction between a
completed sale and a listing.

Per docs/SCOPE.md the pipeline must never:
  * use a lowest listing where a completed sale exists,
  * let a reference-only venue (Buff163) contribute a value to EV,
  * treat a converted USD figure as the observation. The native price and its FX
    rate are both stored, so an FX move never reads as a skin return.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any

import duckdb

from ..config import Config
from ..db import next_ids, scalar


class Kind(str, Enum):
    """What a price actually is. A completed sale is the only real price."""

    COMPLETED_SALE = "completed_sale"
    LISTING = "listing"
    BUY_ORDER = "buy_order"
    # A venue's own model estimate for the generic item (CSFloat's base_price,
    # float- and sticker-neutral). Stored for Phase 2 comparison; the
    # fair-value rule never reads it.
    REFERENCE_MODEL = "reference_model"


class Stat(str, Enum):
    """Which statistic of the underlying distribution the price represents."""

    MEDIAN = "median"
    MEAN = "mean"
    MIN = "min"
    MAX = "max"
    LOWEST_ASK = "lowest_ask"
    HIGHEST_BID = "highest_bid"


@dataclass(frozen=True)
class PriceObservation:
    """One price fact. Append-only; never updated in place."""

    market_hash_name: str
    venue: str
    observed_at: datetime
    kind: Kind
    stat: Stat
    price_native: float | None
    currency: str
    sale_count: int | None = None
    quantity_listed: int | None = None
    window_days: int | None = None

    def as_row(
        self, observation_id: int, executable: bool, fx_rate: float | None, ingest_id: int | None
    ) -> tuple:
        price_usd = (
            None
            if self.price_native is None or fx_rate is None
            else self.price_native * fx_rate
        )
        return (
            observation_id,
            self.market_hash_name,
            self.venue,
            self.observed_at,
            self.kind.value,
            self.stat.value,
            self.window_days,
            self.price_native,
            self.currency,
            price_usd,
            fx_rate,
            self.sale_count,
            self.quantity_listed,
            executable,
            ingest_id,
        )


OBSERVATION_COLUMNS = (
    "observation_id",
    "market_hash_name",
    "venue",
    "observed_at",
    "kind",
    "stat",
    "window_days",
    "price_native",
    "currency",
    "price_usd",
    "fx_rate",
    "sale_count",
    "quantity_listed",
    "executable",
    "ingest_id",
)

# The table's natural key. Deduplicating on it in Python as well as relying on
# the UNIQUE constraint keeps a single batch from conflicting with itself.
NATURAL_KEY = ("market_hash_name", "venue", "observed_at", "kind", "stat", "window_days")


def write_observations(
    cfg: Config,
    con: duckdb.DuckDBPyConnection,
    observations: list[PriceObservation],
    *,
    ingest_id: int | None,
    fx: Any = None,
) -> int:
    """Insert observations, attaching the venue's executable flag and an FX rate.

    `fx` is an FxConverter (or None). Rows whose currency has no rate for that
    date land with price_usd NULL rather than being dropped: the native price is
    still a fact, and the conversion can be backfilled later.

    The table's UNIQUE constraint makes re-running a snapshot idempotent, so a
    retried pass does not double-count.

    Written in bulk. A Skinport pass produces well over a hundred thousand rows,
    and allocating ids one `nextval` call at a time made a two-request pull take
    longer than the whole Steam pass.
    """
    if not observations:
        return 0

    # One round trip for the whole id block.
    ids = next_ids(con, "price_observation_seq", len(observations))

    fee_cache: dict[str, bool] = {}
    rate_cache: dict[tuple[str, Any], float | None] = {}
    rows = []
    for observation_id, obs in zip(ids, observations):
        executable = fee_cache.get(obs.venue)
        if executable is None:
            executable = fee_cache[obs.venue] = cfg.fees(obs.venue).executable

        if obs.currency == "USD":
            rate: float | None = 1.0
        else:
            key = (obs.currency, obs.observed_at.date())
            if key in rate_cache:
                rate = rate_cache[key]
            else:
                rate = rate_cache[key] = (
                    fx.usd_per_unit(obs.currency, key[1]) if fx else None
                )

        rows.append(
            obs.as_row(
                observation_id,
                executable=executable,
                fx_rate=rate,
                ingest_id=ingest_id,
            )
        )

    import pandas as pd

    frame = pd.DataFrame(rows, columns=list(OBSERVATION_COLUMNS))
    frame = frame.drop_duplicates(subset=list(NATURAL_KEY), keep="last")

    before = int(scalar(con, "SELECT COUNT(*) FROM price_observations"))
    con.register("_obs_staging", frame)
    con.execute(
        f"INSERT OR IGNORE INTO price_observations ({', '.join(OBSERVATION_COLUMNS)}) "
        f"SELECT {', '.join(OBSERVATION_COLUMNS)} FROM _obs_staging"
    )
    con.unregister("_obs_staging")
    after = int(scalar(con, "SELECT COUNT(*) FROM price_observations"))
    return after - before


@dataclass
class SnapshotResult:
    """What one venue pass achieved, including what it could not fetch."""

    venue: str
    names_requested: int = 0
    names_returned: int = 0
    observations: int = 0
    inserted: int = 0
    skipped: bool = False
    skip_reason: str = ""
    errors: list[str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.errors is None:
            self.errors = []

    def summary(self) -> str:
        if self.skipped:
            return f"{self.venue}: skipped ({self.skip_reason})"
        text = (
            f"{self.venue}: {self.names_returned}/{self.names_requested} names, "
            f"{self.inserted} new observations"
        )
        if self.errors:
            text += f", {len(self.errors)} errors (first: {self.errors[0][:120]})"
        return text
