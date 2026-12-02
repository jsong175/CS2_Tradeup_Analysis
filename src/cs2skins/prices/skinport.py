"""Skinport client. EUR, and the cheapest source of completed sales by far.

Two bulk endpoints, each returning the whole catalogue in ONE request:

  /v1/sales/history   completed sales aggregated over 24h, 7d, 30d and 90d,
                      with min, max, avg, median and volume for each window.
                      This is the completed-sales source SCOPE.md asks for.
  /v1/items           listing-derived: min, max, mean and median of CURRENT
                      listings plus quantity. Listings, not sales, and flagged
                      as such so the fair-value rule can prefer sales.

Verified 2026-11-08: both returned about 37,000 rows in a single response, and
both reject any client that does not advertise Brotli (HTTP 406). The documented
limit is 8 requests per 5 minutes with responses cached for 5 minutes, so a full
pass is two requests and the rate limiter is set to 1/min.
"""

from __future__ import annotations

import logging
from typing import Any

import duckdb

from ..config import Config
from ..http import archive_payload, build_client, read_payload, utcnow
from ..ingest import record_ingest
from .base import Kind, PriceObservation, SnapshotResult, Stat, write_observations

VENUE = "skinport"

log = logging.getLogger("cs2skins.prices.skinport")

# Which sales windows to keep. 30d matches the fair-value lookback in fees.yaml;
# the others give Phase 2 something to measure drift against.
WINDOWS: dict[str, int] = {
    "last_24_hours": 1,
    "last_7_days": 7,
    "last_30_days": 30,
    "last_90_days": 90,
}

# Stats to keep per window. min and max are kept because their spread is the
# dispersion measure the EV needs, and SCOPE.md asks for dispersion next to
# every price rather than a bare point estimate.
SALE_STATS: dict[str, Stat] = {
    "median": Stat.MEDIAN,
    "avg": Stat.MEAN,
    "min": Stat.MIN,
    "max": Stat.MAX,
}


def parse_sales_history(
    payload: list[dict[str, Any]],
    observed_at: Any,
    wanted: set[str] | None = None,
) -> list[PriceObservation]:
    """Turn the bulk sales-history payload into completed-sale observations."""
    observations: list[PriceObservation] = []
    for row in payload:
        name = row.get("market_hash_name")
        if not name or (wanted is not None and name not in wanted):
            continue
        currency = row.get("currency") or "EUR"
        for window_key, window_days in WINDOWS.items():
            window = row.get(window_key) or {}
            volume = window.get("volume")
            if not volume:
                continue  # no sales in this window is not a price
            for field, stat in SALE_STATS.items():
                price = window.get(field)
                if price is None:
                    continue
                observations.append(
                    PriceObservation(
                        market_hash_name=name,
                        venue=VENUE,
                        observed_at=observed_at,
                        kind=Kind.COMPLETED_SALE,
                        stat=stat,
                        price_native=float(price),
                        currency=currency,
                        sale_count=int(volume),
                        window_days=window_days,
                    )
                )
    return observations


def parse_items(
    payload: list[dict[str, Any]],
    observed_at: Any,
    wanted: set[str] | None = None,
) -> list[PriceObservation]:
    """Turn the bulk items payload into listing observations.

    These are current asks, so they are only a fallback: a listing can be stale
    or a manipulation, and the last few sales are the real price.
    """
    observations: list[PriceObservation] = []
    for row in payload:
        name = row.get("market_hash_name")
        if not name or (wanted is not None and name not in wanted):
            continue
        currency = row.get("currency") or "EUR"
        quantity = row.get("quantity") or 0
        if not quantity:
            continue  # nothing listed means no ask
        for field, stat in (
            ("min_price", Stat.LOWEST_ASK),
            ("median_price", Stat.MEDIAN),
            ("mean_price", Stat.MEAN),
            ("max_price", Stat.MAX),
        ):
            price = row.get(field)
            if price is None:
                continue
            observations.append(
                PriceObservation(
                    market_hash_name=name,
                    venue=VENUE,
                    observed_at=observed_at,
                    kind=Kind.LISTING,
                    stat=stat,
                    price_native=float(price),
                    currency=currency,
                    quantity_listed=int(quantity),
                    window_days=None,
                )
            )
    return observations


def snapshot(
    cfg: Config,
    con: duckdb.DuckDBPyConnection,
    names: list[str],
    *,
    fx: Any = None,
    include_listings: bool = True,
    offline: bool = False,
) -> SnapshotResult:
    """One full Skinport pass: two bulk requests, filtered to `names`."""
    result = SnapshotResult(venue=VENUE, names_requested=len(names))
    venue_cfg = cfg.venue_settings(VENUE)
    if not venue_cfg.get("enabled", True):
        result.skipped = True
        result.skip_reason = "disabled in config"
        return result

    wanted = set(names) or None
    client = None if offline else build_client(cfg, VENUE)
    endpoints = venue_cfg["endpoints"]
    currency = venue_cfg.get("currency", "EUR")

    jobs = [("sales_history", parse_sales_history)]
    if include_listings:
        jobs.append(("items", parse_items))

    returned: set[str] = set()
    for which, parser in jobs:
        source = f"skinport_{which}"
        params = {"app_id": 730, "currency": currency}
        if which == "items":
            params["tradable"] = 0
        try:
            if offline:
                archives = sorted((cfg.raw_dir / source).rglob("*.json.gz"))
                if not archives:
                    result.errors.append(f"{source}: no archived payload")
                    continue
                payload = read_payload(archives[-1])
                observed_at = _archive_timestamp(archives[-1])
                ingest_id = None
            else:
                resp = client.get_json(endpoints[which], params=params)
                path = archive_payload(
                    cfg.raw_dir, source, resp.requested_at, resp.content
                )
                ingest_id = record_ingest(
                    con,
                    source=source,
                    url=resp.url,
                    requested_at=resp.requested_at,
                    http_status=resp.status,
                    payload_path=path,
                    payload_bytes=len(resp.content),
                    row_count=len(resp.json_data) if isinstance(resp.json_data, list) else None,
                    ok=True,
                )
                payload = resp.json_data
                observed_at = resp.requested_at
        except Exception as exc:  # noqa: BLE001 - one venue failing must not stop the pass
            result.errors.append(f"{source}: {type(exc).__name__}: {exc}")
            if not offline:
                record_ingest(
                    con,
                    source=source,
                    url=endpoints[which],
                    requested_at=utcnow(),
                    http_status=None,
                    payload_path=None,
                    payload_bytes=None,
                    row_count=None,
                    ok=False,
                    error=str(exc)[:2000],
                )
            continue

        observations = parser(payload, observed_at, wanted)
        returned.update(o.market_hash_name for o in observations)
        result.observations += len(observations)
        log.info(
            "skinport: %s -> %d rows in payload, %d observations for %d wanted names; writing",
            which,
            len(payload) if isinstance(payload, list) else 0,
            len(observations),
            len(wanted) if wanted else 0,
        )
        inserted = write_observations(
            cfg, con, observations, ingest_id=ingest_id, fx=fx
        )
        result.inserted += inserted
        log.info("skinport: %s -> %d new observations written", which, inserted)

    result.names_returned = len(returned)
    return result


def _archive_timestamp(path: Any) -> Any:
    """Recover the observation time from an archived filename."""
    from datetime import datetime

    stem = str(path).rsplit("_", 1)[-1].split(".")[0]
    try:
        return datetime.strptime(stem, "%Y%m%dT%H%M%S")
    except ValueError:
        from ..http import utcnow

        return utcnow()
