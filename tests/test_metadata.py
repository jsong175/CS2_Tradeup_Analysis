"""Metadata parsing, against the real record shapes from the CSGO-API.

The fixtures below are trimmed copies of actual records pulled on 2026-11-08,
including the two traps the parser has to handle: StatTrak knives that put the
star before the StatTrak mark, and Doppler phases that share one
market_hash_name.
"""

from __future__ import annotations

from cs2skins.metadata import (
    IngestReport,
    base_skin_name,
    parse_collections,
    parse_crates,
    parse_skins,
    parse_variant,
    wear_rows_for,
)

STAR = "★"
TM = "™"


def _skin(
    skin_id: str,
    market_hash_name: str,
    *,
    wear: str | None = "Field-Tested",
    rarity: str = "Classified",
    min_float: float | None = 0.10,
    max_float: float | None = 0.70,
    category: str = "Rifles",
    pattern: str | None = "Redline",
    phase: str | None = None,
) -> dict:
    record = {
        "id": f"{skin_id}_x",
        "skin_id": skin_id,
        "name": market_hash_name,
        "market_hash_name": market_hash_name,
        "weapon": {"id": "weapon_ak47", "weapon_id": 7, "name": "AK-47"},
        "category": {"id": "cat", "name": category},
        "pattern": None if pattern is None else {"id": "p", "name": pattern},
        "min_float": min_float,
        "max_float": max_float,
        "wear": None if wear is None else {"id": "w", "name": wear},
        "stattrak": TM in market_hash_name,
        "souvenir": market_hash_name.startswith("Souvenir "),
        "paint_index": "282",
        "rarity": {"id": "r", "name": rarity},
    }
    if phase:
        record["phase"] = phase
    return record


# ---- variant and name parsing --------------------------------------------

def test_parse_variant_handles_plain_names():
    assert parse_variant("AK-47 | Redline (Field-Tested)") == "normal"
    assert parse_variant("Souvenir AK-47 | Redline (Field-Tested)") == "souvenir"
    assert parse_variant(f"StatTrak{TM} AK-47 | Redline (Field-Tested)") == "stattrak"


def test_parse_variant_handles_stattrak_knives():
    """The trap: knives put the star BEFORE the StatTrak mark.

    Matching StatTrak as a prefix misreads these as normal, which collapsed
    2,010 StatTrak knife rows onto their normal twins in the real data.
    """
    name = f"{STAR} StatTrak{TM} Bayonet | Fade (Factory New)"
    assert parse_variant(name) == "stattrak"


def test_base_skin_name_strips_variant_and_wear_but_keeps_the_star():
    assert base_skin_name("AK-47 | Redline (Field-Tested)") == "AK-47 | Redline"
    assert (
        base_skin_name(f"StatTrak{TM} AK-47 | Redline (Field-Tested)")
        == "AK-47 | Redline"
    )
    assert (
        base_skin_name("Souvenir AK-47 | Redline (Well-Worn)") == "AK-47 | Redline"
    )
    assert (
        base_skin_name(f"{STAR} StatTrak{TM} Bayonet | Fade (Factory New)")
        == f"{STAR} Bayonet | Fade"
    )
    # Vanilla knives have no wear suffix at all.
    assert base_skin_name(f"{STAR} Bayonet") == f"{STAR} Bayonet"


# ---- skins ----------------------------------------------------------------

def test_parse_skins_separates_base_skins_from_items():
    records = [
        _skin("skin-ak", "AK-47 | Redline (Field-Tested)"),
        _skin("skin-ak", "AK-47 | Redline (Well-Worn)", wear="Well-Worn"),
        _skin("skin-ak", f"StatTrak{TM} AK-47 | Redline (Field-Tested)"),
        _skin("skin-ak", "Souvenir AK-47 | Redline (Field-Tested)"),
    ]
    report = IngestReport("skins")
    skins, items = parse_skins(records, report)

    assert len(skins) == 1
    skin = skins[0]
    assert skin["name"] == "AK-47 | Redline"
    assert skin["stattrak_capable"] is True
    assert skin["souvenir_capable"] is True
    assert skin["rarity_rank"] == 4  # Classified

    assert len(items) == 4
    variants = {item["variant"] for item in items}
    assert variants == {"normal", "stattrak", "souvenir"}
    assert report.rows_loaded == 4
    assert not report.dropped


def test_stattrak_knives_do_not_collide_with_their_normal_twins():
    records = [
        _skin(
            "skin-bayonet-fade",
            f"{STAR} Bayonet | Fade (Factory New)",
            wear="Factory New",
            rarity="Covert",
            min_float=0.0,
            max_float=0.08,
            category="Knives",
            pattern="Fade",
        ),
        _skin(
            "skin-bayonet-fade",
            f"{STAR} StatTrak{TM} Bayonet | Fade (Factory New)",
            wear="Factory New",
            rarity="Covert",
            min_float=0.0,
            max_float=0.08,
            category="Knives",
            pattern="Fade",
        ),
    ]
    report = IngestReport("skins")
    _, items = parse_skins(records, report)

    assert len(items) == 2
    assert {item["variant"] for item in items} == {"normal", "stattrak"}
    assert "duplicate item grain" not in report.dropped
    # Distinct names, so neither is phase-ambiguous.
    assert not any(item["phase_ambiguous"] for item in items)


