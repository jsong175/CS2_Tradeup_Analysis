"""DuckDB storage: connection handling and the schema.

Layering, raw to analysis-ready:

  raw_ingest        every pull that ever happened, with a pointer to the
                    immutable payload on disk. Nothing is overwritten.
  metadata          skins, collections, crates, membership. One row per fact.
  universe          the contract universe and the pricing universe, derived
                    from metadata by src/cs2skins/universe.py.
  observations      price_observations, one row per item/venue/timestamp/kind.
                    Append only. This is the landing table for every venue.
  analysis          fair_value and contract_outcomes. Rebuilt from the layers
                    above, so they can be dropped and regenerated at will.

Only the analysis layer is meant to be queried by notebooks.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from pathlib import Path

import duckdb

# The item grain is (skin_id, variant, wear). market_hash_name is a PRICING key,
# not an identity: Doppler and Gamma Doppler phases share one market_hash_name,
# so one name can map to several items. items.phase_ambiguous marks those, and
# SCOPE.md forbids averaging across them.
SCHEMA_SQL = """
-- ---------- raw layer -----------------------------------------------------

CREATE TABLE IF NOT EXISTS raw_ingest (
    ingest_id       BIGINT PRIMARY KEY,
    source          VARCHAR NOT NULL,   -- bymykel_skins, skinport_sales, ...
    url             VARCHAR,
    requested_at    TIMESTAMP NOT NULL,
    http_status     INTEGER,
    payload_path    VARCHAR,            -- immutable file under data/raw
    payload_bytes   BIGINT,
    row_count       BIGINT,
    ok              BOOLEAN NOT NULL,
    error           VARCHAR,
    notes           VARCHAR
);

CREATE SEQUENCE IF NOT EXISTS raw_ingest_seq START 1;

-- ---------- metadata layer ------------------------------------------------

CREATE TABLE IF NOT EXISTS collections (
    collection_id   VARCHAR PRIMARY KEY,
    name            VARCHAR NOT NULL,
    release_date    DATE,
    ingest_id       BIGINT
);

CREATE TABLE IF NOT EXISTS crates (
    crate_id            VARCHAR PRIMARY KEY,
    name                VARCHAR NOT NULL,
    crate_type          VARCHAR,          -- Case, Souvenir, Sticker Capsule, ...
    first_sale_date     DATE,
    market_hash_name    VARCHAR,
    has_rare_pool       BOOLEAN NOT NULL DEFAULT FALSE,
    ingest_id           BIGINT
);

CREATE TABLE IF NOT EXISTS collection_crates (
    collection_id   VARCHAR NOT NULL,
    crate_id        VARCHAR NOT NULL,
    PRIMARY KEY (collection_id, crate_id)
);

-- One row per base skin (paint on a weapon), independent of wear and variant.
CREATE TABLE IF NOT EXISTS skins (
    skin_id             VARCHAR PRIMARY KEY,
    name                VARCHAR NOT NULL,   -- e.g. "AK-47 | Redline"
    weapon              VARCHAR,
    weapon_id           VARCHAR,
    category            VARCHAR,            -- Rifles, Knives, Gloves, ...
    pattern             VARCHAR,
    paint_index         VARCHAR,
    rarity              VARCHAR NOT NULL,
    rarity_rank         INTEGER,            -- NULL when off the weapon ladder
    min_float           DOUBLE,
    max_float           DOUBLE,
    stattrak_capable    BOOLEAN NOT NULL DEFAULT FALSE,
    souvenir_capable    BOOLEAN NOT NULL DEFAULT FALSE,
    phase               VARCHAR,            -- Ruby, Sapphire, Phase 1, ...
    is_knife            BOOLEAN NOT NULL DEFAULT FALSE,
    is_glove            BOOLEAN NOT NULL DEFAULT FALSE,
    is_vanilla          BOOLEAN NOT NULL DEFAULT FALSE,
    ingest_id           BIGINT
);

-- The tradeable grain. One row per skin x wear x variant.
CREATE TABLE IF NOT EXISTS items (
    item_id             VARCHAR PRIMARY KEY,   -- skin_id|variant|wear_short
    skin_id             VARCHAR NOT NULL,
    variant             VARCHAR NOT NULL,      -- normal | stattrak | souvenir
    wear                VARCHAR,               -- NULL for vanilla/no-wear items
    wear_short          VARCHAR,
    market_hash_name    VARCHAR NOT NULL,
    min_float           DOUBLE,
    max_float           DOUBLE,
    phase               VARCHAR,
    phase_ambiguous     BOOLEAN NOT NULL DEFAULT FALSE,
    rarity              VARCHAR,
    rarity_rank         INTEGER,
    ingest_id           BIGINT
);

