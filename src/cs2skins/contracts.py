"""Trade-up contract mechanics: outcome odds and the output float.

Pure functions only. No database, no network, no config. Everything here is
testable against the worked examples in docs/SCOPE.md, and tests/test_contracts.py
does exactly that.

Two things about a contract are deterministic and one is random:

  * the set of possible outputs is fixed by the input collections,
  * the output float for each possible output is fixed by the input floats,
  * only which output you get is random.

Rules as of November 2026. The float normalization and the 5-Covert knife route
both date from 22 Oct 2025; anything written before then describes a different
system.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum

from .rarity import WEAR_BOUNDARIES, next_rarity, wear_tier

# Float ranges narrower than this are treated as degenerate (vanilla knives and
# a few skins with a single achievable float).
FLOAT_RANGE_EPSILON = 1e-12


class Route(str, Enum):
    """Contract routes, which differ in input count and in output pool."""

    STANDARD = "standard"          # 10 inputs -> 1 skin one rarity higher
    KNIFE_GLOVE = "knife_glove"    # 5 Covert inputs -> 1 knife/glove from a case

    @property
    def input_count(self) -> int:
        return 10 if self is Route.STANDARD else 5


class Variant(str, Enum):
    """Item variants. StatTrak cannot be mixed with anything.

    Since 21 May 2026 souvenir skins are legal inputs; their souvenir attributes
    are stripped, so the output is always NORMAL regardless of the inputs.
    """

    NORMAL = "normal"
    STATTRAK = "stattrak"
    SOUVENIR = "souvenir"


# Each frozenset is a legal mix of input variants for a single contract.
LEGAL_INPUT_MIXES: tuple[frozenset[Variant], ...] = (
    frozenset({Variant.NORMAL}),
    frozenset({Variant.STATTRAK}),
    frozenset({Variant.SOUVENIR}),
    frozenset({Variant.NORMAL, Variant.SOUVENIR}),
)


@dataclass(frozen=True)
class InputSkin:
    """One contract input: a specific skin held at a specific float."""

    skin_id: str
    collection_id: str
    rarity: str
    float_value: float
    min_float: float
    max_float: float
    variant: Variant = Variant.NORMAL

    def __post_init__(self) -> None:
        if not self.min_float <= self.float_value <= self.max_float:
            raise ValueError(
                f"{self.skin_id}: float {self.float_value} is outside the skin's "
                f"range [{self.min_float}, {self.max_float}]"
            )


@dataclass(frozen=True)
class OutcomeSkin:
    """A possible output, as metadata: the float range is what the math needs."""

    skin_id: str
    collection_id: str
    rarity: str
    min_float: float
    max_float: float


@dataclass(frozen=True)
class Outcome:
    """One possible output of a contract, with its own projected float."""

    skin_id: str
    collection_id: str
    rarity: str
    probability: float
    float_value: float
    wear: str
    min_float: float
    max_float: float
    float_headroom: float


# ---- float math -----------------------------------------------------------

def normalize_float(float_value: float, min_float: float, max_float: float) -> float:
    """Map a float onto its own skin's range, giving a value in [0, 1].

        (f - min) / (max - min)

    This normalization is the 22 Oct 2025 change, and it is why input float
    caps matter as much as the float itself: the same raw float normalizes
    differently on two skins with different ranges. Never average raw floats.

    A degenerate range (min == max) has no meaningful position inside it and
    normalizes to 0.0.
    """
    span = max_float - min_float
    if span < FLOAT_RANGE_EPSILON:
        return 0.0
    if not min_float <= float_value <= max_float:
        raise ValueError(
            f"float {float_value} is outside the range [{min_float}, {max_float}]"
        )
    return (float_value - min_float) / span


def average_normalized_float(inputs: Sequence[InputSkin]) -> float:
    """The contract's w: the mean of the inputs' normalized floats."""
    if not inputs:
        raise ValueError("a contract needs at least one input")
    total = sum(
        normalize_float(i.float_value, i.min_float, i.max_float) for i in inputs
    )
    return total / len(inputs)


def project_output_float(w: float, min_float: float, max_float: float) -> float:
    """Map w onto one outcome's range: min_j + w * (max_j - min_j).

    Every outcome gets its own float from the same w, so one contract can yield
    Factory New on one outcome and Field-Tested on another.
    """
    if not 0.0 <= w <= 1.0:
        raise ValueError(f"normalized float w is outside [0, 1]: {w}")
    return min_float + w * (max_float - min_float)


def float_headroom(float_value: float) -> float:
    """Distance from the nearest wear boundary.

    Small headroom means the wear projection, and so the price, is fragile to a
    slightly different input.
    """
    return min(abs(float_value - b) for b in WEAR_BOUNDARIES)


# ---- outcome odds ---------------------------------------------------------

def collection_shares(
    input_counts: Mapping[str, int], total_inputs: int | None = None
) -> dict[str, float]:
    """P(collection) = n_c / N, the first step of the two-step draw."""
    counts = {c: int(n) for c, n in input_counts.items() if n > 0}
    if not counts:
        raise ValueError("no inputs")
    if any(n < 0 for n in input_counts.values()):
        raise ValueError(f"negative input count in {dict(input_counts)}")
    n = total_inputs if total_inputs is not None else sum(counts.values())
    if n <= 0:
        raise ValueError(f"total_inputs must be positive, got {n}")
    if sum(counts.values()) != n:
        raise ValueError(
            f"input counts sum to {sum(counts.values())}, expected {n}"
        )
    return {c: cnt / n for c, cnt in counts.items()}


def outcome_probabilities(
    input_counts: Mapping[str, int],
    outcomes_by_collection: Mapping[str, Sequence[str]],
    total_inputs: int | None = None,
) -> dict[str, float]:
    """P(outcome j in collection c) = (n_c / N) * (1 / k_c).

    Two-step draw: pick a collection in proportion to its share of the inputs,
    then pick uniformly among that collection's skins at the target rarity.

    A collection with no skin at the target rarity cannot produce an output, so
    its inputs are invalid. Passing one raises rather than silently reweighting,
    because dropping it quietly would change every other probability.

    This is the post-October-2025 per-input model that SCOPE.md adopts as a
    working assumption. Older CS:GO guides describe a "ballot per outcome" model
    in which collections with more outcomes carried more weight. Confirming the
    current model empirically is an open question, and the shape of this
    function is exactly what a chi-square test on real contracts would check.

    Probabilities are keyed by outcome skin_id. If one skin_id appears in two
    input collections its contributions are summed.
    """
    shares = collection_shares(input_counts, total_inputs)

    invalid = [c for c in shares if not outcomes_by_collection.get(c)]
    if invalid:
        raise ValueError(
            "these input collections have no skin at the target rarity and are "
            f"therefore invalid inputs: {sorted(invalid)}"
        )

    probabilities: dict[str, float] = defaultdict(float)
    for collection, share in shares.items():
        outcomes = outcomes_by_collection[collection]
        per_outcome = share / len(outcomes)
        for skin_id in outcomes:
            probabilities[skin_id] += per_outcome
    return dict(probabilities)


# ---- whole-contract assembly ---------------------------------------------

def validate_inputs(
    inputs: Sequence[InputSkin], route: Route = Route.STANDARD
) -> None:
    """Raise if this set of inputs is not a legal contract.

    Checks the count, that every input is the same rarity, that the variant mix
    is legal, and for the knife/glove route that the rarity is Covert.
    """
    if len(inputs) != route.input_count:
        raise ValueError(
            f"{route.value} contract needs {route.input_count} inputs, "
            f"got {len(inputs)}"
        )

    rarities = {i.rarity for i in inputs}
    if len(rarities) > 1:
        raise ValueError(f"all inputs must share one rarity, got {sorted(rarities)}")

    mix = {i.variant for i in inputs}
    if frozenset(mix) not in LEGAL_INPUT_MIXES:
        raise ValueError(
            f"illegal variant mix {sorted(v.value for v in mix)}; StatTrak items "
            "cannot be combined with normal or souvenir items"
        )

    if route is Route.KNIFE_GLOVE and rarities != {"Covert"}:
        raise ValueError(
            f"the knife/glove route takes 5 Covert inputs, got {sorted(rarities)}"
        )


def output_variant(inputs: Sequence[InputSkin]) -> Variant:
    """The variant of the output.

    StatTrak in, StatTrak out. Souvenir attributes are stripped as of
    21 May 2026, so souvenir inputs produce a normal skin.
    """
    return (
        Variant.STATTRAK
        if any(i.variant is Variant.STATTRAK for i in inputs)
        else Variant.NORMAL
    )


def target_rarity(inputs: Sequence[InputSkin], route: Route = Route.STANDARD) -> str:
    """The rarity the contract outputs."""
    rarity = inputs[0].rarity
    if route is Route.KNIFE_GLOVE:
        # The rare pool sits above the weapon ladder; the API labels knives
        # Covert and gloves Extraordinary, so the pool itself defines rarity.
        return "rare_pool"
    nxt = next_rarity(rarity)
    if nxt is None:
        raise ValueError(
            f"{rarity} has no next rarity on the weapon ladder; above Covert the "
            "only route is the 5-input knife/glove contract"
        )
    return nxt


def enumerate_outcomes(
    inputs: Sequence[InputSkin],
    outcome_pool: Mapping[str, Sequence[OutcomeSkin]],
    route: Route = Route.STANDARD,
) -> list[Outcome]:
    """The full outcome distribution of one contract.

    `outcome_pool` maps a collection_id to the skins it can produce at the
    target rarity. For the knife/glove route it maps a collection_id to that
    collection's case rare pool.

    Returns one Outcome per possible output, each with its own probability,
    projected float, wear tier and headroom. Probabilities sum to 1.
    """
    validate_inputs(inputs, route)

    counts: dict[str, int] = defaultdict(int)
    for item in inputs:
        counts[item.collection_id] += 1

    ids_by_collection = {
        c: [o.skin_id for o in outcome_pool.get(c, ())] for c in counts
    }
    probabilities = outcome_probabilities(
        counts, ids_by_collection, total_inputs=route.input_count
    )

    w = average_normalized_float(inputs)

    outcomes: list[Outcome] = []
    for collection in counts:
        for skin in outcome_pool[collection]:
            projected = project_output_float(w, skin.min_float, skin.max_float)
            outcomes.append(
                Outcome(
                    skin_id=skin.skin_id,
                    collection_id=skin.collection_id,
                    rarity=skin.rarity,
                    probability=probabilities[skin.skin_id],
                    float_value=projected,
                    wear=wear_tier(projected),
                    min_float=skin.min_float,
                    max_float=skin.max_float,
                    float_headroom=float_headroom(projected),
                )
            )
    outcomes.sort(key=lambda o: (-o.probability, o.skin_id))
    return outcomes
