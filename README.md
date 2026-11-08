# cs2-skins

Data foundation for the CS2 trade-up evaluator. Read `docs/SCOPE.md` for the
project scope and `CLAUDE.md` for working conventions.

This repo currently contains Phase 0 only: metadata ingest, the contract
universe, the price snapshot pipeline, the fee config and the processing step
that turns raw price observations into an analysis-ready fair-value table. There
is no EV, no ranking and no regression yet. Those are Phase 1 onward and they
read the tables this builds.

## Setup

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"
cp .env.example .env        # then fill in what you have; all keys are optional
```

Python 3.11 or newer. The pipeline runs with no credentials at all: Skinport and
the ByMykel metadata API need no key, and venues whose credentials are missing
skip cleanly instead of failing the run.

Run the tests before anything else. They pin the contract math to the worked
examples in `docs/SCOPE.md`:

```bash
.venv/Scripts/python -m pytest -q
```

## Running the pipeline

```bash
cs2skins init-db            # create data/cs2skins.duckdb and the schema
cs2skins ingest-metadata    # ByMykel CSGO-API -> skins, items, collections, crates
cs2skins build-universe     # contract universe + the names that need prices
cs2skins load-events        # the curated Valve timeline from config/events.yaml
cs2skins fetch-fx           # EUR and CNY rates for today
cs2skins snapshot-prices    # one pass per enabled venue
cs2skins build-fair-value   # apply the fair-value rule
cs2skins export             # parquet dumps under data/export for notebooks
```

After the first run, the daily job is one command:

```bash
cs2skins refresh            # fx, snapshot, fair value, export
```

`cs2skins status` shows what is loaded, how much of the pricing universe has a
usable price, and what the recent pulls did. `cs2skins check-venues` probes
credentials without starting a full pass.

Every command is idempotent, so a failed step can be retried without redoing the
ones before it. Re-running a price snapshot does not double-count: the
observation table has a uniqueness constraint on its natural key.

DuckDB allows a single writer, so do not run two commands against the same
database at once. `refresh` runs its steps sequentially for this reason.

### Timing

| Command | Requests | Wall time |
| --- | --- | --- |
| `ingest-metadata` | 3 | under a minute (41 MB of JSON) |
| `snapshot-prices --venue skinport` | 2 | about a minute, whole catalogue |
| `snapshot-prices --venue steam` | one per name | about 11 hours for 8,111 names at 12/min |
| `build-fair-value` | 0 | seconds |

Steam is the slow one because `priceoverview` is per item and the rate limit is
roughly 15 to 20 requests per minute per IP. `--limit N` caps it for a smoke
test. A full pass is meant to be a scheduled overnight job, which `docs/SCOPE.md`
accepts.

## What is in the database

Five layers. Notebooks should read the analysis layer and the views; everything
else is lineage.

| Layer | Tables | Grain |
| --- | --- | --- |
| raw | `raw_ingest` | one row per pull, pointing at an immutable gzipped payload under `data/raw` |
| metadata | `skins`, `items`, `collections`, `collection_skins`, `crates`, `crate_rare_pool`, `collection_crates` | `skins` is one row per base skin; `items` is one row per skin x wear x variant |
| universe | `collection_rarity_counts`, `tradeup_pools`, `tradeup_outcomes`, `pricing_universe` | one row per (collection, route, input rarity) and its outcomes |
| observation | `price_observations`, `fx_rates` | one row per name, venue, timestamp, kind and statistic. Append only |
| analysis | `fair_value`, `events`, `event_candidates` | one row per name per as-of date |

Views: `v_items`, `v_item_collections`, `v_contract_outcomes` (every feasible
pool's outcomes with the latest fair value attached, which is what Phase 1
builds EV on top of) and `v_price_coverage`.

Two schema decisions worth knowing before writing a query:

**The item grain is `(skin_id, variant, wear)`, not `market_hash_name`.**
Doppler and Gamma Doppler phases have distinct `skin_id`s but share one
`market_hash_name`, so a name is a *pricing key* and not an identity. 122 names
are affected and every one of them is flagged `phase_ambiguous`. A price on such
a name is a blend across phases that can differ by 10 to 30 times, so it must
never be used as a variant price. `docs/SCOPE.md` rule 4 forbids it.

**Nothing is dropped for being low quality.** A thin-volume or listing-derived
price still gets a `fair_value` row, flagged `thin_volume` / `used_listing` and
graded `confidence` in (`high`, `medium`, `low`). Phase 1 filters on the flags,
so the reason an item is untrustworthy stays visible in the data instead of
disappearing.

## Configuration

Nothing in `src/` reads a fee, URL or rate limit from a literal.

- `config/fees.yaml` - venue fees, which venues are executable versus reference
  only, and the fair-value tier table. **Every fee is currently marked
  `confirmed: false`** because none has been checked against the venue's own fee
  page; that is an open question in `docs/SCOPE.md`. Every `fair_value` row
  carries `fee_confirmed` so no analysis can mistake a guess for a fact.
- `config/settings.yaml` - storage paths, API bases, per-venue rate limits, and
  the universe selection (which rarities and variants get priced).
- `config/events.yaml` - the curated Valve timeline. Only dates established in
  `docs/SCOPE.md` are seeded. Case retirements and operation launches are
  deliberately not guessed: run `cs2skins harvest-events` to pull Steam news into
  `event_candidates`, then promote the real ones by hand.

Secrets live in `.env`, which is gitignored. `data/` is gitignored too.

## Current universe

As built on 2026-11-08, with `input_rarities` = Mil-Spec through Covert, normal
and StatTrak, standard route only:

- 2,126 base skins, 21,407 items, 110 collections, 1,455 weapon-skin memberships
- 358 feasible trade-up pools out of 474, across 94 collections
- 2,794 outcome rows
- 8,111 `market_hash_names` to price, 5 of them phase-ambiguous
- 43 knife/glove pools built but excluded from pricing by default

A Skinport-only pass plus a 150-name Steam sample priced 7,894 of those 8,111
names (97.3%), 4,555 of them at high confidence.

Three config flags bound that, each pointing at an open question in
`docs/SCOPE.md`: `universe.variants.souvenir` (off, though souvenirs have been
legal inputs since 21 May 2026), `universe.include_knife_glove_route` (off,
because the per-case outcome set needs variant-level pricing) and
`universe.input_rarities`.

## Deliberately not built yet

These are Phase 0 scope items left out, each because an open question in
`docs/SCOPE.md` has to be answered first. None of them blocks Phase 1.

- **Aggregator clients** (CSPriceAPI, Pricempire). `docs/SCOPE.md` makes adding
  one conditional on the free tier covering enough items, and separately asks
  how far back that history goes. Until that is checked there is nothing to
  build against. The Steam `pricehistory` backfill is the fallback it names, and
  that is implemented.
- **Buff163 reference prices.** It has no official public API, and it is a
  reference venue, so its absence costs cross-checks rather than values. The
  fee profile and the `cross_check_usd` column are already in place for it.
- **DMarket client.** A fee profile exists in `config/fees.yaml`; no client,
  because Skinport and CSFloat already cover the executable tiers.
- **Steam `itemordershistogram`.** The buy-order book needs an `item_nameid`
  available only from the market page HTML, and `CLAUDE.md` forbids scraping
  HTML where a JSON endpoint exists. `kind = buy_order` is in the schema for
  when a better route appears.
- **History backfill has not been run.** `cs2skins snapshot-prices` captures a
  point in time. Phase 3 needs a year of daily data spanning the October 2025
  change; `steam.backfill_history` does that but needs session cookies in `.env`.

## Layout

```
CLAUDE.md
README.md
docs/SCOPE.md              full scope; keep in sync with decisions
docs/DATA_NOTES.md         what the source data actually looks like
config/fees.yaml           venue fees, fair-value tiers
config/settings.yaml       storage, sources, rate limits, universe selection
config/events.yaml         curated Valve timeline
data/                      gitignored: duckdb file, raw pulls, parquet exports
src/cs2skins/
  config.py                YAML + .env loading, fee and tier objects
  db.py                    schema, connection, views
  http.py                  rate limiter, backoff, raw payload archive
  ingest.py                the raw_ingest provenance ledger
  rarity.py                rarity ladder, wear tiers
  contracts.py             odds and float formula (pure functions)
  metadata.py              CSGO-API ingest and parsing
  universe.py              contract universe, pricing universe
  prices/
    base.py                PriceObservation and the bulk write path
    steam.py               priceoverview and pricehistory
    skinport.py            bulk sales history and listings
    csfloat.py             per-item sales history
  fx.py                    daily USD rates
  events.py                Valve timeline and Steam news harvest
  transform.py             observations -> fair_value, parquet export
  cli.py                   command line entry point
notebooks/                 one per analysis question, numbered
tests/
```
