"""Contract math, tested against the worked examples in docs/SCOPE.md.

CLAUDE.md requires these to pass before any market data is touched: if the odds
or the float formula are wrong, every number downstream is wrong in a way no
amount of price data reveals.
"""

from __future__ import annotations

import math

import pytest

from cs2skins.contracts import (
    InputSkin,
    LEGAL_INPUT_MIXES,
    Outcome,
    OutcomeSkin,
    Route,
    Variant,
    average_normalized_float,
    collection_shares,
    enumerate_outcomes,
    float_headroom,
    normalize_float,
    outcome_probabilities,
    output_variant,
    project_output_float,
    target_rarity,
    validate_inputs,
)
from cs2skins.rarity import next_rarity, reachable_wears, wear_tier


# ---- the SCOPE.md odds example -------------------------------------------

def test_scope_worked_example_nine_plus_one():
    """SCOPE.md: 9 inputs from a 1-outcome collection plus 1 from a 3-outcome
    collection gives 90% to the single skin and 3.33% to each of the other three.
    """
    probabilities = outcome_probabilities(
        input_counts={"collection_a": 9, "collection_b": 1},
        outcomes_by_collection={
            "collection_a": ["a1"],
            "collection_b": ["b1", "b2", "b3"],
        },
        total_inputs=10,
    )

    assert probabilities["a1"] == pytest.approx(0.90)
    for skin_id in ("b1", "b2", "b3"):
        assert probabilities[skin_id] == pytest.approx(1 / 30)
    assert sum(probabilities.values()) == pytest.approx(1.0)


def test_single_collection_odds_are_uniform():
    """A 10-from-one-collection contract is 1/k for each outcome."""
    probabilities = outcome_probabilities(
        {"c": 10}, {"c": ["x1", "x2", "x3", "x4"]}, total_inputs=10
    )
    assert len(probabilities) == 4
    assert all(p == pytest.approx(0.25) for p in probabilities.values())


def test_knife_route_uses_five_inputs():
    probabilities = outcome_probabilities(
        {"c": 5}, {"c": ["knife1", "knife2"]}, total_inputs=5
    )
    assert probabilities["knife1"] == pytest.approx(0.5)
    assert Route.KNIFE_GLOVE.input_count == 5
    assert Route.STANDARD.input_count == 10


def test_probabilities_always_sum_to_one():
    probabilities = outcome_probabilities(
        {"a": 3, "b": 5, "c": 2},
        {"a": ["a1", "a2"], "b": ["b1"], "c": ["c1", "c2", "c3", "c4", "c5"]},
        total_inputs=10,
    )
    assert sum(probabilities.values()) == pytest.approx(1.0)
    assert probabilities["b1"] == pytest.approx(0.5)
    assert probabilities["a1"] == pytest.approx(0.15)
    assert probabilities["c1"] == pytest.approx(0.04)


def test_collection_with_no_outcome_is_rejected_not_reweighted():
    """A collection with no skin at the target rarity makes the input invalid.

    Quietly dropping it would change every other probability, so it raises.
    """
    with pytest.raises(ValueError, match="no skin at the target rarity"):
        outcome_probabilities(
            {"good": 9, "dead_end": 1},
            {"good": ["g1"], "dead_end": []},
            total_inputs=10,
        )


def test_input_counts_must_match_total():
    with pytest.raises(ValueError, match="expected 10"):
        outcome_probabilities({"a": 9}, {"a": ["a1"]}, total_inputs=10)


def test_shares_are_per_input_not_per_outcome():
    """The post-Oct-2025 model weights by INPUT count.

    The old "ballot per outcome" model would have given the 3-outcome
    collection three times the weight; it must not.
    """
    shares = collection_shares({"one_outcome": 9, "three_outcomes": 1}, 10)
    assert shares["one_outcome"] == pytest.approx(0.9)
    assert shares["three_outcomes"] == pytest.approx(0.1)


def test_same_skin_in_two_collections_sums():
    probabilities = outcome_probabilities(
        {"a": 5, "b": 5}, {"a": ["shared"], "b": ["shared"]}, total_inputs=10
    )
    assert probabilities["shared"] == pytest.approx(1.0)


# ---- float normalization -------------------------------------------------

def test_normalize_float_maps_range_to_unit_interval():
    assert normalize_float(0.0, 0.0, 1.0) == pytest.approx(0.0)
    assert normalize_float(1.0, 0.0, 1.0) == pytest.approx(1.0)
    assert normalize_float(0.5, 0.0, 1.0) == pytest.approx(0.5)
    # A skin capped at 0.08 to 1.00: its lowest achievable float normalizes to 0.
    assert normalize_float(0.08, 0.08, 1.00) == pytest.approx(0.0)
    assert normalize_float(0.54, 0.08, 1.00) == pytest.approx(0.5)


