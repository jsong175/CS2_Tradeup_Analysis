# CS2 skin economy: trade-up evaluator and market dynamics

Read `docs/SCOPE.md` before doing anything. It is the full project scope, including the trade-up rules, the fair-value pricing rule, the metric definitions, data sources, and the phased plan. This file is the short version plus working conventions.

## What this project is

A data analysis project on the CS2 skin economy. Core deliverable: a trade-up contract evaluator that prices inputs and outcomes at a defensible fair value and ranks contracts by expected profit and risk. 

Owner is a student with solid probability, regression (linear/logistic) and tree-model background, learning time series as part of this project. Explain time-series concepts when they come up; do not explain regression.

## Facts that must not be gotten wrong

These were researched in November 2026. Any source dated before October 2025 describes outdated rules.

* Standard contract: 10 skins of one rarity, all normal or all StatTrak, yields 1 skin one rarity higher from one of the input collections.
* Since 22 Oct 2025: 5 Covert skins can trade up to a knife or glove from one input's case. Same update changed the float formula (below).
* Since 21 May 2026: souvenir skins are valid inputs; souvenir attributes are stripped and the output is a normal skin.
* Outcome odds (working assumption, verify empirically): P(outcome j in collection c) = (n\_c / N) \* (1 / k\_c), where n\_c is inputs from c, N is 10 or 5, k\_c is skins at the target rarity in c.
* Output float: normalize each input to its own skin's \[min\_float, max\_float], average the normalized values to get w, then output float for outcome j = min\_j + w \* (max\_j - min\_j). Each outcome gets its own float. Never average raw floats.
* Wear tiers: FN < 0.07, MW 0.07 to 0.15, FT 0.15 to 0.38, WW 0.38 to 0.45, BS 0.45+.
* Pricing: use completed sales, not lowest listing. Only executable prices (cash venues a US user can trade on: CSFloat, Skinport, DMarket) enter EV, at every price tier. Steam is not a price source: its market endpoints block the IP for hours after roughly 200 to 300 requests, and its wallet-only payout is not comparable to cash prices. Never add Steam market requests to the pipeline. Buff163 is a reference price only (largest volume, but needs Chinese ID and payment rails): use it as a cross-check and leading indicator, never as a value in EV. Never average Doppler phases. Inputs are valued at buy price, outputs at net sell price after fee. Both CSFloat and Skinport are used, and they are not blended (decision 2026-12-02, replaces the cross-venue median): where both have a completed-sale price, an input is priced at the cheaper venue's buy price and the row records which venue that is. An output is priced at the lower of the two venue nets until Phase 2 shows whether CSFloat's raw sale medians (inflated by stickers and low floats) can be trusted as an exit price. With one venue available, that venue is the price. See SCOPE.md for the tier table.
* Fees live in a config file, never hard-coded. Checked against venue pages 2026-12-02: Skinport 8% rounded up to the eurocent (confirmed; it was 12% until July 2025), CSFloat 2% (unconfirmed, terms state only a 5% ceiling), DMarket 2 to 10% per item (10% in config), Buff163 2.5% (unconfirmed). Details in `docs/PRICING_VALIDATION.md`.
* Phase 2 decisions (2026-12-02): outputs stay on the lower net until the CSFloat fee is confirmed; minimum sale count is 8; a contract is dropped when its inputs cost more than 10% above the modeled cost at today's lowest asks; the "Limited Edition Item" pool is excluded as not tradeable (assumption).
* Per-item CSFloat prices are never published on the site (its terms restrict distribution). `site.withhold_item_prices` in `config/settings.yaml`.

## Data sources

* Item metadata: ByMykel CSGO-API (`skins\_not\_grouped.json`, `collections.json`, `crates.json`). Static JSON, no key.
* Skinport public API: `/v1/items` and `/v1/sales/history` each return the whole catalogue in one request. No key, requires `Accept-Encoding: br`, prices in EUR. Primary source for the daily pass. Never scrape HTML when a JSON endpoint exists.
* Steam Community Market: not used (decision 2026-11-09). Measurements are in `docs/DATA_NOTES.md`.
* CSFloat API: listings and per-item sales history, free key, strict rate limits (back off on 429).
* Aggregators (CSPriceAPI, Pricempire) for cross-market history if the free tier covers enough.

Secrets (API keys) go in `.env`, which is gitignored. Never commit them or print them in logs.

## Repo layout (target)

