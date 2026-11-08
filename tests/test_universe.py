"""The contract universe, on a hand-built metadata set.

Three collections cover the cases that matter:

  set-full      Mil-Spec through Covert, so every standard rarity step works,
                and it is linked to a case with a knife pool.
  set-dead-end  Mil-Spec only, so its Mil-Spec inputs are INVALID: there is no
                Restricted skin for them to become.
  set-stickers  no weapon skins at all, so it produces no pool.
"""

from __future__ import annotations

import pytest

from cs2skins import db
from cs2skins.config import load_config
from cs2skins.universe import (
    build_universe,
    check_outcome_probabilities,
    pricing_names,
)


@pytest.fixture
def seeded(tmp_path, monkeypatch):
    load_config.cache_clear()
    cfg = load_config()
    monkeypatch.setattr(
        type(cfg), "database", property(lambda self: tmp_path / "universe.duckdb")
    )
    con = db.connect(cfg.database)
    _seed(con)
    yield cfg, con
    con.close()
    load_config.cache_clear()


def _seed(con) -> None:
    skins = [
        # set-full: 2 Mil-Spec, 2 Restricted, 1 Classified, 2 Covert
        ("full-ms-1", "Mil-Spec Grade", 2, 0.00, 0.80),
        ("full-ms-2", "Mil-Spec Grade", 2, 0.00, 0.80),
        ("full-re-1", "Restricted", 3, 0.00, 0.50),
        ("full-re-2", "Restricted", 3, 0.10, 0.70),
        ("full-cl-1", "Classified", 4, 0.00, 0.08),
        ("full-co-1", "Covert", 5, 0.00, 1.00),
        ("full-co-2", "Covert", 5, 0.00, 0.60),
        # set-dead-end: Mil-Spec with nothing above it
        ("dead-ms-1", "Mil-Spec Grade", 2, 0.00, 0.80),
        # the knife pool of the case linked to set-full
        ("knife-1", "Covert", 5, 0.00, 0.08),
        ("knife-2", "Covert", 5, 0.00, 0.08),
    ]
    con.executemany(
        """
        INSERT INTO skins (
            skin_id, name, weapon, category, rarity, rarity_rank,
            min_float, max_float, stattrak_capable, souvenir_capable,
            is_knife, is_glove, is_vanilla
        ) VALUES (?, ?, 'AK-47', 'Rifles', ?, ?, ?, ?, TRUE, FALSE, ?, FALSE, FALSE)
        """,
        [
            (sid, sid, rarity, rank, lo, hi, sid.startswith("knife"))
            for sid, rarity, rank, lo, hi in skins
        ],
    )

    # One normal and one StatTrak item per skin, both Field-Tested.
    con.executemany(
        """
        INSERT INTO items (
            item_id, skin_id, variant, wear, wear_short, market_hash_name,
            min_float, max_float, phase_ambiguous, rarity, rarity_rank
        ) VALUES (?, ?, ?, 'Field-Tested', 'FT', ?, ?, ?, FALSE, ?, ?)
        """,
        [
            (
                f"{sid}|{variant}|FT",
                sid,
                variant,
                f"{'StatTrak ' if variant == 'stattrak' else ''}{sid} (Field-Tested)",
                lo,
                hi,
                rarity,
                rank,
            )
            for sid, rarity, rank, lo, hi in skins
            for variant in ("normal", "stattrak")
        ],
    )

    con.executemany(
        "INSERT INTO collections (collection_id, name) VALUES (?, ?)",
        [
            ("set-full", "The Full Collection"),
            ("set-dead-end", "The Dead End Collection"),
            ("set-stickers", "The Sticker Collection"),
        ],
    )
    con.executemany(
        """
        INSERT INTO collection_skins (collection_id, skin_id, rarity, rarity_rank)
        VALUES (?, ?, ?, ?)
        """,
        [
            ("set-full", sid, rarity, rank)
            for sid, rarity, rank, _, _ in skins
            if sid.startswith("full-")
        ]
        + [("set-dead-end", "dead-ms-1", "Mil-Spec Grade", 2)],
    )

    con.execute(
        "INSERT INTO crates (crate_id, name, crate_type, has_rare_pool) "
        "VALUES ('crate-full', 'Full Case', 'Case', TRUE)"
    )
    con.execute(
        "INSERT INTO collection_crates (collection_id, crate_id) "
        "VALUES ('set-full', 'crate-full')"
    )
    con.executemany(
        "INSERT INTO crate_rare_pool (crate_id, skin_id, rarity) VALUES (?, ?, 'Covert')",
        [("crate-full", "knife-1"), ("crate-full", "knife-2")],
    )


# ---- pools ----------------------------------------------------------------

def test_feasible_pools_follow_the_rarity_ladder(seeded):
    cfg, con = seeded
    build_universe(cfg, con)

    pools = {
        (row[0], row[1]): row[2:]
        for row in con.execute(
            "SELECT collection_id, input_rarity, output_rarity, n_inputs_available, "
            "n_outcomes, feasible FROM tradeup_pools WHERE route = 'standard'"
        ).fetchall()
    }

    # Mil-Spec in, Restricted out, with 2 outcomes.
    assert pools[("set-full", "Mil-Spec Grade")] == ("Restricted", 2, 2, True)
    # Restricted in, Classified out, 1 outcome: a guaranteed hit.
    assert pools[("set-full", "Restricted")] == ("Classified", 2, 1, True)
    assert pools[("set-full", "Classified")] == ("Covert", 1, 2, True)