def test_the_same_raw_float_normalizes_differently_on_two_skins():
    """The point of the 22 Oct 2025 change: input float CAPS matter.

    0.10 is an excellent input on a skin whose range starts at 0.08 and a
    mediocre one on a skin whose range starts at 0.00.
    """
    narrow = normalize_float(0.10, 0.08, 1.00)
    wide = normalize_float(0.10, 0.00, 0.80)
    assert narrow < wide
    assert narrow == pytest.approx(0.02 / 0.92)
    assert wide == pytest.approx(0.125)


def test_scope_float_example_tight_cap_is_a_worse_input_than_it_looks():
    """SCOPE.md's worked example: a 0.01 float on a skin capped at 0.00 to 0.08
    normalizes to 0.125, which is a WORSE input than a 0.05 float on a 0.00 to
    1.00 skin (0.05). Tightly capped skins that look Factory New contribute far
    less than their raw float suggests."""
    tight = normalize_float(0.01, 0.00, 0.08)
    loose = normalize_float(0.05, 0.00, 1.00)
    assert tight == pytest.approx(0.125)
    assert loose == pytest.approx(0.05)
    assert tight > loose  # higher normalized float = worse input


def test_raw_average_and_normalized_average_differ():
    """Averaging raw floats is the pre-October-2025 formula and is wrong."""
    inputs = [
        InputSkin("s1", "c", "Mil-Spec Grade", 0.10, 0.08, 1.00),
        InputSkin("s2", "c", "Mil-Spec Grade", 0.10, 0.00, 0.80),
    ]
    raw_average = sum(i.float_value for i in inputs) / len(inputs)
    w = average_normalized_float(inputs)
    assert raw_average == pytest.approx(0.10)
    assert w == pytest.approx((0.02 / 0.92 + 0.125) / 2)
    assert w != pytest.approx(raw_average)


def test_normalize_rejects_out_of_range_float():
    with pytest.raises(ValueError, match="outside the range"):
        normalize_float(0.01, 0.08, 1.00)


def test_degenerate_range_normalizes_to_zero():
    """Vanilla knives have no float range; they must not divide by zero."""
    assert normalize_float(0.0, 0.5, 0.5) == 0.0


def test_project_output_float_gives_each_outcome_its_own_float():
    w = 0.25
    assert project_output_float(w, 0.00, 1.00) == pytest.approx(0.25)
    assert project_output_float(w, 0.00, 0.08) == pytest.approx(0.02)
    assert project_output_float(w, 0.10, 0.70) == pytest.approx(0.25)
    assert project_output_float(w, 0.14, 0.65) == pytest.approx(0.2675)


def test_one_contract_can_yield_different_wear_tiers():
    """SCOPE.md: one contract can be Factory New on one outcome and
    Field-Tested on another, so each outcome is priced at its own tier."""
    w = 0.25
    fn_outcome = project_output_float(w, 0.00, 0.08)
    ft_outcome = project_output_float(w, 0.10, 0.70)
    assert wear_tier(fn_outcome) == "Factory New"
    assert wear_tier(ft_outcome) == "Field-Tested"


def test_project_rejects_w_outside_unit_interval():
    with pytest.raises(ValueError, match="outside"):
        project_output_float(1.5, 0.0, 1.0)


def test_input_float_outside_its_range_is_rejected_at_construction():
    with pytest.raises(ValueError, match="outside the skin's range"):
        InputSkin("s", "c", "Mil-Spec Grade", 0.01, 0.08, 1.00)


# ---- wear tiers ----------------------------------------------------------

@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0.000, "Factory New"),
        (0.069, "Factory New"),
        (0.070, "Minimal Wear"),
        (0.149, "Minimal Wear"),
        (0.150, "Field-Tested"),
        (0.379, "Field-Tested"),
        (0.380, "Well-Worn"),
        (0.449, "Well-Worn"),
        (0.450, "Battle-Scarred"),
        (1.000, "Battle-Scarred"),
    ],
)
def test_wear_tier_boundaries(value, expected):
    """Boundaries from SCOPE.md: FN < 0.07, MW 0.07-0.15, FT 0.15-0.38,
    WW 0.38-0.45, BS 0.45+. Price is a step function of this."""
    assert wear_tier(value) == expected


def test_float_headroom_measures_distance_to_nearest_boundary():
    assert float_headroom(0.0699) == pytest.approx(0.0001, abs=1e-9)
    assert float_headroom(0.0701) == pytest.approx(0.0001, abs=1e-9)
    # Mid-FT is far from any boundary.
    assert float_headroom(0.265) == pytest.approx(0.115)


def test_reachable_wears_respects_the_float_cap():
    # An AK-47 Redline is capped at 0.10 to 0.70, so Factory New is impossible.
    assert reachable_wears(0.10, 0.70) == [
        "Minimal Wear",
        "Field-Tested",
        "Well-Worn",
        "Battle-Scarred",
    ]
    # A knife capped at 0.00 to 0.08 can only be FN or MW.
    assert reachable_wears(0.00, 0.08) == ["Factory New", "Minimal Wear"]


# ---- rarity ladder -------------------------------------------------------

