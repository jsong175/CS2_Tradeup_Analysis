# cs2-skins

CS2 trade-up contract evaluator. Scope is in `docs/SCOPE.md`, phases and
conventions in `CLAUDE.md`, source quirks and measurements in
`docs/DATA_NOTES.md`.

**Status:** Phases 0 to 5 are built: price pipeline, contract evaluator,
pricing validation, market dynamics, optimizer and a static dashboard. The
dashboard is not published yet; see "Dashboard" below for the two steps left.

Read the caveats before trusting a number. The outcome odds are an unverified
assumption, input floats are assumed mid-tier, and only Skinport's fee is
confirmed. `docs/PRICING_VALIDATION.md` says what has been checked.

## Setup

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev,notebooks]"
cp .env.example .env        # all keys optional; CSFloat is skipped without one
.venv/Scripts/python -m pytest -q
```

Python 3.11+. Secrets live in `.env`; `.env` and `data/` are gitignored.

## Running

First run, in order:

```bash
cs2skins init-db            # create data/cs2skins.duckdb
cs2skins ingest-metadata    # ByMykel CSGO-API: skins, items, collections, crates
cs2skins build-universe     # trade-up pools, outcomes, names to price
cs2skins load-events        # Valve timeline from config/events.yaml
cs2skins refresh            # fx, prices, fair value, contract evaluation, export
```

After that only `cs2skins refresh` is needed (a few minutes). Every command is
idempotent. DuckDB allows one writer at a time.

| Command | What it does |
| --- | --- |
| `cs2skins rank [--limit N] [--variant normal]` | Print the ranked contract table |
| `cs2skins evaluate-contracts [--as-of D \| --all-dates]` | Enumerate, evaluate, filter, rank, store |
| `cs2skins build-fair-value --all-dates` | Rebuild every day's prices after a pricing-rule change |
| `cs2skins validate-prices` | Phase 2: venue agreement, CSFloat premium, minimum sale count |
| `cs2skins dynamics` | Phase 3: coverage gaps, days-positive, returns, event study |
| `cs2skins optimize --budget 50 [--target "AK-47 \| Redline" --wear "Field-Tested"]` | Phase 4: best ten inputs |
| `cs2skins export-site` | Phase 5: write `site/data/*.json` |
| `cs2skins status`, `check-venues` | Coverage and recent pulls; credential check |

After changing a pricing rule or a fee, rebuild history so every stored day is
priced the same way: `build-fair-value --all-dates`, then
`evaluate-contracts --all-dates` (about three minutes for a month).

## How a contract is evaluated

1. **Prices** (`transform.py`). Completed-sale medians only. Venues are never
   blended: an input costs the cheaper venue's buy price, an output is worth
   the lower of the venue nets, each at its own fee.
2. **Enumeration** (`rank.py`). Ten inputs from one pool, or n from one pool
   and 10 - n from another, for every pair of pools at the same rarity. Each
   input's float is taken as uniform inside its wear tier, so an outcome near a
   wear boundary is priced as a mix of both wears. About 1.7 million contracts
   a day.
3. **Metrics** (`evaluate.py`). Cost, EV, return, probability of profit, worst
   and 10th-percentile outcome, SD, float headroom, liquidity, then a
   10,000-draw Monte Carlo over price uncertainty.
4. **Filter, then rank.** Probability of profit at least 30%, thinnest outcome
   at least 8 sales in 30 days, inputs buyable within 10% of the modeled cost
   at today's asks. Survivors are ranked by lower-bound return: the return if
   the EV came in one standard deviation low.

Thresholds are in `config/settings.yaml` under `evaluate:`.

## Price sources

| Venue | Requests | Coverage |
| --- | --- | --- |
| Skinport | 2 per pass, no key | Whole catalogue; about 97% of the 8,111 names |
| CSFloat | 500 per day per key, one per name | Every name over $200 daily, then the names in the best-ranked contracts, then a rotating sample of the $5 to $200 tier |

Steam is not a price source and must not be added back (reasons in
`docs/DATA_NOTES.md`). Buff163, DMarket and the paid aggregators have no client
yet.

## Scheduled refresh

`scripts/nightly_refresh.ps1` runs `cs2skins refresh -v`, then
`cs2skins export-site`, and appends to `data/logs/refresh_<date>.log`. It is
registered in Task Scheduler as `cs2skins nightly refresh` at 02:00, 08:00,
14:00 and 20:00. With `-Publish` it also commits `site/data/` (and only that)
and pushes, which triggers the Pages deploy. To re-register (adjust the path,
and drop `-Publish` to keep everything local):

```powershell
$script = 'C:\Users\James Song.DESKTOP-6EJ6PL1\cs2_skin_tradeup\scripts\nightly_refresh.ps1'
$triggers = @(2, 8, 14, 20) | ForEach-Object { New-ScheduledTaskTrigger -Daily -At ("{0:00}:00" -f $_) }
Register-ScheduledTask -TaskName 'cs2skins nightly refresh' -Force `
  -Action  (New-ScheduledTaskAction -Execute 'powershell.exe' `
              -Argument ('-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + $script + '" -Publish')) `
  -Trigger $triggers `
  -Settings (New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun -ExecutionTimeLimit (New-TimeSpan -Hours 2) -Hidden)
```

Use these cmdlets, not `schtasks /Create` (it mangles the quoted path), and keep
`-WindowStyle Hidden`: closing a visible window kills the run mid-write. The
refresh missed 7 of the first 25 days because the PC was asleep; `-WakeToRun`
is there for that.

## Dashboard

`site/` is a static page (plain HTML, CSS and JS, no build step) that reads
`site/data/*.json`. Preview it locally:

```bash
cs2skins export-site
python -m http.server 8000 --directory site    # then open http://localhost:8000
```

It is not published yet. Two steps, both the owner's:

1. Decide whether to publish. The repository is public, so pushing `site/data/`
   publishes Skinport-derived prices, and Skinport's terms say nothing either
   way (`docs/PRICING_VALIDATION.md`, section 5). Per-item CSFloat prices are
   always withheld.
2. In the GitHub repository: Settings > Pages > Source: GitHub Actions. Then
   run `scripts\nightly_refresh.ps1 -Publish` once, and re-register the
   scheduled task with `-Publish` as above.

`.github/workflows/pages.yml` then deploys `site/` on every push to main that
touches it. `site/data/` is the only generated data that is ever committed.

## Database

| Layer | Tables |
| --- | --- |
| raw | `raw_ingest` (one row per pull, payloads under `data/raw`) |
| metadata | `skins`, `items`, `collections`, `collection_skins`, `crates`, `crate_rare_pool`, `collection_crates` |
| universe | `collection_rarity_counts`, `tradeup_pools`, `tradeup_outcomes`, `pricing_universe` |
| observation | `price_observations` (append only), `fx_rates` |
| analysis | `fair_value`, `contract_evaluations`, `contract_inputs`, `contract_outcomes`, `csfloat_topup_queue`, `events`, `event_candidates` |

Notebooks should read the analysis layer and the views: `v_ranked_contracts`
(the latest ranked table) and `v_contract_outcomes` (every pool's outcomes with
the latest fair value). `notebooks/01_one_contract.ipynb` rebuilds one contract
by hand, `02` is the pricing validation, `03` the time-series work.

Before writing a query:

- **Item grain is `(skin_id, variant, wear)`, not `market_hash_name`.** Doppler
  phases share one name, so 122 names are flagged `phase_ambiguous` and their
  price must never be used as a variant price.
- **Venues are compared, never blended.** `buy_venue` and `sell_venue` say
  which venue each side was priced on; both venues' medians stay on the row.
- **`contract_evaluations` has one row per contract per day**, only for
  contracts worth keeping: positive EV, liquid and buyable, plus the best
  contract of every single pool. `passes_filters` and `rank` mark the ranked
  ones. `family_id` groups contracts over the same collections.
- **Low-quality prices are flagged, not dropped**: `thin_volume`,
  `used_listing`, and `confidence` (`high`, `medium`, `low`).

## Configuration

No fee, URL or rate limit is hard-coded in `src/`.

- `config/fees.yaml`: venue fees, executable vs reference venues, fair-value
  tiers, the output rule and the minimum sale count. Only Skinport's fee is
  `confirmed: true`.
- `config/settings.yaml`: storage, endpoints, rate limits, which rarities and
  variants are priced, and the evaluator, validation, dynamics, optimizer and
  site settings. Souvenirs and the knife/glove route are off.
- `config/events.yaml`: curated Valve timeline. `cs2skins harvest-events`
  pulls candidates from Steam news; promote real ones by hand.