-- Weapon-skin membership only. Agents, stickers, patches, graffiti and music
-- kits are excluded here and counted in the ingest report instead.
CREATE TABLE IF NOT EXISTS collection_skins (
    collection_id   VARCHAR NOT NULL,
    skin_id         VARCHAR NOT NULL,
    rarity          VARCHAR NOT NULL,
    rarity_rank     INTEGER,
    PRIMARY KEY (collection_id, skin_id)
);

-- Knife and glove pool of a case, the output set of the 5-Covert route.
CREATE TABLE IF NOT EXISTS crate_rare_pool (
    crate_id        VARCHAR NOT NULL,
    skin_id         VARCHAR NOT NULL,
    rarity          VARCHAR NOT NULL,
    PRIMARY KEY (crate_id, skin_id)
);

-- ---------- universe layer ------------------------------------------------

-- k_c: how many skins a collection has at each rarity. The denominator of the
-- second step of the draw.
CREATE TABLE IF NOT EXISTS collection_rarity_counts (
    collection_id   VARCHAR NOT NULL,
    rarity          VARCHAR NOT NULL,
    rarity_rank     INTEGER,
    n_skins         INTEGER NOT NULL,
    PRIMARY KEY (collection_id, rarity)
);

-- One row per (collection, input rarity) that can produce an output at all.
CREATE TABLE IF NOT EXISTS tradeup_pools (
    collection_id       VARCHAR NOT NULL,
    route               VARCHAR NOT NULL,   -- standard | knife_glove
    input_rarity        VARCHAR NOT NULL,
    output_rarity       VARCHAR,
    n_inputs_available  INTEGER NOT NULL,   -- distinct input skins in c
    n_outcomes          INTEGER NOT NULL,   -- k_c for the target rarity
    feasible            BOOLEAN NOT NULL,
    reason              VARCHAR,            -- why not, when infeasible
    PRIMARY KEY (collection_id, route, input_rarity)
);

-- The outcome set for each pool. Phase 1 joins prices onto this.
CREATE TABLE IF NOT EXISTS tradeup_outcomes (
    collection_id   VARCHAR NOT NULL,
    route           VARCHAR NOT NULL,
    input_rarity    VARCHAR NOT NULL,
    outcome_skin_id VARCHAR NOT NULL,
    outcome_rarity  VARCHAR NOT NULL,
    min_float       DOUBLE,
    max_float       DOUBLE,
    uniform_prob    DOUBLE NOT NULL,        -- 1 / k_c, the within-collection odds
    PRIMARY KEY (collection_id, route, input_rarity, outcome_skin_id)
);

-- Every market_hash_name the pipeline needs a price for, and why.
CREATE TABLE IF NOT EXISTS pricing_universe (
    market_hash_name    VARCHAR PRIMARY KEY,
    role                VARCHAR NOT NULL,   -- input | outcome | both
    variant             VARCHAR NOT NULL,
    wear                VARCHAR,
    rarity              VARCHAR,
    rarity_rank         INTEGER,
    n_items             INTEGER NOT NULL,   -- >1 means phase-ambiguous
    phase_ambiguous     BOOLEAN NOT NULL,
    n_collections       INTEGER,
    built_at            TIMESTAMP NOT NULL
);

-- ---------- observation layer ---------------------------------------------

-- Append only. One row per item, venue, timestamp and kind. Prices stay in
-- native currency; price_usd is the converted value and may be NULL when no FX
-- rate was available for that date.
CREATE TABLE IF NOT EXISTS price_observations (
    observation_id      BIGINT PRIMARY KEY,
    market_hash_name    VARCHAR NOT NULL,
    venue               VARCHAR NOT NULL,
    observed_at         TIMESTAMP NOT NULL,
    kind                VARCHAR NOT NULL,   -- completed_sale | listing | buy_order
    stat                VARCHAR NOT NULL,   -- median | mean | min | max | lowest_ask
    window_days         INTEGER,            -- lookback for aggregates, NULL if spot
    price_native        DOUBLE,
    currency            VARCHAR NOT NULL,
    price_usd           DOUBLE,
    fx_rate             DOUBLE,
    sale_count          BIGINT,             -- volume behind the stat, if known
    quantity_listed     BIGINT,
    executable          BOOLEAN NOT NULL,   -- false = reference only, never in EV
    ingest_id           BIGINT,
    UNIQUE (market_hash_name, venue, observed_at, kind, stat, window_days)
);

CREATE SEQUENCE IF NOT EXISTS price_observation_seq START 1;