def test_rarity_ladder_steps_one_at_a_time():
    assert next_rarity("Consumer Grade") == "Industrial Grade"
    assert next_rarity("Mil-Spec Grade") == "Restricted"
    assert next_rarity("Classified") == "Covert"


def test_covert_has_no_next_rarity_on_the_weapon_ladder():
    assert next_rarity("Covert") is None


def test_target_rarity_raises_above_covert():
    inputs = [
        InputSkin(f"s{i}", "c", "Covert", 0.2, 0.0, 1.0) for i in range(10)
    ]
    with pytest.raises(ValueError, match="knife/glove"):
        target_rarity(inputs, Route.STANDARD)


# ---- validation ----------------------------------------------------------

def _inputs(n: int, rarity: str = "Mil-Spec Grade", variant: Variant = Variant.NORMAL):
    return [
        InputSkin(f"s{i}", "c", rarity, 0.2, 0.0, 1.0, variant) for i in range(n)
    ]


def test_standard_contract_needs_ten_inputs():
    validate_inputs(_inputs(10))
    with pytest.raises(ValueError, match="needs 10 inputs"):
        validate_inputs(_inputs(9))


def test_knife_route_needs_five_covert_inputs():
    validate_inputs(_inputs(5, "Covert"), Route.KNIFE_GLOVE)
    with pytest.raises(ValueError, match="5 Covert inputs"):
        validate_inputs(_inputs(5, "Classified"), Route.KNIFE_GLOVE)


def test_inputs_must_share_a_rarity():
    mixed = _inputs(9) + [InputSkin("odd", "c", "Restricted", 0.2, 0.0, 1.0)]
    with pytest.raises(ValueError, match="one rarity"):
        validate_inputs(mixed)


def test_stattrak_cannot_be_mixed():
    mixed = _inputs(9) + [
        InputSkin("st", "c", "Mil-Spec Grade", 0.2, 0.0, 1.0, Variant.STATTRAK)
    ]
    with pytest.raises(ValueError, match="illegal variant mix"):
        validate_inputs(mixed)


def test_souvenir_and_normal_may_be_mixed_since_may_2026():
    mixed = _inputs(9) + [
        InputSkin("sv", "c", "Mil-Spec Grade", 0.2, 0.0, 1.0, Variant.SOUVENIR)
    ]
    validate_inputs(mixed)
    assert frozenset({Variant.NORMAL, Variant.SOUVENIR}) in LEGAL_INPUT_MIXES


def test_souvenir_attributes_are_stripped_from_the_output():
    souvenirs = _inputs(10, variant=Variant.SOUVENIR)
    assert output_variant(souvenirs) is Variant.NORMAL


def test_stattrak_in_stattrak_out():
    assert output_variant(_inputs(10, variant=Variant.STATTRAK)) is Variant.STATTRAK


# ---- end to end ----------------------------------------------------------

def test_enumerate_outcomes_end_to_end():
    """The SCOPE.md example, assembled: 9 + 1 inputs, per-outcome floats."""
    inputs = [
        InputSkin(f"a{i}", "collection_a", "Mil-Spec Grade", 0.15, 0.00, 0.50)
        for i in range(9)
    ] + [
        InputSkin("b0", "collection_b", "Mil-Spec Grade", 0.15, 0.00, 0.50)
    ]
    pool = {
        "collection_a": [
            OutcomeSkin("a_out", "collection_a", "Restricted", 0.00, 0.80)
        ],
        "collection_b": [
            OutcomeSkin("b_out1", "collection_b", "Restricted", 0.00, 0.08),
            OutcomeSkin("b_out2", "collection_b", "Restricted", 0.10, 0.70),
            OutcomeSkin("b_out3", "collection_b", "Restricted", 0.00, 1.00),
        ],
    }

    outcomes = enumerate_outcomes(inputs, pool)

    assert len(outcomes) == 4
    assert sum(o.probability for o in outcomes) == pytest.approx(1.0)

    by_id = {o.skin_id: o for o in outcomes}
    assert by_id["a_out"].probability == pytest.approx(0.9)
    assert by_id["b_out1"].probability == pytest.approx(1 / 30)

    # Every input is at normalized 0.30, so w = 0.30.
    assert by_id["a_out"].float_value == pytest.approx(0.30 * 0.80)
    assert by_id["b_out1"].float_value == pytest.approx(0.30 * 0.08)
    assert by_id["b_out2"].float_value == pytest.approx(0.10 + 0.30 * 0.60)

    # The same contract lands in three different wear tiers.
    assert by_id["b_out1"].wear == "Factory New"
    assert by_id["b_out2"].wear == "Field-Tested"
    assert by_id["a_out"].wear == "Field-Tested"
    assert by_id["b_out3"].wear == "Field-Tested"

    # Outcomes come back most likely first, which is the order a ranking wants.
    assert outcomes[0].skin_id == "a_out"
    assert all(isinstance(o, Outcome) for o in outcomes)
    assert all(math.isfinite(o.float_headroom) for o in outcomes)