```
cs2-skins/
  CLAUDE.md
  docs/SCOPE.md          # full scope, keep in sync with decisions
  config/fees.yaml       # venue fees, listing caps, holds
  data/                  # gitignored; sqlite/duckdb file and raw pulls
  src/cs2skins/
    metadata.py          # load CSGO-API, build contract universe
    prices/              # one module per venue client, shared rate limiter
    contracts.py         # odds, float formula, outcome enumeration
    evaluate.py          # EV, P(profit), downside, SD, Monte Carlo
    events.py            # Valve update timeline
    rank.py              # enumerate, filter, rank, store contracts (Phase 1)
    validate.py          # cross-venue fit, CSFloat premium, min sale count (Phase 2)
    dynamics.py          # coverage, profit spells, event study, AR(1) (Phase 3)
    optimize.py          # MILP over inputs for a budget and target (Phase 4)
    site_export.py       # ranked contracts -> site/data/*.json (Phase 5)
  site/                  # static dashboard for GitHub Pages; site/data is generated
  .github/workflows/     # pages.yml: publish site/ on push
  notebooks/             # one per analysis question, numbered
  tests/
```

## Conventions

* Python 3.11+, pandas, numpy, scipy; SQLite or DuckDB for storage. No heavy frameworks.
* Every price row carries: item, venue, timestamp, price in native currency, currency, sale count, and whether it is a listing or a completed sale.
* Write pure functions for the math (odds, float, EV) and unit-test them against the worked examples in SCOPE.md before touching any market data.
* Rate limiting is mandatory in every client. Default to polite. Prefer bulk endpoints (whole catalogue in one request) over per-item requests. If a source needs one request per item across the full universe, raise it before building.
* Prefer small, reviewable changes. When making a decision that changes the scope (dropping StatTrak, skipping the knife route), update `docs/SCOPE.md` in the same commit.
* Avoid em dashes in any prose or docs.

## Phases

Detail for Phases 0 to 4 is in SCOPE.md, "Analysis plan". Build order is 0, 1, 2, 5, then 3 and 4: the dashboard needs only the evaluator and validated prices, and the later phases add columns to it.

### Phase 0: foundations (done)

Metadata ingest, contract universe (358 feasible pools, 8,111 names to price), Skinport and CSFloat clients, FX, fair-value table, parquet export. `cs2skins refresh` runs four times a day from Task Scheduler and price history accumulates from 2026-11-08.

### Phase 1: contract evaluator (done)

Built as `evaluate.py` (pure metrics and Monte Carlo) and `rank.py` (enumeration, filters, storage). `cs2skins evaluate-contracts` runs inside `refresh`; `cs2skins rank` prints the table. The steps below are the spec it was built to.

