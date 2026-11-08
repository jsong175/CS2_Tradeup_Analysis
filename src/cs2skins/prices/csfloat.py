"""CSFloat client. USD, float-aware, and the only variant-level sales source.

CSFloat matters for two reasons SCOPE.md leans on: its sales carry the float, so
it can price a specific wear rather than a name, and it is where a US trader
actually exits above the cheap tier. It is therefore the executable reference
for the mid and high tiers.

Access: every endpoint needs an API key. Verified 2026-11-08 that an unauthenticated
/v1/listings call returns HTTP 403 with "You need to be logged in to search
listings". Without CSFLOAT_API_KEY in .env this client skips cleanly and the
pipeline runs on Skinport and Steam alone, which shows up as lower confidence on
mid and high tier names rather than as a failure.

The sales-history path is the one piece of this module not verified against a
live response, because that needs a key. It is read from config so it can be
corrected without touching code, and a 404 on it is reported as a venue error.
"""

from __future__ import annotations

from typing import Any

import duckdb

from ..config import Config
from ..http import HttpError, RateLimitedError, build_client, utcnow
from ..ingest import record_ingest
from .base import Kind, PriceObservation, SnapshotResult, Stat, write_observations

VENUE = "csfloat"

# CSFloat quotes integer cents.
CENTS = 100.0


def _api_key() -> str | None:
    return Config.secret("CSFLOAT_API_KEY")


def parse_sales(
    payload: Any, market_hash_name: str, observed_at: Any
) -> list[PriceObservation]:
    """Turn a per-item sales response into completed-sale observations.

    The response is a list of individual sales, so this computes the median and
    the min/max spread rather than storing one row per sale: the fair-value
    rule wants a statistic plus a dispersion, and per-sale rows at this volume
    would dominate the table. The float on each sale is not kept here; Phase 1
    needs float-conditioned pricing and will query the raw payload for it.
    """
    sales = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(sales, list) or not sales:
        return []

    prices: list[float] = []
    for sale in sales:
        if not isinstance(sale, dict):
            continue
        cents = sale.get("price") or sale.get("total_price")
        if cents is None:
            continue
        try:
            prices.append(float(cents) / CENTS)
        except (TypeError, ValueError):
            continue

    if not prices:
        return []

    prices.sort()
    middle = len(prices) // 2
    median = (
        prices[middle]
        if len(prices) % 2
        else (prices[middle - 1] + prices[middle]) / 2.0
    )

    common = {
        "market_hash_name": market_hash_name,
        "venue": VENUE,
        "observed_at": observed_at,
        "kind": Kind.COMPLETED_SALE,
        "currency": "USD",
        "sale_count": len(prices),
        "window_days": None,
    }
    return [
        PriceObservation(stat=Stat.MEDIAN, price_native=median, **common),
        PriceObservation(
            stat=Stat.MEAN, price_native=sum(prices) / len(prices), **common
        ),
        PriceObservation(stat=Stat.MIN, price_native=prices[0], **common),
        PriceObservation(stat=Stat.MAX, price_native=prices[-1], **common),
    ]


def snapshot(
    cfg: Config,
    con: duckdb.DuckDBPyConnection,
    names: list[str],
    *,
    fx: Any = None,
    limit: int | None = None,
) -> SnapshotResult:
    """Pull sales history for `names`, one request each.

    Skips entirely without an API key. Backs off hard on 429: SCOPE.md notes
    CSFloat blocks bursts within about a 60-second window, and the shared
    HttpClient already escalates its sleep on every 429.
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
        result.skip_reason = "pricing universe is empty; run `build-universe` first"
        return result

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
        notes=f"pass over {len(todo)} names",
    )

    consecutive_failures = 0
    batch: list[PriceObservation] = []
    for name in todo:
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
            if consecutive_failures >= 10:
                result.skip_reason = (
                    f"abandoned after {consecutive_failures} consecutive failures; "
                    "check the sales endpoint path in config/settings.yaml and the "
                    "API key"
                )
                break
            continue

        consecutive_failures = 0
        observations = parse_sales(resp.json_data, name, resp.requested_at)
        if observations:
            result.names_returned += 1
            batch.extend(observations)
        if len(batch) >= 500:
            result.inserted += write_observations(
                cfg, con, batch, ingest_id=ingest_id, fx=fx
            )
            result.observations += len(batch)
            batch.clear()

    if batch:
        result.inserted += write_observations(
            cfg, con, batch, ingest_id=ingest_id, fx=fx
        )
        result.observations += len(batch)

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
    """Check whether the key works, without starting a full pass."""
    key = _api_key()
    if not key:
        return False, "CSFLOAT_API_KEY is not set in .env"
    client = build_client(cfg, VENUE, extra_headers={"Authorization": key})
    url = cfg.venue_settings(VENUE)["endpoints"]["listings"]
    try:
        resp = client.get_json(url, params={"limit": 1})
    except (RateLimitedError, HttpError) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    return True, f"HTTP {resp.status}, key accepted"