CREATE TABLE IF NOT EXISTS fx_rates (
    rate_date       DATE NOT NULL,
    currency        VARCHAR NOT NULL,
    usd_per_unit    DOUBLE NOT NULL,
    source          VARCHAR,
    ingest_id       BIGINT,
    PRIMARY KEY (rate_date, currency)
);

-- ---------- events --------------------------------------------------------

CREATE TABLE IF NOT EXISTS events (
    event_id        VARCHAR PRIMARY KEY,
    event_date      DATE NOT NULL,
    kind            VARCHAR NOT NULL,
    name            VARCHAR NOT NULL,
    description     VARCHAR,
    treatment       VARCHAR,            -- JSON predicate over metadata
    source          VARCHAR,
    confirmed       BOOLEAN NOT NULL DEFAULT FALSE
);

-- Harvested Steam news, before a human promotes any of it into events.
CREATE TABLE IF NOT EXISTS event_candidates (
    gid             VARCHAR PRIMARY KEY,
    published_at    TIMESTAMP NOT NULL,
    title           VARCHAR,
    url             VARCHAR,
    feedname        VARCHAR,
    tags            VARCHAR,
    excerpt         VARCHAR,
    ingest_id       BIGINT
);

-- ---------- analysis layer ------------------------------------------------

-- The fair-value rule from docs/SCOPE.md, applied. One row per name per as-of
-- date. Inputs are valued at buy price, outputs at net sell price after fee.
CREATE TABLE IF NOT EXISTS fair_value (
    as_of               DATE NOT NULL,
    market_hash_name    VARCHAR NOT NULL,
    tier                VARCHAR NOT NULL,       -- cheap | mid | high
    reference_price_usd DOUBLE,                 -- the price that chose the tier

    buy_venue           VARCHAR,
    buy_price_usd       DOUBLE,                 -- incl. buyer fee: cost of an input
    buy_kind            VARCHAR,

    sell_venue          VARCHAR,
    sell_gross_usd      DOUBLE,
    sell_net_usd        DOUBLE,                 -- after seller fee: value of an output
    sell_kind           VARCHAR,
    seller_fee          DOUBLE,

    -- Kept beside the fair value so Phase 2 can test the ask-to-sale gap
    -- rather than assume it.
    lowest_ask_usd      DOUBLE,
    steam_median_usd    DOUBLE,
    csfloat_median_usd  DOUBLE,
    skinport_median_usd DOUBLE,

    sale_count          BIGINT,
    price_dispersion    DOUBLE,                 -- (max - min) / median of recent sales
    n_venues            INTEGER,
    cross_check_usd     DOUBLE,                 -- best reference-venue price
    cross_check_venue   VARCHAR,
    cross_check_spread  DOUBLE,                 -- executable / reference - 1

    phase_ambiguous     BOOLEAN NOT NULL,
    used_listing        BOOLEAN NOT NULL,       -- no completed sale was available
    thin_volume         BOOLEAN NOT NULL,       -- sale_count below the floor
    fee_confirmed       BOOLEAN NOT NULL,       -- fee came from a verified page
    confidence          VARCHAR NOT NULL,       -- high | medium | low
    notes               VARCHAR,
    PRIMARY KEY (as_of, market_hash_name)
);
"""

# Views are recreated on every connect so a schema change does not need a
# migration. They are the intended entry point for notebooks.
VIEWS_SQL = """
CREATE OR REPLACE VIEW v_items AS
SELECT
    i.item_id,
    i.market_hash_name,
    i.variant,
    i.wear,
    i.rarity,
    i.rarity_rank,
    i.min_float,
    i.max_float,
    i.phase,
    i.phase_ambiguous,
    s.skin_id,
    s.name        AS skin_name,
    s.weapon,
    s.category,
    s.is_knife,
    s.is_glove
FROM items i
JOIN skins s USING (skin_id);

-- Items with their collection. A skin can in principle sit in more than one
-- collection, so this view can fan out; that is deliberate and visible.
CREATE OR REPLACE VIEW v_item_collections AS
SELECT
    i.item_id,
    i.market_hash_name,
    i.variant,
    i.wear,
    i.rarity,
    i.rarity_rank,
    cs.collection_id,
    c.name AS collection_name
FROM items i
JOIN collection_skins cs USING (skin_id)
JOIN collections c USING (collection_id);