1. Change `transform._blend` from the cross-venue median to the cheaper-venue rule above. Keep per-venue prices on the row. Update its tests, the comment in `config/fees.yaml` and the README paragraph in the same commit.
2. `evaluate.py`, pure functions tested against the SCOPE.md examples before any market data: cost, EV, expected return, probability of profit, worst outcome and 10th percentile, SD, return per unit risk, float headroom, liquidity score.
3. Enumerate contracts: single-collection first (10 inputs from one pool), then two-collection mixes (n from A, 10 minus n from B, same rarity, all outcomes priced). Normal variants first; StatTrak behind a config flag.
4. Input floats. Bulk prices are per wear name, not per float, so each input wear is evaluated at a representative float set in config (default: midpoint of the wear tier clipped to the skin's range). Flag a contract `float_sensitive` when any outcome changes wear tier somewhere inside the input tier's float range.
   Since 2026-12-02 the float is uniform inside the tier (`evaluate.input_float_model: uniform`), centred on that representative float, and an outcome near a wear boundary is priced as a mix of both wears. See SCOPE.md.
5. Monte Carlo, 10,000 draws per contract: outcome from the odds, price from a distribution fitted to the stored median and dispersion (Skinport gives window aggregates, not individual sales). Report mean, SD, 10th percentile, P(profit) and an EV interval.
6. CSFloat top-up. The 500 per day quota means cheap inputs have Skinport prices only. After ranking on what exists, queue the input and outcome names of the top contracts for CSFloat with whatever quota the high-tier pass leaves, so the cheaper-venue rule compares two venues exactly where it changes the ranking. Never attempt a full-universe CSFloat pass.
7. Filter, then rank: drop contracts below the P(profit) floor or the minimum sale count, rank the rest by lower-bound expected return (point estimate minus one SD of the Monte Carlo EV). Thresholds live in config.
8. Write one row per contract per as-of date to a `contract_evaluations` table (plus its inputs and outcomes), so Phase 3 and the dashboard get history for free.

Deliverable: the ranked table and `notebooks/01_one_contract.ipynb` walking one contract end to end.

### Phase 2: pricing validation (done, rerun as history grows)

`validate.py`, `cs2skins validate-prices`, write-up in `docs/PRICING_VALIDATION.md`.

* Log-log regression of Skinport on CSFloat sale medians by tier; slope, residual spread, bootstrap CIs.
* CSFloat raw sale median against its own `base_price`, to size the sticker and float premium. This settles the output-side rule (lower net vs best net).
* Estimate the minimum sale count for a trustworthy price from data instead of the placeholder 5.
* Confirm every fee against the venue's own page and set `confirmed: true` in `config/fees.yaml`.

Deliverable: short write-up of which tiers have a trustworthy cash price, and any change to the pricing rule recorded here and in SCOPE.md.

### Phase 3: market dynamics (built; no event inside the data yet)

`dynamics.py`, `cs2skins dynamics`. The days-positive half works. The event study over-rejects on placebo dates and needs a standard error clustered by day before it is used on a real event.

Event study around Valve updates (difference-in-differences on log returns, treatment groups from metadata) and arbitrage speed: how many days a contract stays positive-EV, from the daily `contract_evaluations` history. Optional ARIMA against a naive baseline. This is the time-series phase: explain stationarity, log returns, autocorrelation and event windows as they come up. Check the refresh logs for gaps before trusting any daily series.

### Phase 4: optimizer (done)

`optimize.py`, `cs2skins optimize --budget N [--target "Skin" --wear "Field-Tested"]`.

Given a budget and a target outcome, choose inputs that maximize lower-bound EV with w landing in the wanted wear tier. Integer programming (scipy `milp`) with a greedy baseline.

### Phase 5: dashboard on GitHub Pages (built; publishing waits on the owner)

`site_export.py`, `site/`, `.github/workflows/pages.yml`. Two things only the owner can do: decide whether Skinport-derived prices may be published (terms are silent), then enable Pages (Settings > Pages > Source: GitHub Actions) and re-register the scheduled task with `-Publish`.

A public static page listing the most profitable trade-ups from the latest refresh.

1. `cs2skins export-site` writes `site/data/contracts.json` (top contracts after the Phase 1 filters: inputs with wear, buy venue and price; outcomes with probability, output float, wear and net sell price; every metric; confidence and `float_sensitive` flags) and `site/data/meta.json` (generated-at time, price as-of time, fee config version and whether fees are confirmed, counts). Keep the payload small: a few hundred contracts, not the universe.
2. `site/index.html`: static, no build step, plain JS and CSS, no framework. Sortable table with filters (budget, input rarity, minimum P(profit), minimum liquidity, StatTrak). Row detail shows the ten inputs and where to buy each, plus the outcome distribution. Default sort is lower-bound expected return, the same ranking as Phase 1.
3. Honesty on the page: "prices as of" banner that turns into a stale warning after 36 hours; a note that the odds model is an unverified assumption and that fees are unconfirmed until Phase 2 says otherwise; not financial advice.
4. Deploy: `.github/workflows/pages.yml` publishes `site/` to GitHub Pages on every push to main that touches it. The refresh stays on the local PC (the DuckDB file and the CSFloat key live there); `scripts/nightly_refresh.ps1` runs `export-site` after `refresh`, then commits and pushes `site/data/` only.
5. Guard rails: `site/data/` is the only generated data that is ever committed. Never publish raw venue payloads, anything under `data/`, or `.env`. Pages on a free account needs a public repo, so check the Skinport and CSFloat API terms on republishing derived prices before the first deploy and raise anything unclear.
6. Later, from Phase 3 and 4: per-contract EV sparkline and days-positive count from `contract_evaluations`; a budget box that calls the optimizer's precomputed results.

Done when the Pages URL shows today's ranked contracts and updates with no manual step.

## Current phase

Phases 0 to 5 are built (2026-12-02). What is left is not code-first:

1. Publishing decision and Pages setup (Phase 5 above).
2. The open questions in `docs/SCOPE.md`, most of all a batch of real cheap contracts to test the odds model and the float formula, and real listing floats for the inputs of top-ranked contracts.
3. Rerun `cs2skins validate-prices` and `cs2skins dynamics` as history accumulates; every estimate so far rests on 18 days.

Notebooks are generated with outputs, so rebuild them after a pricing change instead of editing results by hand.

