"""CSFloat client. USD, float-aware, and the only variant-level sales source.

CSFloat matters for two reasons SCOPE.md leans on: its sales carry the float, so
it can price a specific wear rather than a name, and it is where a US trader
actually exits above the cheap tier. It is the executable reference for the
high tier and half of the mid-tier blend.

Verified 2026-11-10 with a key:

  * /v1/history/{market_hash_name}/sales returns the 40 most recent sales for
    the name: price in integer cents, sold_at, the item's float_value and
    paint_seed, and a `reference` block with CSFloat's own base_price (a float-
    and sticker-neutral estimate for the generic item) and predicted_price.
  * The key allows 500 requests per 24 hours (x-ratelimit-limit /
    x-ratelimit-remaining / x-ratelimit-reset headers).
  * 40 sales is under a day of trading for a liquid item and almost two months
    for a cheap, slow one, so the parser applies the fair-value lookback window
    to sold_at rather than trusting the count.

One request per name against a 500/day quota means a full pass over the 8,111
name universe would take 16 days, so this client does not try. `queue()` picks
the names where CSFloat changes the answer: every high-tier name daily (it is
their only executable reference), then the evaluator's top-up queue (the
inputs and outcomes of the best-ranked contracts, whatever their tier, so the
cheaper-venue rule has two venues where it decides the ranking), then a
rotating sample of mid-tier names so the Skinport-vs-CSFloat diagnostic covers
the mid tier in a few weeks. Outside the top-up queue, cheap-tier names are
never requested. A per-run cap keeps four runs a day under the quota, and the
pass stops early if the remaining-quota header gets low.

Without CSFLOAT_API_KEY in .env the client skips cleanly and Skinport carries
every tier, which shows up as lower confidence rather than as a failure.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from statistics import mean, median
from typing import Any

import duckdb

from ..config import Config
from ..http import HttpError, RateLimitedError, build_client, utcnow
from ..ingest import record_ingest
from .base import Kind, PriceObservation, SnapshotResult, Stat, write_observations

VENUE = "csfloat"

log = logging.getLogger("cs2skins.prices.csfloat")

# CSFloat quotes integer cents.
CENTS = 100.0

# Consecutive hard failures before the pass stops. One request per name, so a
# string of these means the endpoint or the key is wrong, not one bad item.
FAILURE_THRESHOLD = 10

# The x-ratelimit-remaining header is not one counter: consecutive responses on
# 2026-11-10 read 467, 477, 444, 69, 476, 257, 216, 499, so it is evidently
# tracked per backend node. One low reading means nothing; this many in a row
# means the quota really is nearly spent.
LOW_QUOTA_READINGS = 3


def _api_key() -> str | None:
    return Config.secret("CSFLOAT_API_KEY")


def _parse_time(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)


def parse_sales(
    payload: Any,
    market_hash_name: str,
    observed_at: datetime,
    lookback_days: int = 30,
) -> list[PriceObservation]:
    """Turn a per-item sales response into observations.

    Only sales inside the lookback window count. The response is the 40 most
    recent sales regardless of age, which for a slow item reaches back months,
    and a median over two months is not a 30-day price.

    Emits the median, mean, min and max of the windowed sale prices as
    completed-sale observations (the fair-value rule reads the median; min and
    max give it a dispersion), plus CSFloat's own base_price as a
    REFERENCE_MODEL observation that is stored for comparison and never valued.

    Per-sale floats are not kept here. Phase 1 wants float-conditioned pricing
    and will need a per-sale table; this is the aggregate the fair-value rule
    needs today.
    """
    sales = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(sales, list):
        return []

    cutoff = observed_at - timedelta(days=lookback_days)
    prices: list[float] = []
    base_price: float | None = None
    for sale in sales:
        if not isinstance(sale, dict):
            continue
        # The reference block is CSFloat's current estimate, the same on every
        # sale in the response, so take it before the window filter: an item
        # with no recent sales still has a current base_price.
        reference = sale.get("reference") or {}
        if base_price is None and reference.get("base_price") is not None:
            try:
                base_price = float(reference["base_price"]) / CENTS
            except (TypeError, ValueError):
                base_price = None

        cents = sale.get("price") or sale.get("total_price")
        if cents is None:
            continue
        sold_at = _parse_time(sale.get("sold_at") or sale.get("created_at"))
        if sold_at is not None and sold_at < cutoff:
            continue
        try:
            prices.append(float(cents) / CENTS)
        except (TypeError, ValueError):
            continue

    observations: list[PriceObservation] = []
    if prices:
        common = {
            "market_hash_name": market_hash_name,
            "venue": VENUE,
            "observed_at": observed_at,
            "kind": Kind.COMPLETED_SALE,
            "currency": "USD",
            "sale_count": len(prices),
            "window_days": lookback_days,
        }
        observations.extend(
            [
                PriceObservation(stat=Stat.MEDIAN, price_native=float(median(prices)), **common),
                PriceObservation(stat=Stat.MEAN, price_native=float(mean(prices)), **common),
                PriceObservation(stat=Stat.MIN, price_native=min(prices), **common),
                PriceObservation(stat=Stat.MAX, price_native=max(prices), **common),
            ]
        )
    if base_price is not None:
        observations.append(
            PriceObservation(
                market_hash_name=market_hash_name,
                venue=VENUE,
                observed_at=observed_at,
                kind=Kind.REFERENCE_MODEL,
                stat=Stat.MEDIAN,
                price_native=base_price,
                currency="USD",
                window_days=None,
            )
        )
    return observations


QUEUE_SQL = """
WITH latest AS (
    SELECT market_hash_name, MAX(as_of) AS as_of FROM fair_value GROUP BY market_hash_name
),
tiers AS (
    SELECT fv.market_hash_name, fv.tier, fv.reference_price_usd
    FROM fair_value fv JOIN latest USING (market_hash_name, as_of)
),
last_seen AS (
    SELECT market_hash_name, MAX(observed_at) AS seen_at
    FROM price_observations WHERE venue = 'csfloat'
    GROUP BY market_hash_name
)
SELECT pu.market_hash_name, t.tier, t.reference_price_usd, ls.seen_at, q.best_rank
FROM pricing_universe pu
LEFT JOIN tiers t USING (market_hash_name)
LEFT JOIN last_seen ls USING (market_hash_name)
LEFT JOIN csfloat_topup_queue q USING (market_hash_name)
"""


def queue(
    cfg: Config, con: duckdb.DuckDBPyConnection, names: list[str]
) -> tuple[list[str], str]:
    """The names worth a CSFloat request this run, in priority order.

    1. High-tier names without a CSFloat observation newer than
       high_tier_freshness_hours: all of them, most expensive first, because
       CSFloat is their only executable reference.
    2. Then the evaluator's top-up queue: names in the best-ranked contracts
       without a CSFloat observation newer than the top-up freshness window,
       best contract first. This is the only way a cheap-tier name is ever
       requested, and it is bounded by the number of top contracts queued.
    3. Then mid-tier names without one newer than sample_freshness_hours,
       least recently seen first (never seen first of all), as a rotating
       sample for the cross-venue diagnostic.

    Cut to max_requests_per_run. Tiers come from the latest fair value, so the
    first run after a fresh install (no fair value yet) requests nothing and
    says so; Skinport builds the tiers and the next run proceeds.
    """
    venue_cfg = cfg.venue_settings(VENUE)
    cap = int(venue_cfg.get("max_requests_per_run", 120))
    high_fresh = timedelta(hours=float(venue_cfg.get("high_tier_freshness_hours", 20)))
    sample_tier = str(venue_cfg.get("sample_tier", "mid"))
    sample_fresh = timedelta(hours=float(venue_cfg.get("sample_freshness_hours", 504)))
    topup_fresh = timedelta(
        hours=float(cfg.evaluate.get("csfloat_topup", {}).get("freshness_hours", 72))
    )
    now = utcnow()
    wanted = set(names)

    rows = [r for r in con.execute(QUEUE_SQL).fetchall() if r[0] in wanted]
    untiered = sum(1 for r in rows if r[1] is None)

    high = [
        (name, ref) for name, tier, ref, seen, _ in rows
        if tier == "high" and (seen is None or now - seen > high_fresh)
    ]
    high.sort(key=lambda r: (-(r[1] or 0), r[0]))
    taken = {name for name, _ in high}

    topup = [
        (name, rank) for name, tier, ref, seen, rank in rows
        if rank is not None and name not in taken
        and (seen is None or now - seen > topup_fresh)
    ]
    topup.sort(key=lambda r: (r[1], r[0]))
    taken |= {name for name, _ in topup}

    sample = [
        (name, seen) for name, tier, ref, seen, _ in rows
        if tier == sample_tier and name not in taken
        and (seen is None or now - seen > sample_fresh)
    ]
    sample.sort(key=lambda r: (r[1] is not None, r[1] or datetime.min, r[0]))

    chosen = [name for name, _ in high][:cap]
    n_high = len(chosen)
    chosen += [name for name, _ in topup][: max(cap - len(chosen), 0)]
    n_topup = len(chosen) - n_high
    chosen += [name for name, _ in sample][: max(cap - len(chosen), 0)]
    n_sample = len(chosen) - n_high - n_topup

    total_high = sum(1 for r in rows if r[1] == "high")
    total_sample = sum(1 for r in rows if r[1] == sample_tier)
    summary = (
        f"csfloat queue: {len(chosen)} names this run (cap {cap}): "
        f"{n_high} high-tier due of {len(high)} due / {total_high} total, "
        f"{n_topup} contract top-up of {len(topup)} due, "
        f"{n_sample} {sample_tier}-tier sample of {len(sample)} due / {total_sample} total"
    )
    if untiered and not rows[0][1] and len(rows) == untiered:
        summary += "; no fair value yet, so no tiers: run build-fair-value first"
    return chosen, summary


def snapshot(
    cfg: Config,
    con: duckdb.DuckDBPyConnection,
    names: list[str],
    *,
    fx: Any = None,
    limit: int | None = None,
) -> SnapshotResult:
    """Fetch sales history for `names`, one request each, within the quota.

    `names` is normally the output of queue(). Stops early when the venue's
    remaining-quota header falls below quota_reserve, so a run never spends
    the last few requests of the day.
    """
    venue_cfg = cfg.venue_settings(VENUE)
    todo = names[:limit] if limit else names
    result = SnapshotResult(venue=VENUE, names_requested=len(todo))

    if not venue_cfg.get("enabled", True):
        result.skipped = True
        result.skip_reason = "disabled in config"
        return result
    key = _api_key()
    if not key:
        result.skipped = True
        result.skip_reason = "CSFLOAT_API_KEY is not set in .env"
        return result
    if not todo:
        result.skipped = True
        result.skip_reason = "nothing queued"
        return result

    reserve = int(venue_cfg.get("quota_reserve", 20))
    lookback = int(venue_cfg.get("lookback_days", 30))
    client = build_client(cfg, VENUE, extra_headers={"Authorization": key})
    template = venue_cfg["endpoints"]["sales"]

    ingest_id = record_ingest(
        con,
        source="csfloat_sales",
        url=template,
        requested_at=utcnow(),
        http_status=None,
        payload_path=None,
        payload_bytes=None,
        row_count=None,
        ok=True,
        notes=f"pass over {len(todo)} queued names",
    )
    log.info("csfloat: starting pass over %d names", len(todo))

    consecutive_failures = 0
    low_readings = 0
    batch: list[PriceObservation] = []
    remaining: int | None = None

    def flush() -> None:
        if batch:
            result.inserted += write_observations(cfg, con, batch, ingest_id=ingest_id, fx=fx)
            result.observations += len(batch)
            batch.clear()

    for index, name in enumerate(todo, start=1):
        url = (
            template.format(market_hash_name=name)
            if "{market_hash_name}" in template
            else template
        )
        params = {} if "{market_hash_name}" in template else {"market_hash_name": name}
        try:
            resp = client.get_json(url, params=params, allow_empty=True)
        except (RateLimitedError, HttpError) as exc:
            consecutive_failures += 1
            result.errors.append(f"{name}: {type(exc).__name__}: {exc}")
            log.warning(
                "csfloat: [%d/%d] %s failed (%d consecutive): %s",
                index, len(todo), name, consecutive_failures, exc,
            )
            if consecutive_failures >= FAILURE_THRESHOLD:
                result.skip_reason = (
                    f"stopped after {consecutive_failures} consecutive failures; "
                    "check the sales endpoint path in config/settings.yaml and the key"
                )
                log.error("csfloat: %s", result.skip_reason)
                break
            continue

        consecutive_failures = 0
        observations = parse_sales(resp.json_data, name, resp.requested_at, lookback)
        remaining = resp.header_int("x-ratelimit-remaining")
        log.info(
            "csfloat: [%d/%d] %s -> %d observations%s",
            index, len(todo), name, len(observations),
            f" (quota remaining {remaining})" if remaining is not None else "",
        )
        if observations:
            result.names_returned += 1
            batch.extend(observations)
        if len(batch) >= 50:
            flush()

        low_readings = low_readings + 1 if remaining is not None and remaining <= reserve else 0
        if low_readings >= LOW_QUOTA_READINGS and index < len(todo):
            result.skip_reason = (
                f"stopped at name {index}/{len(todo)}: the last {low_readings} responses "
                f"reported at most {remaining} requests left in the daily quota, reserve "
                f"is {reserve}. The rest carry over."
            )
            log.warning("csfloat: %s", result.skip_reason)
            break

    flush()
    log.info(
        "csfloat: pass done; %d/%d names had data, %d observations, %d errors%s",
        result.names_returned, len(todo), result.observations, len(result.errors),
        f", quota remaining {remaining}" if remaining is not None else "",
    )
    con.execute(
        "UPDATE raw_ingest SET row_count = ?, ok = ?, error = ? WHERE ingest_id = ?",
        [
            result.observations,
            result.names_returned > 0,
            ("; ".join(result.errors[:5])[:2000] or None),
            ingest_id,
        ],
    )
    return result


def probe(cfg: Config) -> tuple[bool, str]:
    """Check whether the key works, without starting a pass."""
    key = _api_key()
    if not key:
        return False, "CSFLOAT_API_KEY is not set in .env"
    client = build_client(cfg, VENUE, extra_headers={"Authorization": key})
    url = cfg.venue_settings(VENUE)["endpoints"]["listings"]
    try:
        resp = client.get_json(url, params={"limit": 1})
    except (RateLimitedError, HttpError) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    remaining = resp.header_int("x-ratelimit-remaining")
    limit = resp.header_int("x-ratelimit-limit")
    quota = f", quota {remaining}/{limit} remaining today" if remaining is not None else ""
    return True, f"HTTP {resp.status}, key accepted{quota}"