-- Analysis-ready outcome table: every feasible pool's outcomes with the latest
-- fair value attached. Phase 1 adds the float projection and the EV on top.
--
-- One row per (pool, outcome skin, variant, wear). An outcome skin fans out
-- across its wears and across normal/StatTrak, because the contract's float
-- decides which wear it actually produces and that is Phase 1's job. Filter on
-- variant and wear before aggregating or the probabilities will double count.
--
-- Souvenir items are excluded: souvenir attributes are stripped as of
-- 21 May 2026, so a contract output is never souvenir.
CREATE OR REPLACE VIEW v_contract_outcomes AS
WITH latest AS (
    SELECT market_hash_name, MAX(as_of) AS as_of
    FROM fair_value
    GROUP BY market_hash_name
)
SELECT
    o.collection_id,
    c.name AS collection_name,
    o.route,
    o.input_rarity,
    o.outcome_skin_id,
    o.outcome_rarity,
    o.uniform_prob,
    o.min_float,
    o.max_float,
    it.item_id,
    it.market_hash_name,
    it.variant,
    it.wear,
    fv.as_of,
    fv.tier,
    fv.sell_net_usd,
    fv.buy_price_usd,
    fv.sale_count,
    fv.price_dispersion,
    fv.confidence,
    fv.phase_ambiguous
FROM tradeup_outcomes o
JOIN collections c USING (collection_id)
JOIN items it
  ON it.skin_id = o.outcome_skin_id
 AND it.variant IN ('normal', 'stattrak')
LEFT JOIN latest l ON l.market_hash_name = it.market_hash_name
LEFT JOIN fair_value fv
       ON fv.market_hash_name = l.market_hash_name AND fv.as_of = l.as_of;

-- Coverage: how much of the pricing universe actually has a usable price.
CREATE OR REPLACE VIEW v_price_coverage AS
SELECT
    pu.role,
    pu.variant,
    pu.rarity,
    COUNT(*)                                             AS n_names,
    COUNT(fv.market_hash_name)                           AS n_priced,
    SUM(CASE WHEN fv.confidence = 'high' THEN 1 ELSE 0 END)   AS n_high_conf,
    SUM(CASE WHEN fv.used_listing THEN 1 ELSE 0 END)     AS n_listing_fallback,
    SUM(CASE WHEN fv.thin_volume THEN 1 ELSE 0 END)      AS n_thin_volume
FROM pricing_universe pu
LEFT JOIN (
    SELECT market_hash_name, MAX(as_of) AS as_of FROM fair_value
    GROUP BY market_hash_name
) l USING (market_hash_name)
LEFT JOIN fair_value fv
       ON fv.market_hash_name = l.market_hash_name AND fv.as_of = l.as_of
GROUP BY 1, 2, 3
ORDER BY 1, 2, 3;
"""


def connect(database: Path, read_only: bool = False) -> duckdb.DuckDBPyConnection:
    """Open the database, creating the schema and refreshing the views."""
    database.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(database), read_only=read_only)
    if not read_only:
        con.execute(SCHEMA_SQL)
        con.execute(VIEWS_SQL)
    return con


@contextlib.contextmanager
def session(database: Path, read_only: bool = False) -> Iterator[duckdb.DuckDBPyConnection]:
    """Connection as a context manager."""
    con = connect(database, read_only=read_only)
    try:
        yield con
    finally:
        con.close()


def scalar(con: duckdb.DuckDBPyConnection, sql: str, params: list | None = None):
    """Run a one-value query and fully consume the result.

    DuckDB 2.0 keeps a result open after fetchone(), because it cannot know the
    row was the last one until a further fetch comes back empty. A later
    register() or unregister() on the same connection then fails with
    ResourceInUseException. fetchall() drains it, so every scalar read in this
    package goes through here.
    """
    rows = con.execute(sql, params or []).fetchall()
    return rows[0][0] if rows else None


def next_id(con: duckdb.DuckDBPyConnection, sequence: str) -> int:
    """Pull the next value from a DuckDB sequence."""
    return int(scalar(con, f"SELECT nextval('{sequence}')"))


def next_ids(con: duckdb.DuckDBPyConnection, sequence: str, count: int) -> list[int]:
    """Pull a block of sequence values in one round trip."""
    if count <= 0:
        return []
    return [
        int(row[0])
        for row in con.execute(
            f"SELECT nextval('{sequence}') FROM range(?)", [count]
        ).fetchall()
    ]


def table_counts(con: duckdb.DuckDBPyConnection) -> dict[str, int]:
    """Row count for every base table, for the `status` command."""
    tables = [
        row[0]
        for row in con.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'main' AND table_type = 'BASE TABLE' "
            "ORDER BY table_name"
        ).fetchall()
    ]
    return {
        name: int(scalar(con, f'SELECT COUNT(*) FROM "{name}"'))
        for name in tables
    }
