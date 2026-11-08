"""The Valve update timeline for the Phase 3 event study.

Two halves, deliberately separate:

  events            curated, dated, with a treatment predicate saying which
                    items the event should have affected. Seeded from
                    config/events.yaml, which only contains dates established
                    in docs/SCOPE.md. Nothing here is guessed.
  event_candidates  raw Steam news for app 730, harvested so the real case
                    retirements and operation launches can be found and
                    promoted into the curated file by hand.

The split matters because an event study is only as good as its event dates. An
invented retirement date would quietly corrupt every abnormal-return estimate,
so the pipeline refuses to invent one.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import duckdb

from .config import Config
from .http import HttpError, build_client, utcnow
from .ingest import record_ingest

# Steam news items worth a second look when hunting for market events.
INTERESTING_TAGS = frozenset({"patchnotes", "mod_reviewed"})
INTERESTING_WORDS = (
    "trade up",
    "trade-up",
    "contract",
    "case",
    "collection",
    "operation",
    "souvenir",
    "retire",
    "discontinu",
    "armory",
    "float",
    "wear",
)


def load_seed_events(cfg: Config, con: duckdb.DuckDBPyConnection) -> int:
    """Load config/events.yaml into the events table. Full refresh."""
    events = cfg.events_raw.get("events") or []
    con.execute("DELETE FROM events")
    if not events:
        return 0

    rows = []
    for event in events:
        rows.append(
            (
                event["id"],
                event["date"],
                event["kind"],
                event["name"],
                (event.get("description") or "").strip(),
                json.dumps(event.get("treatment") or {}),
                event.get("source"),
                bool(event.get("confirmed", False)),
            )
        )
    con.executemany(
        """
        INSERT INTO events (
            event_id, event_date, kind, name, description,
            treatment, source, confirmed
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    return len(rows)


def _looks_interesting(item: dict[str, Any]) -> bool:
    tags = {str(t).lower() for t in (item.get("tags") or [])}
    if tags & INTERESTING_TAGS:
        return True
    haystack = f"{item.get('title', '')} {item.get('contents', '')}".lower()
    return any(word in haystack for word in INTERESTING_WORDS)


def harvest_candidates(
    cfg: Config,
    con: duckdb.DuckDBPyConnection,
    count: int = 200,
    *,
    only_interesting: bool = True,
) -> tuple[int, int]:
    """Pull Steam news for app 730 into event_candidates.

    Returns (items seen, candidates stored). Nothing is promoted to `events`
    automatically; that is a judgement call about what moved the market.
    """
    url = cfg.settings["events"]["steam_news"]
    client = build_client(cfg, "steam_news")

    try:
        resp = client.get_json(
            url, params={"appid": 730, "count": count, "maxlength": 600}
        )
    except (HttpError, RuntimeError) as exc:
        record_ingest(
            con,
            source="steam_news",
            url=url,
            requested_at=utcnow(),
            http_status=None,
            payload_path=None,
            payload_bytes=None,
            row_count=None,
            ok=False,
            error=str(exc)[:2000],
        )
        raise

    items = ((resp.json_data or {}).get("appnews") or {}).get("newsitems") or []
    ingest_id = record_ingest(
        con,
        source="steam_news",
        url=resp.url,
        requested_at=resp.requested_at,
        http_status=resp.status,
        payload_path=None,
        payload_bytes=len(resp.content),
        row_count=len(items),
        ok=True,
    )

    rows = []
    for item in items:
        if only_interesting and not _looks_interesting(item):
            continue
        published = datetime.fromtimestamp(
            int(item.get("date") or 0), tz=timezone.utc
        ).replace(tzinfo=None)
        rows.append(
            (
                str(item.get("gid")),
                published,
                item.get("title"),
                item.get("url"),
                item.get("feedname"),
                ",".join(str(t) for t in (item.get("tags") or [])),
                (item.get("contents") or "")[:600],
                ingest_id,
            )
        )

    if rows:
        con.executemany(
            """
            INSERT INTO event_candidates (
                gid, published_at, title, url, feedname, tags, excerpt, ingest_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (gid) DO UPDATE SET
                title = excluded.title,
                excerpt = excluded.excerpt,
                ingest_id = excluded.ingest_id
            """,
            rows,
        )
    return len(items), len(rows)


def event_table(con: duckdb.DuckDBPyConnection) -> list[tuple]:
    """Curated events, oldest first."""
    return con.execute(
        "SELECT event_date, event_id, kind, name, confirmed FROM events "
        "ORDER BY event_date"
    ).fetchall()
