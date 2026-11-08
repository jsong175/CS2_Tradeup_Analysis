"""FX rates, so a currency move never reads as a skin return.

Skinport quotes EUR and Buff163 quotes CNY. SCOPE.md requires prices to be kept
in native currency with a timestamp and converted at the daily rate. This module
owns the rate table and the conversion, and nothing else is allowed to divide by
a hard-coded rate.

Source: Frankfurter (free, no key, ECB daily rates with history). Rates are
cached in the fx_rates table, so a snapshot run makes at most one request per
missing date and backfills work offline afterwards.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import duckdb

from .config import Config
from .http import HttpError, build_client, utcnow
from .ingest import record_ingest

SOURCE = "frankfurter"

# Rates are published on business days. A weekend or holiday observation uses
# the most recent rate within this many days before it.
MAX_STALENESS_DAYS = 7


class FxConverter:
    """USD-per-unit lookups, backed by the fx_rates table.

    Loaded once per run. `usd_per_unit` returns None when no rate is available
    within the staleness window, and the caller stores a NULL price_usd rather
    than guessing.
    """

    def __init__(self, con: duckdb.DuckDBPyConnection) -> None:
        self._rates: dict[str, dict[date, float]] = {}
        for currency, rate_date, usd_per_unit in con.execute(
            "SELECT currency, rate_date, usd_per_unit FROM fx_rates"
        ).fetchall():
            self._rates.setdefault(currency, {})[rate_date] = float(usd_per_unit)
        self.misses: dict[tuple[str, date], int] = {}

    def usd_per_unit(self, currency: str, on: date) -> float | None:
        if currency == "USD":
            return 1.0
        series = self._rates.get(currency)
        if not series:
            self.misses[(currency, on)] = self.misses.get((currency, on), 0) + 1
            return None
        for offset in range(MAX_STALENESS_DAYS + 1):
            rate = series.get(on - timedelta(days=offset))
            if rate is not None:
                return rate
        self.misses[(currency, on)] = self.misses.get((currency, on), 0) + 1
        return None

    def convert(self, amount: float | None, currency: str, on: date) -> float | None:
        rate = self.usd_per_unit(currency, on)
        return None if amount is None or rate is None else amount * rate

    @property
    def currencies(self) -> list[str]:
        return sorted(self._rates)


def fetch_rates(
    cfg: Config, con: duckdb.DuckDBPyConnection, on: date | None = None
) -> tuple[int, str]:
    """Fetch and store rates for one date. Returns (rows written, message).

    Frankfurter quotes units of each currency per 1 USD, so the stored
    usd_per_unit is its reciprocal.
    """
    target = on or utcnow().date()
    settings = cfg.settings["fx"]
    currencies = list(settings["currencies"])

    existing = {
        row[0]
        for row in con.execute(
            "SELECT currency FROM fx_rates WHERE rate_date = ?", [target]
        ).fetchall()
    }
    if set(currencies) <= existing:
        return 0, f"rates for {target} already stored"

    client = build_client(cfg, "fx")
    endpoint = settings["endpoint"].rstrip("/")
    # Frankfurter accepts a date path segment; "latest" for today.
    segment = "latest" if target == utcnow().date() else target.isoformat()
    url = f"{endpoint}/{segment}"

    try:
        resp = client.get_json(
            url, params={"base": settings["base"], "symbols": ",".join(currencies)}
        )
    except (HttpError, RuntimeError) as exc:
        record_ingest(
            con,
            source=SOURCE,
            url=url,
            requested_at=utcnow(),
            http_status=None,
            payload_path=None,
            payload_bytes=None,
            row_count=None,
            ok=False,
            error=str(exc)[:2000],
        )
        return 0, f"FX fetch failed: {exc}"

    payload = resp.json_data or {}
    # Frankfurter echoes the date it actually served, which on a weekend is the
    # previous business day. Store it under that date, not the one requested.
    served = payload.get("date")
    rate_date = (
        datetime.strptime(served, "%Y-%m-%d").date() if served else target
    )

    ingest_id = record_ingest(
        con,
        source=SOURCE,
        url=resp.url,
        requested_at=resp.requested_at,
        http_status=resp.status,
        payload_path=None,
        payload_bytes=len(resp.content),
        row_count=len(payload.get("rates") or {}),
        ok=True,
    )

    rows = [
        (rate_date, currency, 1.0 / float(per_usd), SOURCE, ingest_id)
        for currency, per_usd in (payload.get("rates") or {}).items()
        if per_usd
    ]
    if not rows:
        return 0, f"no rates returned for {target}"

    con.executemany(
        """
        INSERT INTO fx_rates (rate_date, currency, usd_per_unit, source, ingest_id)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (rate_date, currency) DO UPDATE SET
            usd_per_unit = excluded.usd_per_unit,
            source = excluded.source,
            ingest_id = excluded.ingest_id
        """,
        rows,
    )
    detail = ", ".join(f"1 {c} = {r:.4f} USD" for _, c, r, _, _ in rows)
    return len(rows), f"{rate_date}: {detail}"


def backfill_rates(
    cfg: Config, con: duckdb.DuckDBPyConnection, start: date, end: date
) -> tuple[int, list[str]]:
    """Fetch a date range, one request per day, skipping days already stored.

    Phase 3 needs a year of daily history spanning the October 2025 change, so
    this exists to fill that in once rather than per snapshot.
    """
    written = 0
    messages: list[str] = []
    day = start
    while day <= end:
        count, message = fetch_rates(cfg, con, day)
        written += count
        if count == 0 and "failed" in message:
            messages.append(f"{day}: {message}")
        day += timedelta(days=1)
    return written, messages


def ensure_today(cfg: Config, con: duckdb.DuckDBPyConnection) -> FxConverter:
    """Make sure today's rates exist, then return a loaded converter."""
    fetch_rates(cfg, con)
    return FxConverter(con)
