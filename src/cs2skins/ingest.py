"""The raw_ingest ledger: provenance for every pull, successful or not.

Every row in the metadata and observation layers carries an ingest_id pointing
back here, and every successful ingest points at an immutable payload file. That
makes two things possible: a parsing bug can be fixed and replayed offline, and
any number in the analysis layer can be traced to the HTTP response it came from.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import duckdb

from .db import next_id


def record_ingest(
    con: duckdb.DuckDBPyConnection,
    *,
    source: str,
    url: str | None,
    requested_at: datetime,
    http_status: int | None,
    payload_path: Path | None,
    payload_bytes: int | None,
    row_count: int | None,
    ok: bool,
    error: str | None = None,
    notes: str | None = None,
) -> int:
    """Insert one ingest row and return its id. Failures are recorded too."""
    ingest_id = next_id(con, "raw_ingest_seq")
    con.execute(
        """
        INSERT INTO raw_ingest (
            ingest_id, source, url, requested_at, http_status,
            payload_path, payload_bytes, row_count, ok, error, notes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            ingest_id,
            source,
            url,
            requested_at,
            http_status,
            str(payload_path) if payload_path else None,
            payload_bytes,
            row_count,
            ok,
            error,
            notes,
        ],
    )
    return ingest_id


def last_successful(
    con: duckdb.DuckDBPyConnection, source: str
) -> dict[str, Any] | None:
    """The most recent successful ingest for a source, or None."""
    row = con.execute(
        """
        SELECT ingest_id, url, requested_at, payload_path, row_count
        FROM raw_ingest
        WHERE source = ? AND ok
        ORDER BY requested_at DESC
        LIMIT 1
        """,
        [source],
    ).fetchone()
    if row is None:
        return None
    return dict(
        zip(("ingest_id", "url", "requested_at", "payload_path", "row_count"), row)
    )


def ingest_log(con: duckdb.DuckDBPyConnection, limit: int = 20) -> list[tuple]:
    """Recent ingests, newest first, for the `status` command."""
    return con.execute(
        """
        SELECT requested_at, source, ok, http_status, row_count,
               COALESCE(error, '') AS error
        FROM raw_ingest
        ORDER BY requested_at DESC
        LIMIT ?
        """,
        [limit],
    ).fetchall()
