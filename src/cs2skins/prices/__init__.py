"""Venue clients, plus the registry the snapshot command walks.

Adding a venue means adding a module with a `snapshot(cfg, con, names, *, fx)`
function that emits PriceObservation rows, then listing it here. Nothing else in
the pipeline needs to change: the fair-value rule reads venues out of
config/fees.yaml, not out of code.

Steam is deliberately absent. Its market endpoints block the IP for hours after
a few hundred requests and its wallet-only payout is not a cash price; the
decision and the measurements behind it are in docs/SCOPE.md and
docs/DATA_NOTES.md. Per CLAUDE.md, never add Steam market requests here.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from . import csfloat, skinport
from .base import (
    Kind,
    PriceObservation,
    SnapshotResult,
    Stat,
    write_observations,
)

__all__ = [
    "Kind",
    "PriceObservation",
    "SnapshotResult",
    "Stat",
    "VENUE_SNAPSHOTS",
    "csfloat",
    "skinport",
    "write_observations",
]

# Ordered cheapest-to-hit first, so a partial run still gets the broadest
# coverage: Skinport is two bulk requests for the whole catalogue, while
# CSFloat is one request per name.
VENUE_SNAPSHOTS: dict[str, Callable[..., Any]] = {
    "skinport": skinport.snapshot,
    "csfloat": csfloat.snapshot,
}

# Per-item venues decide which names are worth a request. A queue function
# takes (cfg, con, names) and returns (names_to_fetch, summary_line). Bulk
# venues have no entry: they fetch everything in one go anyway.
VENUE_QUEUES: dict[str, Callable[..., Any]] = {
    "csfloat": csfloat.queue,
}