def test_a_collection_with_no_next_rarity_is_invalid_not_absent(seeded):
    """The pool is recorded as infeasible with a reason.

    Those inputs are genuinely invalid in game, and Phase 1 needs to know that
    rather than find the collection missing.
    """
    cfg, con = seeded
    build_universe(cfg, con)

    output_rarity, feasible, reason = con.execute(
        "SELECT output_rarity, feasible, reason FROM tradeup_pools "
        "WHERE collection_id = 'set-dead-end' AND route = 'standard'"
    ).fetchall()[0]
    assert feasible is False
    assert output_rarity == "Restricted"
    assert "no Restricted skin" in reason
    assert "invalid" in reason


def test_covert_has_no_standard_pool_but_keeps_a_reason(seeded):
    cfg, con = seeded
    build_universe(cfg, con)
    feasible, reason = con.execute(
        "SELECT feasible, reason FROM tradeup_pools "
        "WHERE collection_id = 'set-full' AND input_rarity = 'Covert' "
        "AND route = 'standard'"
    ).fetchall()[0]
    assert feasible is False
    assert "knife/glove" in reason


def test_collection_with_no_weapon_skins_produces_no_pool(seeded):
    cfg, con = seeded
    build_universe(cfg, con)
    rows = con.execute(
        "SELECT COUNT(*) FROM tradeup_pools WHERE collection_id = 'set-stickers'"
    ).fetchall()
    assert rows[0][0] == 0


# ---- outcomes -------------------------------------------------------------

def test_outcome_probabilities_are_one_over_k(seeded):
    cfg, con = seeded
    build_universe(cfg, con)

    rows = con.execute(
        "SELECT outcome_skin_id, uniform_prob FROM tradeup_outcomes "
        "WHERE collection_id = 'set-full' AND input_rarity = 'Mil-Spec Grade' "
        "AND route = 'standard' ORDER BY outcome_skin_id"
    ).fetchall()
    assert [r[0] for r in rows] == ["full-re-1", "full-re-2"]
    assert all(r[1] == pytest.approx(0.5) for r in rows)


def test_single_outcome_pool_is_a_guaranteed_hit(seeded):
    cfg, con = seeded
    build_universe(cfg, con)
    rows = con.execute(
        "SELECT outcome_skin_id, uniform_prob FROM tradeup_outcomes "
        "WHERE collection_id = 'set-full' AND input_rarity = 'Restricted'"
    ).fetchall()
    assert rows == [("full-cl-1", pytest.approx(1.0))]


def test_outcomes_carry_their_own_float_range(seeded):
    """Each outcome needs its own range, because each gets its own float."""
    cfg, con = seeded
    build_universe(cfg, con)
    ranges = {
        row[0]: (row[1], row[2])
        for row in con.execute(
            "SELECT outcome_skin_id, min_float, max_float FROM tradeup_outcomes "
            "WHERE collection_id = 'set-full' AND input_rarity = 'Mil-Spec Grade'"
        ).fetchall()
    }
    assert ranges["full-re-1"] == (0.00, 0.50)
    assert ranges["full-re-2"] == (0.10, 0.70)


def test_probabilities_sum_to_one_in_every_pool(seeded):
    """build_universe asserts this; the test pins that the guard exists."""
    cfg, con = seeded
    build_universe(cfg, con)
    bad = con.execute(
        "SELECT collection_id, route, input_rarity, SUM(uniform_prob) "
        "FROM tradeup_outcomes GROUP BY 1, 2, 3 "
        "HAVING ABS(SUM(uniform_prob) - 1.0) > 1e-9"
    ).fetchall()
    assert bad == []


def test_a_miscounted_k_is_caught(seeded):
    """The invariant is what stands between a bad join and a wrong EV."""
    cfg, con = seeded
    build_universe(cfg, con)
    check_outcome_probabilities(con)

    # Corrupt one pool the way a miscounted k_c or a fanned-out join would:
    # two outcomes at 0.4 each sum to 0.8, not 1.
    con.execute(
        "UPDATE tradeup_outcomes SET uniform_prob = 0.4 "
        "WHERE collection_id = 'set-full' AND input_rarity = 'Mil-Spec Grade'"
    )
    with pytest.raises(AssertionError, match="do not sum to 1"):
        check_outcome_probabilities(con)


# ---- knife/glove route ----------------------------------------------------

