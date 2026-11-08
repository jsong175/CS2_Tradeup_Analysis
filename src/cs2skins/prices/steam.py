"""Steam Community Market client. USD, one request per item.

Endpoints used:

  priceoverview        no login. lowest_price (an ASK) plus median_price and
                       volume for the last 24 hours (COMPLETED SALES). The
                       median is the fair-value source for the cheap tier.
  pricehistory         years of daily median and volume, but needs logged-in
                       session cookies. Used only by the backfill command.

Rate limiting is the whole problem here. Steam allows roughly 15-20 requests per
minute per IP and answers a throttled request with HTTP 429 and a bare `null`
body, so the status code is the only signal. config/settings.yaml sets 12/min,
deliberately under the limit; a 3,000-name pass therefore takes about four
hours, which docs/SCOPE.md accepts.

Observed 2026-11-08: this IP was already being served 429 on every
priceoverview call, including after backoff. The client treats that as a venue
outage rather than an error: the pass records the failures in raw_ingest, keeps
whatever it did get, and the rest of the pipeline runs without Steam. Steam is
the cheap-tier price source, so missing it shows up as low confidence on cheap
names rather than as a crash.
"""

from __future__ import annotations

import re
from typing import Any

import duckdb

from ..config import Config
from ..http import HttpClient, HttpError, RateLimitedError, build_client, utcnow
from ..ingest import record_ingest
from .base import Kind, PriceObservation, SnapshotResult, Stat, write_observations

VENUE = "steam"

# "$1,234.56" or "1.234,56€" depending on the currency. currency_id 1 is USD,
# which is what config requests, so the dollar form is the expected one.
PRICE_RE = re.compile(r"[-+]?[\d.,]+")

# Steam reports the median over a 24-hour window.
PRICEOVERVIEW_WINDOW_DAYS = 1

# Consecutive hard failures before the pass gives up on the venue entirely.
# Without this a dead IP would still grind through thousands of names.
OUTAGE_THRESHOLD = 12


def parse_money(raw: str | None) -> float | None:
    """Parse a Steam price string into a float, or None.

    Steam formats by currency, so this strips the symbol and normalises the
    separators rather than assuming a locale.
    """
    if not raw:
        return None
    match = PRICE_RE.search(raw.replace("\xa0", " "))
    if not match:
        return None
    token = match.group(0)
    # Whichever separator appears last is the decimal separator.
    if "," in token and "." in token:
        if token.rfind(",") > token.rfind("."):
            token = token.replace(".", "").replace(",", ".")
        else:
            token = token.replace(",", "")
    elif "," in token:
        # A single comma is a decimal separator only when it is not a thousands
        # group, i.e. it is not followed by exactly three digits.
        token = (
            token.replace(",", ".")
            if not re.search(r",\d{3}$", token)
            else token.replace(",", "")
        )
    try:
        return float(token)
    except ValueError:
        return None


def parse_priceoverview(
    payload: dict[str, Any], market_hash_name: str, observed_at: Any
) -> list[PriceObservation]:
    """Turn one priceoverview response into observations.

    lowest_price is an ask and is recorded as a LISTING. median_price is the
    median of completed sales over 24h and is recorded as a COMPLETED_SALE.
    Keeping them distinct is what lets the fair-value rule prefer sales.
    """
    if not payload or not payload.get("success"):
        return []

    observations: list[PriceObservation] = []
    volume = payload.get("volume")
    sale_count = None
    if volume is not None:
        try:
            sale_count = int(str(volume).replace(",", ""))
        except ValueError:
            sale_count = None

    median = parse_money(payload.get("median_price"))
    if median is not None:
        observations.append(
            PriceObservation(
                market_hash_name=market_hash_name,
                venue=VENUE,
                observed_at=observed_at,
                kind=Kind.COMPLETED_SALE,
                stat=Stat.MEDIAN,
                price_native=median,
                currency="USD",
                sale_count=sale_count,
                window_days=PRICEOVERVIEW_WINDOW_DAYS,
            )
        )

    lowest = parse_money(payload.get("lowest_price"))
    if lowest is not None:
        observations.append(
            PriceObservation(
                market_hash_name=market_hash_name,
                venue=VENUE,
                observed_at=observed_at,
                kind=Kind.LISTING,
                stat=Stat.LOWEST_ASK,
                price_native=lowest,
                currency="USD",
                window_days=None,
            )
        )
    return observations


def fetch_priceoverview(
    cfg: Config, client: HttpClient, market_hash_name: str
) -> tuple[list[PriceObservation], Any, int]:
    """One priceoverview call. Raises on a hard failure."""
    venue_cfg = cfg.venue_settings(VENUE)
    resp = client.get_json(
        venue_cfg["endpoints"]["priceoverview"],
        params={
            "appid": 730,
            "currency": int(venue_cfg.get("currency_id", 1)),
            "market_hash_name": market_hash_name,
        },
    )
    return (
        parse_priceoverview(resp.json_data, market_hash_name, resp.requested_at),
        resp.requested_at,
        resp.status,
    )