def test_doppler_phases_share_one_name_and_are_flagged():
    """Phases have distinct skin_ids but one market_hash_name.

    The name is a pricing key, not an identity, so both items are flagged and
    SCOPE.md's rule against averaging phases stays enforceable.
    """
    name = f"{STAR} Bayonet | Doppler (Factory New)"
    records = [
        _skin(
            "skin-doppler-ruby",
            name,
            wear="Factory New",
            rarity="Covert",
            min_float=0.0,
            max_float=0.08,
            category="Knives",
            pattern="Doppler",
            phase="Ruby",
        ),
        _skin(
            "skin-doppler-p4",
            name,
            wear="Factory New",
            rarity="Covert",
            min_float=0.0,
            max_float=0.08,
            category="Knives",
            pattern="Doppler",
            phase="Phase 4",
        ),
    ]
    report = IngestReport("skins")
    skins, items = parse_skins(records, report)

    assert len(skins) == 2
    assert len(items) == 2
    assert all(item["phase_ambiguous"] for item in items)
    assert {item["phase"] for item in items} == {"Ruby", "Phase 4"}
    assert any("Doppler" in w for w in report.warnings)


def test_conflicting_float_range_is_reported_not_silently_taken():
    records = [
        _skin("skin-x", "AK-47 | Redline (Field-Tested)", min_float=0.10, max_float=0.70),
        _skin("skin-x", "AK-47 | Redline (Well-Worn)", wear="Well-Worn",
              min_float=0.10, max_float=0.95),
    ]
    report = IngestReport("skins")
    parse_skins(records, report)
    assert any("conflicting max_float" in w for w in report.warnings)


def test_vanilla_knife_has_no_wear_row():
    records = [
        _skin(
            "skin-vanilla-bayonet",
            f"{STAR} Bayonet",
            wear=None,
            rarity="Covert",
            min_float=None,
            max_float=None,
            category="Knives",
            pattern=None,
        )
    ]
    report = IngestReport("skins")
    skins, items = parse_skins(records, report)
    assert skins[0]["is_vanilla"] is True
    assert skins[0]["is_knife"] is True
    assert items[0]["wear"] is None
    assert items[0]["wear_short"] is None


# ---- collections ----------------------------------------------------------

def test_parse_collections_drops_non_weapon_items_loudly():
    """Roughly half of a collection's `contains` is not a weapon skin.

    Agents, stickers, patches and music kits must be dropped, and the drop must
    be counted so a membership gap is visible rather than mysterious.
    """
    records = [
        {
            "id": "collection-set-x",
            "name": "The X Collection",
            "release_date": "2020-01-01",
            "crates": [{"id": "crate-1", "name": "X Case"}],
            "contains": [
                {"id": "skin-known", "rarity": {"name": "Mil-Spec Grade"}},
                # In the skins file but off the weapon ladder (a glove).
                {"id": "skin-glove", "rarity": {"name": "Extraordinary"}},
                # A sticker: absent from the skins file entirely.
                {"id": "sticker-1", "rarity": {"name": "Base Grade"}},
            ],
        }
    ]
    report = IngestReport("collections")
    collections, links, membership = parse_collections(
        records, {"skin-known", "skin-glove"}, report
    )

    assert len(collections) == 1
    assert links == [{"collection_id": "collection-set-x", "crate_id": "crate-1"}]
    assert len(membership) == 1
    assert membership[0]["skin_id"] == "skin-known"
    assert membership[0]["rarity_rank"] == 2
    assert report.dropped["not a weapon skin (absent from skins file)"] == 1
    assert report.dropped["off-ladder rarity (Extraordinary)"] == 1


# ---- crates ---------------------------------------------------------------

def test_parse_crates_keeps_only_the_rare_pool():
    records = [
        {
            "id": "crate-fracture",
            "name": "Fracture Case",
            "type": "Case",
            "first_sale_date": "2020-07-13",
            "market_hash_name": "Fracture Case",
            "contains": [{"id": "skin-negev", "rarity": {"name": "Mil-Spec Grade"}}],
            "contains_rare": [
                {"id": "skin-nomad-vanilla", "rarity": {"name": "Covert"}},
                {"id": "skin-nomad-fade", "rarity": {"name": "Covert"}},
                {"id": "skin-unknown", "rarity": {"name": "Covert"}},
            ],
        },
        {
            "id": "capsule-1",
            "name": "Sticker Capsule",
            "type": "Sticker Capsule",
            "contains": [],
            "contains_rare": [],
        },
    ]
    report = IngestReport("crates")
    crates, pools = parse_crates(
        records, {"skin-nomad-vanilla", "skin-nomad-fade"}, report
    )

    by_id = {c["crate_id"]: c for c in crates}
    assert by_id["crate-fracture"]["has_rare_pool"] is True
    assert by_id["capsule-1"]["has_rare_pool"] is False
    assert len(pools) == 2
    assert {p["skin_id"] for p in pools} == {"skin-nomad-vanilla", "skin-nomad-fade"}


# ---- float-range audit ----------------------------------------------------

def test_wear_rows_for_matches_the_float_cap():
    assert wear_rows_for(0.10, 0.70) == [
        "Minimal Wear",
        "Field-Tested",
        "Well-Worn",
        "Battle-Scarred",
    ]
    assert wear_rows_for(None, None) == []