def test_knife_pool_comes_from_the_linked_case(seeded):
    cfg, con = seeded
    build_universe(cfg, con)

    n_outcomes, feasible = con.execute(
        "SELECT n_outcomes, feasible FROM tradeup_pools "
        "WHERE collection_id = 'set-full' AND route = 'knife_glove'"
    ).fetchall()[0]
    assert feasible is True
    assert n_outcomes == 2

    outcomes = con.execute(
        "SELECT outcome_skin_id, uniform_prob FROM tradeup_outcomes "
        "WHERE route = 'knife_glove' ORDER BY outcome_skin_id"
    ).fetchall()
    assert [o[0] for o in outcomes] == ["knife-1", "knife-2"]
    assert all(o[1] == pytest.approx(0.5) for o in outcomes)


def test_knife_route_only_exists_for_collections_with_covert(seeded):
    cfg, con = seeded
    build_universe(cfg, con)
    collections = {
        row[0]
        for row in con.execute(
            "SELECT collection_id FROM tradeup_pools WHERE route = 'knife_glove'"
        ).fetchall()
    }
    assert collections == {"set-full"}


# ---- pricing universe -----------------------------------------------------

def test_pricing_universe_covers_inputs_and_outcomes_with_roles(seeded):
    cfg, con = seeded
    build_universe(cfg, con)

    rows = {
        row[0]: row[1]
        for row in con.execute(
            "SELECT market_hash_name, role FROM pricing_universe"
        ).fetchall()
    }

    # Mil-Spec is an input only (nothing trades up INTO Mil-Spec here).
    assert rows["full-ms-1 (Field-Tested)"] == "input"
    # Restricted is both: an outcome of Mil-Spec and an input to Classified.
    assert rows["full-re-1 (Field-Tested)"] == "both"
    # Covert is an outcome only: the standard route cannot use it as an input.
    assert rows["full-co-1 (Field-Tested)"] == "outcome"


def test_dead_end_collection_contributes_nothing_to_pricing(seeded):
    """An invalid input is not worth a price."""
    cfg, con = seeded
    build_universe(cfg, con)
    names = pricing_names(con)
    assert not any("dead-ms-1" in name for name in names)


def test_knife_names_are_excluded_when_the_route_is_off(seeded):
    cfg, con = seeded
    assert cfg.universe["include_knife_glove_route"] is False
    build_universe(cfg, con)
    assert not any("knife-" in name for name in pricing_names(con))


def test_knife_names_appear_when_the_route_is_enabled(seeded, monkeypatch):
    cfg, con = seeded
    monkeypatch.setitem(cfg.universe, "include_knife_glove_route", True)
    build_universe(cfg, con)
    names = pricing_names(con)
    assert "knife-1 (Field-Tested)" in names
    assert "knife-2 (Field-Tested)" in names


def test_stattrak_is_included_per_config(seeded):
    cfg, con = seeded
    assert cfg.universe["variants"]["stattrak"] is True
    build_universe(cfg, con)
    names = pricing_names(con)
    assert "StatTrak full-ms-1 (Field-Tested)" in names


def test_variants_can_be_narrowed_by_config(seeded, monkeypatch):
    cfg, con = seeded
    monkeypatch.setitem(cfg.universe["variants"], "stattrak", False)
    build_universe(cfg, con)
    assert not any(name.startswith("StatTrak") for name in pricing_names(con))


def test_input_rarities_bound_the_universe(seeded, monkeypatch):
    cfg, con = seeded
    monkeypatch.setitem(cfg.universe, "input_rarities", ["Classified"])
    build_universe(cfg, con)
    names = pricing_names(con)
    # Classified inputs and their Covert outcomes, nothing below.
    assert "full-cl-1 (Field-Tested)" in names
    assert "full-co-1 (Field-Tested)" in names
    assert "full-ms-1 (Field-Tested)" not in names


def test_outcomes_of_out_of_scope_pools_do_not_leak_in(seeded, monkeypatch):
    """The rarity filter has to apply to the outcome side as well.

    Restricting inputs to Classified must not pull in the Restricted outcomes
    of the out-of-scope Mil-Spec pool. Without the filter on the outcome CTE it
    did, which on the real data added 737 Industrial Grade names worth cents,
    each costing a Steam request.
    """
    cfg, con = seeded
    monkeypatch.setitem(cfg.universe, "input_rarities", ["Classified"])
    build_universe(cfg, con)
    names = set(pricing_names(con))

    # full-re-* are outcomes of the Mil-Spec pool only, which is out of scope.
    assert "full-re-1 (Field-Tested)" not in names
    assert "full-re-2 (Field-Tested)" not in names
    # Only the Classified inputs and their Covert outcomes survive.
    assert names >= {
        "full-cl-1 (Field-Tested)",
        "full-co-1 (Field-Tested)",
        "full-co-2 (Field-Tested)",
    }
    rarities = {
        row[0]
        for row in con.execute("SELECT DISTINCT rarity FROM pricing_universe").fetchall()
    }
    assert rarities == {"Classified", "Covert"}


def test_build_universe_requires_metadata(tmp_path, monkeypatch):
    load_config.cache_clear()
    cfg = load_config()
    monkeypatch.setattr(
        type(cfg), "database", property(lambda self: tmp_path / "empty.duckdb")
    )
    con = db.connect(cfg.database)
    with pytest.raises(RuntimeError, match="ingest-metadata"):
        build_universe(cfg, con)
    con.close()
    load_config.cache_clear()
