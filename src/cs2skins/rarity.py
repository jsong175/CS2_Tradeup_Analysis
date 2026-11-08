"""The rarity ladder and wear tiers.

Pure data and pure functions. The ladder is the backbone of the contract
universe: a contract takes `rank` inputs and returns a skin at `rank + 1`.
"""

from __future__ import annotations

from dataclasses import dataclass

# Weapon-skin ladder, in ascending order. These are the `rarity.name` values
# that ByMykel's CSGO-API reports for weapon skins.
WEAPON_RARITY_LADDER: tuple[str, ...] = (
    "Consumer Grade",
    "Industrial Grade",
    "Mil-Spec Grade",
    "Restricted",
    "Classified",
    "Covert",
)

RARITY_RANK: dict[str, int] = {name: i for i, name in enumerate(WEAPON_RARITY_LADDER)}

# Rarities the API reports for the knife/glove pool of a case. These sit above
# Covert and are reachable only through the 5-input route, so they are not part
# of the standard ladder.
RARE_POOL_RARITIES: frozenset[str] = frozenset({"Covert", "Extraordinary"})

# Rarities the API reports for items that are not weapon skins (agents,
# stickers, patches, graffiti, music kits). Kept explicit so collection parsing
# can drop them loudly rather than by accident.
NON_SKIN_RARITIES: frozenset[str] = frozenset(
    {
        "Base Grade",
        "High Grade",
        "Remarkable",
        "Exotic",
        "Extraordinary",
        "Distinguished",
        "Exceptional",
        "Superior",
        "Master",
        "Contraband",
    }
)


def rarity_rank(rarity: str) -> int | None:
    """Rank on the weapon ladder, or None if the rarity is not on it."""
    return RARITY_RANK.get(rarity)


def next_rarity(rarity: str) -> str | None:
    """The rarity a standard contract outputs, or None if there is no next one.

    Covert returns None: the only route above Covert is the 5-input knife/glove
    contract, which is handled separately because its output pool comes from the
    case rather than the collection.
    """
    rank = RARITY_RANK.get(rarity)
    if rank is None or rank + 1 >= len(WEAPON_RARITY_LADDER):
        return None
    return WEAPON_RARITY_LADDER[rank + 1]


# ---- wear tiers ----------------------------------------------------------

@dataclass(frozen=True)
class WearTier:
    name: str
    short: str
    lower: float   # inclusive
    upper: float   # exclusive


# Boundaries from docs/SCOPE.md: FN below 0.07, MW 0.07-0.15, FT 0.15-0.38,
# WW 0.38-0.45, BS 0.45 and up.
WEAR_TIERS: tuple[WearTier, ...] = (
    WearTier("Factory New", "FN", 0.00, 0.07),
    WearTier("Minimal Wear", "MW", 0.07, 0.15),
    WearTier("Field-Tested", "FT", 0.15, 0.38),
    WearTier("Well-Worn", "WW", 0.38, 0.45),
    WearTier("Battle-Scarred", "BS", 0.45, 1.01),
)

WEAR_ORDER: dict[str, int] = {t.name: i for i, t in enumerate(WEAR_TIERS)}
WEAR_SHORT: dict[str, str] = {t.name: t.short for t in WEAR_TIERS}

# Lower edge of each tier, used for float-headroom calculations.
WEAR_BOUNDARIES: tuple[float, ...] = tuple(t.lower for t in WEAR_TIERS[1:])


def wear_tier(float_value: float) -> str:
    """Wear tier name for a float. Price is a step function of this."""
    if not 0.0 <= float_value <= 1.0:
        raise ValueError(f"float out of range [0, 1]: {float_value}")
    for tier in WEAR_TIERS:
        if float_value < tier.upper:
            return tier.name
    return WEAR_TIERS[-1].name


def reachable_wears(min_float: float, max_float: float) -> list[str]:
    """Wear tiers a skin with this float range can actually appear in."""
    if min_float > max_float:
        raise ValueError(f"min_float {min_float} exceeds max_float {max_float}")
    return [
        t.name
        for t in WEAR_TIERS
        if min_float < t.upper and max_float >= t.lower
    ]
