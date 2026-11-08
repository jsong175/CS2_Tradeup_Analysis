"""Build the contract universe and the pricing universe from metadata.

The contract universe answers "what contracts exist at all", which is pure
metadata and needs no prices. For every (collection, input rarity) pair it
records how many input skins the collection has, how many outcomes it has at the
next rarity (k_c), and whether the pool is feasible. A collection with no skin
at the next rarity cannot produce an output, so its inputs are invalid; those
pools are kept with feasible = false and a reason, because the fact that they
are invalid is itself something Phase 1 needs to know.

The pricing universe is the set of market_hash_names the price pipeline must
fetch: every item that can be an input, plus every item that can come out.
Its size drives how long a Steam pass takes, so it is config-bounded.
"""

from __future__ import annotations

from dataclasses import dataclass

import duckdb

from .config import Config
from .contracts import Route
from .db import scalar
from .http import utcnow
from .rarity import WEAPON_RARITY_LADDER, next_rarity


@dataclass
class UniverseReport:
    collections: int = 0
    pools: int = 0
    feasible_pools: int = 0
    outcomes: int = 0
    knife_pools: int = 0
    pricing_names: int = 0
    phase_ambiguous_names: int = 0
    notes: list[str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.notes is None:
            self.notes = []

    def summary(self) -> str:
        return (
            f"{self.feasible_pools}/{self.pools} feasible pools across "
            f"{self.collections} collections, {self.outcomes} outcome rows, "
            f"{self.pricing_names} names to price "
            f"({self.phase_ambiguous_names} phase-ambiguous)"
        )


def build_rarity_counts(con: duckdb.DuckDBPyConnection) -> int:
    """k_c for every (collection, rarity): the second-step denominator."""
    con.execute("DELETE FROM collection_rarity_counts")
    con.execute(
        """
        INSERT INTO collection_rarity_counts
        SELECT collection_id, rarity, rarity_rank, COUNT(*) AS n_skins
        FROM collection_skins
        GROUP BY collection_id, rarity, rarity_rank
        """
    )
    return int(
        scalar(con, "SELECT COUNT(*) FROM collection_rarity_counts")
    )


def build_tradeup_pools(con: duckdb.DuckDBPyConnection, report: UniverseReport) -> None:
    """One row per (collection, route, input rarity), feasible or not."""
    con.execute("DELETE FROM tradeup_pools")
    con.execute("DELETE FROM tradeup_outcomes")

    counts = {
        (row[0], row[1]): row[2]
        for row in con.execute(
            "SELECT collection_id, rarity, n_skins FROM collection_rarity_counts"
        ).fetchall()
    }
    collection_ids = sorted({cid for cid, _ in counts})
    report.collections = len(collection_ids)

    pool_rows: list[tuple] = []
    for collection_id in collection_ids:
        for input_rarity in WEAPON_RARITY_LADDER:
            n_inputs = counts.get((collection_id, input_rarity), 0)
            if n_inputs == 0:
                continue  # the collection has nothing to put in at this rarity

            output_rarity = next_rarity(input_rarity)
            if output_rarity is None:
                reason = (
                    "Covert is the top of the weapon ladder; the only route above "
                    "it is the 5-input knife/glove contract"
                )
                pool_rows.append(
                    (collection_id, Route.STANDARD.value, input_rarity, None,
                     n_inputs, 0, False, reason)
                )
                continue

            n_outcomes = counts.get((collection_id, output_rarity), 0)
            feasible = n_outcomes > 0
            reason = (
                None
                if feasible
                else f"collection has no {output_rarity} skin, so these inputs are invalid"
            )
            pool_rows.append(
                (collection_id, Route.STANDARD.value, input_rarity, output_rarity,
                 n_inputs, n_outcomes, feasible, reason)
            )

    con.executemany(
        """
        INSERT INTO tradeup_pools (
            collection_id, route, input_rarity, output_rarity,
            n_inputs_available, n_outcomes, feasible, reason
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        pool_rows,
    )

    # Outcome sets for the feasible standard pools. uniform_prob is 1 / k_c,
    # the within-collection half of the two-step draw; the collection share is
    # contract-specific and so belongs to Phase 1, not here.
    con.execute(
        """
        INSERT INTO tradeup_outcomes
        SELECT
            p.collection_id,
            p.route,
            p.input_rarity,
            cs.skin_id          AS outcome_skin_id,
            cs.rarity           AS outcome_rarity,
            s.min_float,
            s.max_float,
            1.0 / p.n_outcomes  AS uniform_prob
        FROM tradeup_pools p
        JOIN collection_skins cs
          ON cs.collection_id = p.collection_id
         AND cs.rarity = p.output_rarity
        JOIN skins s ON s.skin_id = cs.skin_id
        WHERE p.feasible AND p.route = 'standard'
        """
    )


def build_knife_glove_pools(
    con: duckdb.DuckDBPyConnection, report: UniverseReport
) -> None:
    """The 5-Covert route: output pool is the case's knives and gloves.

    A collection can link to several crates and a crate to several collections
    (the old map collections share one case), so the pool is the union of the
    rare pools of every crate linked to the collection.
    """
    con.execute(
        """
        INSERT INTO tradeup_pools (
            collection_id, route, input_rarity, output_rarity,
            n_inputs_available, n_outcomes, feasible, reason
        )
        WITH covert AS (
            SELECT collection_id, n_skins
            FROM collection_rarity_counts
            WHERE rarity = 'Covert'
        ),
        pool AS (
            SELECT cc.collection_id, COUNT(DISTINCT rp.skin_id) AS n_outcomes
            FROM collection_crates cc
            JOIN crate_rare_pool rp USING (crate_id)
            GROUP BY cc.collection_id
        )
        SELECT
            c.collection_id,
            'knife_glove',
            'Covert',
            'rare_pool',
            c.n_skins,
            COALESCE(p.n_outcomes, 0),
            COALESCE(p.n_outcomes, 0) > 0,
            CASE WHEN COALESCE(p.n_outcomes, 0) > 0 THEN NULL
                 ELSE 'no crate linked to this collection has a knife or glove pool'
            END
        FROM covert c
        LEFT JOIN pool p USING (collection_id)
        """
    )

    con.execute(
        """
        INSERT INTO tradeup_outcomes
        WITH pool AS (
            SELECT DISTINCT cc.collection_id, rp.skin_id, rp.rarity
            FROM collection_crates cc
            JOIN crate_rare_pool rp USING (crate_id)
        )
        SELECT
            p.collection_id,
            'knife_glove',
            'Covert',
            pool.skin_id,
            pool.rarity,
            s.min_float,
            s.max_float,
            1.0 / p.n_outcomes
        FROM tradeup_pools p
        JOIN pool ON pool.collection_id = p.collection_id
        JOIN skins s ON s.skin_id = pool.skin_id
        WHERE p.route = 'knife_glove' AND p.feasible
        """
    )
    report.knife_pools = int(
        scalar(
            con,
            "SELECT COUNT(*) FROM tradeup_pools "
            "WHERE route = 'knife_glove' AND feasible"
)
    )


def build_pricing_universe(
    cfg: Config, con: duckdb.DuckDBPyConnection, report: UniverseReport
) -> None:
    """Every market_hash_name the price pipeline needs, with its role.

    An input name is any item whose skin sits in a feasible pool at an in-scope
    input rarity. An outcome name is any item whose skin is an outcome of a
    feasible pool. Many names are both.
    """
    universe = cfg.universe
    input_rarities = list(universe["input_rarities"])
    variants = [name for name, on in universe["variants"].items() if on]
    include_knife = bool(universe.get("include_knife_glove_route", False))

    if not variants:
        raise ValueError("config universe.variants has nothing enabled")

    routes = ["standard"] + (["knife_glove"] if include_knife else [])

    con.execute("DELETE FROM pricing_universe")
    con.execute(
        """
        INSERT INTO pricing_universe
        WITH scoped_pools AS (
            SELECT * FROM tradeup_pools
            WHERE feasible AND route IN (SELECT UNNEST(?::VARCHAR[]))
        ),
        -- Items usable as inputs: in a feasible pool, at an in-scope rarity.
        input_items AS (
            SELECT DISTINCT i.item_id, i.market_hash_name
            FROM scoped_pools p
            JOIN collection_skins cs
              ON cs.collection_id = p.collection_id AND cs.rarity = p.input_rarity
            JOIN items i ON i.skin_id = cs.skin_id
            WHERE p.input_rarity IN (SELECT UNNEST(?::VARCHAR[]))
              AND i.variant IN (SELECT UNNEST(?::VARCHAR[]))
              AND i.wear IS NOT NULL
        ),
        -- Items that can come out of an IN-SCOPE pool. The input_rarity filter
        -- has to be repeated here: without it the outcomes of out-of-scope
        -- pools leak in, and since Consumer and Industrial sit below the
        -- configured floor that quietly added several hundred names worth
        -- cents, each costing a Steam request.
        --
        -- Outputs are never souvenir: souvenir attributes are stripped as of
        -- 21 May 2026.
        outcome_items AS (
            SELECT DISTINCT i.item_id, i.market_hash_name
            FROM scoped_pools p
            JOIN tradeup_outcomes o
              ON o.collection_id = p.collection_id
             AND o.route = p.route
             AND o.input_rarity = p.input_rarity
            JOIN items i ON i.skin_id = o.outcome_skin_id
            WHERE p.input_rarity IN (SELECT UNNEST(?::VARCHAR[]))
              AND i.variant IN ('normal', 'stattrak')
              AND i.variant IN (SELECT UNNEST(?::VARCHAR[]))
        ),
        roles AS (
            SELECT item_id, market_hash_name, 'input' AS role FROM input_items
            UNION ALL
            SELECT item_id, market_hash_name, 'outcome' AS role FROM outcome_items
        ),
        per_name AS (
            SELECT
                market_hash_name,
                CASE WHEN COUNT(DISTINCT role) > 1 THEN 'both'
                     ELSE MIN(role) END          AS role,
                COUNT(DISTINCT item_id)          AS n_items
            FROM roles
            GROUP BY market_hash_name
        )
        SELECT
            n.market_hash_name,
            n.role,
            MIN(i.variant)                                   AS variant,
            MIN(i.wear)                                      AS wear,
            MIN(i.rarity)                                    AS rarity,
            MIN(i.rarity_rank)                               AS rarity_rank,
            n.n_items,
            BOOL_OR(i.phase_ambiguous)                       AS phase_ambiguous,
            COUNT(DISTINCT cs.collection_id)                 AS n_collections,
            ?::TIMESTAMP                                     AS built_at
        FROM per_name n
        JOIN items i USING (market_hash_name)
        LEFT JOIN collection_skins cs ON cs.skin_id = i.skin_id
        GROUP BY n.market_hash_name, n.role, n.n_items
        """,
        [routes, input_rarities, variants, input_rarities, variants, utcnow()],
    )

    report.pricing_names = int(
        scalar(con, "SELECT COUNT(*) FROM pricing_universe")
    )
    report.phase_ambiguous_names = int(
        scalar(con, "SELECT COUNT(*) FROM pricing_universe WHERE phase_ambiguous")
    )
    if not include_knife:
        report.notes.append(
            "knife/glove route excluded (universe.include_knife_glove_route = false)"
        )
    if not universe["variants"].get("souvenir"):
        report.notes.append(
            "souvenir inputs excluded (universe.variants.souvenir = false), "
            "though they have been legal inputs since 21 May 2026"
        )


def build_universe(cfg: Config, con: duckdb.DuckDBPyConnection) -> UniverseReport:
    """Rebuild the whole universe layer from metadata. Idempotent."""
    if int(scalar(con, "SELECT COUNT(*) FROM collection_skins")) == 0:
        raise RuntimeError(
            "no collection membership loaded; run `cs2skins ingest-metadata` first"
        )

    report = UniverseReport()
    build_rarity_counts(con)
    build_tradeup_pools(con, report)
    build_knife_glove_pools(con, report)

    report.pools = int(scalar(con, "SELECT COUNT(*) FROM tradeup_pools"))
    report.feasible_pools = int(
        scalar(con, "SELECT COUNT(*) FROM tradeup_pools WHERE feasible")
    )
    report.outcomes = int(
        scalar(con, "SELECT COUNT(*) FROM tradeup_outcomes")
    )

    build_pricing_universe(cfg, con, report)

    check_outcome_probabilities(con)
    return report


def check_outcome_probabilities(
    con: duckdb.DuckDBPyConnection, tolerance: float = 1e-9
) -> None:
    """Every pool's outcome probabilities must sum to 1.

    A cheap invariant that catches the expensive mistake: if k_c is miscounted,
    or a join fans out and duplicates an outcome, every EV built on this table
    is silently wrong by a factor nothing downstream would notice.
    """
    bad = con.execute(
        """
        SELECT collection_id, route, input_rarity, SUM(uniform_prob) AS total
        FROM tradeup_outcomes
        GROUP BY collection_id, route, input_rarity
        HAVING ABS(SUM(uniform_prob) - 1.0) > ?
        """,
        [tolerance],
    ).fetchall()
    if bad:
        raise AssertionError(
            f"{len(bad)} pools have outcome probabilities that do not sum to 1, "
            f"first: {bad[0]}"
        )


def pricing_names(con: duckdb.DuckDBPyConnection) -> list[str]:
    """The names to fetch prices for, in a stable order."""
    return [
        row[0]
        for row in con.execute(
            "SELECT market_hash_name FROM pricing_universe ORDER BY market_hash_name"
        ).fetchall()
    ]
