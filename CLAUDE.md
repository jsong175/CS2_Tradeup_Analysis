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
* Pricing: use completed sales, not lowest listing. Only executable prices (venues a US user can trade on: Steam, CSFloat, Skinport, DMarket) enter EV. Steam is reliable only for cheap items (roughly under $5); mid and high tiers use CSFloat/Skinport sales. Buff163 is a reference price only (largest volume, but needs Chinese ID and payment rails): use it as a cross-check and leading indicator, never as a value in EV. Never average Doppler phases. Inputs are valued at buy price, outputs at net sell price after fee. See SCOPE.md for the tier table.
* Fees live in a config file, never hard-coded. Current rough values: Steam 15%, Buff163 2.5%, CSFloat 2%, Skinport 6 to 12%, DMarket 5 to 7%. Confirm against venue pages.

## Data sources

* Item metadata: ByMykel CSGO-API (`skins\_not\_grouped.json`, `collections.json`, `crates.json`). Static JSON, no key.
* Steam: `priceoverview` and `itemordershistogram` need no login; `pricehistory` needs session cookies. About 15 to 20 requests per minute per IP. Never scrape HTML when a JSON endpoint exists.
* CSFloat API: listings and per-item sales history, free key, strict rate limits (back off on 429).
* Aggregators (CSPriceAPI, Pricempire) for cross-market history if the free tier covers enough.

Secrets (Steam cookies, API keys) go in `.env`, which is gitignored. Never commit them or print them in logs.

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
  notebooks/             # one per analysis question, numbered
  tests/
```

## Conventions

* Python 3.11+, pandas, numpy, scipy; SQLite or DuckDB for storage. No heavy frameworks.
* Every price row carries: item, venue, timestamp, price in native currency, currency, sale count, and whether it is a listing or a completed sale.
* Write pure functions for the math (odds, float, EV) and unit-test them against the worked examples in SCOPE.md before touching any market data.
* Rate limiting is mandatory in every client. Default to polite; a full Steam pass of 3,000 items taking 3 hours is fine.
* Prefer small, reviewable changes. When making a decision that changes the scope (dropping StatTrak, skipping the knife route), update `docs/SCOPE.md` in the same commit.
* Avoid em dashes in any prose or docs.

## Current phase

Phase 0 (foundations): load metadata, build the contract universe, set up the price snapshot pipeline and fee config. Nothing is built yet.

