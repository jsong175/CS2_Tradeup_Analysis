"""Venue clients, plus the registry the snapshot command walks.

Adding a venue means adding a module with a `snapshot(cfg, con, names, *, fx)`
function that emits PriceObservation rows, then listing it here. Nothing else in
the pipeline needs to change: the fair-value rule reads venues out of
config/fees.yaml, not out of code.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from . import csfloat, skinport, steam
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
    "steam",
    "write_observations",
]

# Ordered cheapest-to-hit first, so a partial run still gets the broadest
# coverage: Skinport is two bulk requests for the whole catalogue, while Steam
# and CSFloat are one request per name.
VENUE_SNAPSHOTS: dict[str, Callable[..., Any]] = {
    "skinport": skinport.snapshot,
    "steam": steam.snapshot,
    "csfloat": csfloat.snapshot,
}