def snapshot(
    cfg: Config,
    con: duckdb.DuckDBPyConnection,
    names: list[str],
    *,
    fx: Any = None,
    limit: int | None = None,
) -> SnapshotResult:
    """Walk the pricing universe one name at a time, politely.

    Individual payloads are NOT archived: at one small JSON object per name a
    full pass would write thousands of tiny files. The parsed observations are
    the durable record, and one raw_ingest row summarises the pass.
    """
    venue_cfg = cfg.venue_settings(VENUE)
    todo = names[:limit] if limit else names
    result = SnapshotResult(venue=VENUE, names_requested=len(todo))

    if not venue_cfg.get("enabled", True):
        result.skipped = True
        result.skip_reason = "disabled in config"
        return result
    if not todo:
        result.skipped = True
        result.skip_reason = "pricing universe is empty; run `build-universe` first"
        return result

    started = utcnow()
    ingest_id = record_ingest(
        con,
        source="steam_priceoverview",
        url=venue_cfg["endpoints"]["priceoverview"],
        requested_at=started,
        http_status=None,
        payload_path=None,
        payload_bytes=None,
        row_count=None,
        ok=True,
        notes=f"pass over {len(todo)} names at "
        f"{venue_cfg.get('requests_per_minute')} req/min",
    )

    client = build_client(cfg, VENUE)
    consecutive_failures = 0
    batch: list[PriceObservation] = []

    for index, name in enumerate(todo, start=1):
        try:
            observations, _, _ = fetch_priceoverview(cfg, client, name)
        except (RateLimitedError, HttpError) as exc:
            consecutive_failures += 1
            result.errors.append(f"{name}: {type(exc).__name__}: {exc}")
            if consecutive_failures >= OUTAGE_THRESHOLD:
                result.skip_reason = (
                    f"abandoned after {consecutive_failures} consecutive failures "
                    f"at name {index}/{len(todo)}; Steam is rate limiting this IP"
                )
                break
            continue

        consecutive_failures = 0
        if observations:
            result.names_returned += 1
            batch.extend(observations)

        # Flush periodically so a long pass that dies mid-way keeps its work.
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


def fetch_price_history(
    cfg: Config, client: HttpClient, market_hash_name: str
) -> list[PriceObservation]:
    """Daily median and volume going back years. Needs session cookies.

    Steam returns rows of [date string, median price, volume string]. The date
    is in a format like "Jan 01 2026 01: +0", hour-bucketed for recent days and
    daily further back.
    """
    from datetime import datetime

    venue_cfg = cfg.venue_settings(VENUE)
    resp = client.get_json(
        venue_cfg["endpoints"]["pricehistory"],
        params={
            "appid": 730,
            "currency": int(venue_cfg.get("currency_id", 1)),
            "market_hash_name": market_hash_name,
        },
    )
    payload = resp.json_data or {}
    if not payload.get("success"):
        return []

    observations: list[PriceObservation] = []
    for row in payload.get("prices") or []:
        try:
            stamp = datetime.strptime(row[0][:11], "%b %d %Y")
            price = float(row[1])
            volume = int(str(row[2]).replace(",", ""))
        except (ValueError, IndexError, TypeError):
            continue
        observations.append(
            PriceObservation(
                market_hash_name=market_hash_name,
                venue=VENUE,
                observed_at=stamp,
                kind=Kind.COMPLETED_SALE,
                stat=Stat.MEDIAN,
                price_native=price,
                currency="USD",
                sale_count=volume,
                window_days=1,
            )
        )
    return observations


def history_client(cfg: Config) -> HttpClient | None:
    """A client carrying Steam session cookies, or None if they are not set.

    The cookie values are secrets: they are read from the environment and never
    logged or written to the database.
    """
    session_id = Config.secret("STEAM_SESSION_ID")
    login_secure = Config.secret("STEAM_LOGIN_SECURE")
    if not (session_id and login_secure):
        return None
    client = build_client(cfg, VENUE)
    client.session.cookies.set("sessionid", session_id, domain="steamcommunity.com")
    client.session.cookies.set(
        "steamLoginSecure", login_secure, domain="steamcommunity.com"
    )
    return client


def backfill_history(
    cfg: Config,
    con: duckdb.DuckDBPyConnection,
    names: list[str],
    *,
    fx: Any = None,
    limit: int | None = None,
) -> SnapshotResult:
    """Pull daily history for `names`. One request per name, so this is slow."""
    todo = names[:limit] if limit else names
    result = SnapshotResult(venue=VENUE, names_requested=len(todo))

    client = history_client(cfg)
    if client is None:
        result.skipped = True
        result.skip_reason = (
            "STEAM_SESSION_ID and STEAM_LOGIN_SECURE are not set in .env; "
            "pricehistory needs a logged-in session"
        )
        return result

    ingest_id = record_ingest(
        con,
        source="steam_pricehistory",
        url=cfg.venue_settings(VENUE)["endpoints"]["pricehistory"],
        requested_at=utcnow(),
        http_status=None,
        payload_path=None,
        payload_bytes=None,
        row_count=None,
        ok=True,
        notes=f"backfill over {len(todo)} names",
    )

    consecutive_failures = 0
    for name in todo:
        try:
            observations = fetch_price_history(cfg, client, name)
        except (RateLimitedError, HttpError) as exc:
            consecutive_failures += 1
            result.errors.append(f"{name}: {exc}")
            if consecutive_failures >= OUTAGE_THRESHOLD:
                result.skip_reason = "abandoned: Steam is rate limiting this IP"
                break
            continue
        consecutive_failures = 0
        if observations:
            result.names_returned += 1
            result.observations += len(observations)
            result.inserted += write_observations(
                cfg, con, observations, ingest_id=ingest_id, fx=fx
            )

    con.execute(
        "UPDATE raw_ingest SET row_count = ?, ok = ? WHERE ingest_id = ?",
        [result.observations, result.names_returned > 0, ingest_id],
    )
    return result
