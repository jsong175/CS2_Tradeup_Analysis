"""Configuration loading: YAML files plus secrets from .env.

Nothing in this package reads a fee, URL or rate limit from a literal. Every
such value comes through here, so changing a fee is a config edit and shows up
in one place in the data lineage.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv


def project_root() -> Path:
    """Repo root, found by walking up from this file to the config directory."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "config" / "settings.yaml").exists():
            return parent
    # Fall back to src/cs2skins -> src -> root
    return here.parents[2]


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"config file not found: {path}")
    with path.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


@dataclass(frozen=True)
class VenueFees:
    """Fee and friction profile for one venue."""

    name: str
    display_name: str
    currency: str
    seller_fee: float
    buyer_fee: float
    executable: bool
    confirmed: bool
    listing_cap_usd: float | None = None
    trade_hold_days: int = 0
    notes: str = ""

    def net_sell(self, gross_price: float) -> float:
        """What the seller actually receives for `gross_price`."""
        return gross_price * (1.0 - self.seller_fee)

    def gross_buy(self, ask_price: float) -> float:
        """What the buyer actually pays for an item listed at `ask_price`."""
        return ask_price * (1.0 + self.buyer_fee)


@dataclass(frozen=True)
class FairValueTier:
    """One row of the SCOPE.md fair-value table."""

    name: str
    max_usd: float | None
    sell_venues: tuple[str, ...]
    buy_venues: tuple[str, ...]
    cross_check: tuple[str, ...]
    rationale: str = ""

    def covers(self, reference_price_usd: float) -> bool:
        return self.max_usd is None or reference_price_usd < self.max_usd


@dataclass
class Config:
    """Everything the pipeline needs, resolved to absolute paths."""

    root: Path
    settings: dict[str, Any]
    fees_raw: dict[str, Any]
    events_raw: dict[str, Any]
    venues: dict[str, VenueFees] = field(default_factory=dict)
    tiers: list[FairValueTier] = field(default_factory=list)

    # ---- paths -------------------------------------------------------------

    def path(self, key: str) -> Path:
        """Resolve a `storage.*` setting to an absolute path."""
        rel = self.settings["storage"][key]
        return (self.root / rel).resolve()

    @property
    def database(self) -> Path:
        return self.path("database")

    @property
    def raw_dir(self) -> Path:
        return self.path("raw_dir")

    @property
    def export_dir(self) -> Path:
        return self.path("export_dir")

    # ---- sections ----------------------------------------------------------

    @property
    def http(self) -> dict[str, Any]:
        return self.settings["http"]

    @property
    def universe(self) -> dict[str, Any]:
        return self.settings["universe"]

    @property
    def fair_value(self) -> dict[str, Any]:
        return self.fees_raw["fair_value"]

    def venue_settings(self, name: str) -> dict[str, Any]:
        return self.settings["venues"].get(name, {})

    def fees(self, name: str) -> VenueFees:
        try:
            return self.venues[name]
        except KeyError:
            raise KeyError(
                f"no fee profile for venue {name!r}; add it to config/fees.yaml"
            ) from None

    def executable_venues(self) -> list[str]:
        """Venues whose prices may enter EV."""
        return [name for name, v in self.venues.items() if v.executable]

    def reference_venues(self) -> list[str]:
        """Venues that are benchmarks only and must never enter EV."""
        return [name for name, v in self.venues.items() if not v.executable]

    def tier_for(self, reference_price_usd: float) -> FairValueTier:
        """First tier whose bound covers the price. Tiers are ordered."""
        for tier in self.tiers:
            if tier.covers(reference_price_usd):
                return tier
        return self.tiers[-1]

    # ---- secrets -----------------------------------------------------------

    @staticmethod
    def secret(name: str) -> str | None:
        """Read a secret from the environment. Never log the return value."""
        value = os.environ.get(name)
        return value.strip() or None if value else None


def _venue_fees(name: str, raw: dict[str, Any]) -> VenueFees:
    missing = {"seller_fee", "buyer_fee", "executable"} - raw.keys()
    if missing:
        raise ValueError(f"venue {name!r} in fees.yaml is missing {sorted(missing)}")
    return VenueFees(
        name=name,
        display_name=raw.get("display_name", name),
        currency=raw.get("currency", "USD"),
        seller_fee=float(raw["seller_fee"]),
        buyer_fee=float(raw["buyer_fee"]),
        executable=bool(raw["executable"]),
        confirmed=bool(raw.get("confirmed", False)),
        listing_cap_usd=raw.get("listing_cap_usd"),
        trade_hold_days=int(raw.get("trade_hold_days", 0) or 0),
        notes=(raw.get("notes") or "").strip(),
    )


@lru_cache(maxsize=1)
def load_config(root: str | None = None) -> Config:
    """Load and validate all configuration. Cached per process."""
    base = Path(root).resolve() if root else project_root()
    load_dotenv(base / ".env", override=False)

    settings = _read_yaml(base / "config" / "settings.yaml")
    fees_raw = _read_yaml(base / "config" / "fees.yaml")
    events_path = base / settings.get("events", {}).get(
        "seed_file", "config/events.yaml"
    )
    events_raw = _read_yaml(events_path) if events_path.exists() else {}

    cfg = Config(root=base, settings=settings, fees_raw=fees_raw, events_raw=events_raw)
    cfg.venues = {
        name: _venue_fees(name, raw) for name, raw in fees_raw["venues"].items()
    }
    cfg.tiers = [
        FairValueTier(
            name=t["name"],
            max_usd=t.get("max_usd"),
            sell_venues=tuple(t.get("sell_venues", ())),
            buy_venues=tuple(t.get("buy_venues", ())),
            cross_check=tuple(t.get("cross_check", ())),
            rationale=(t.get("rationale") or "").strip(),
        )
        for t in fees_raw["fair_value"]["tiers"]
    ]

    # Every venue named by the fair-value rule must have a fee profile.
    for tier in cfg.tiers:
        for venue in tier.sell_venues + tier.buy_venues + tier.cross_check:
            cfg.fees(venue)
        for venue in tier.sell_venues + tier.buy_venues:
            if not cfg.fees(venue).executable:
                raise ValueError(
                    f"tier {tier.name!r} prices against {venue!r}, which is marked "
                    "executable: false. Reference venues must never enter EV."
                )
    return cfg
