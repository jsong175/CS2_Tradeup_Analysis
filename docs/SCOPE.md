# CS2 skin economy project scope

Nov 7, 2026 · @james

## Project in one paragraph

Build a trade-up contract evaluator for CS2 that prices every input and outcome at a defensible fair value, then ranks contracts by expected profit and risk. Phase 1 is pure arithmetic on top of probability you already know. Phase 2 uses the same price data to study how contract profitability moves over time and around Valve updates, which is the forecasting question in a form that is actually answerable. The three things you were unsure about (what a skin is really worth, how the contract picks its output, and which metrics matter) are each settled below, with the evidence.

## How trade-up contracts work (rules as of November 2026)

Your instinct was right: the set of possible outputs is fixed by your inputs, and so is the output float. Only which outcome you get is random. The rules changed twice in the past year, so any guide or dataset from before October 2025 describes a system that no longer exists.

**Contract types**

| Contract | Inputs | Output | Since |
| --- | --- | --- | --- |
| Standard | 10 skins, same rarity, all normal or all StatTrak | 1 skin, one rarity higher, from one of the input collections | 2013 |
| Covert to knife/glove | 5 Covert skins | 1 knife or glove from the case of one of the inputs | 22 Oct 2025 |
| Souvenir inputs | Souvenir skins allowed alongside normal ones; souvenir attributes are stripped and the output is a normal skin | Same as standard | 21 May 2026 |

A collection with no skin at the next rarity cannot produce an output, so inputs from such a collection are simply invalid. Rarity ladder: Consumer, Industrial, Mil-Spec, Restricted, Classified, Covert, then (5-input route only) knives and gloves.

**Which skin comes out**

Two-step draw. First a collection is chosen with probability equal to its share of the inputs. Then one skin at the target rarity is drawn uniformly from that collection.

```latex
P(\text{outcome } j \text{ in collection } c) = \frac{n_c}{N} \cdot \frac{1}{k_c}
```

where n\_c is the number of inputs from collection c, N is 10 (or 5 for the Covert route) and k\_c is the number of skins at the target rarity in c. Example: 9 inputs from a collection with 1 outcome and 1 input from a collection with 3 outcomes gives 90% to the single skin and 3.33% to each of the other three.

Older CS:GO guides describe a "ballot per outcome" model where collections with more outcomes got more weight. Post-October 2025 sources agree the current model is per input, as above. Treat this as the working assumption and verify it empirically (see Open questions).

**Output float**

The float is deterministic. Each input float is first normalized to its own skin's float range, the normalized values are averaged, and the average is mapped onto each possible outcome's range.

```latex
w = \frac{1}{N}\sum_{i=1}^{N} \frac{f_i - \min_i}{\max_i - \min_i}, \qquad f_{out,j} = \min_j + w\,(\max_j - \min_j)
```

Before October 2025 the raw floats were averaged with no normalization. The change was not in the patch notes and was reverse-engineered by players, which is why so many pre-2026 calculators are wrong. Two consequences matter for the model:

- A low raw float is only a good input relative to its own skin's range. A 0.01 float on a skin capped at 0.00 to 0.08 normalizes to 0.125, which is a worse input than a 0.05 float on a 0.00 to 1.00 skin (normalizes to 0.05). Tightly capped skins that look Factory New contribute far less than their raw float suggests, so input float caps now matter as much as output caps.
- One contract yields a different float for every possible outcome, so one contract can produce Factory New on one outcome and Field-Tested on another. Price each outcome at its own wear tier.

Wear tiers by float: Factory New below 0.07, Minimal Wear 0.07 to 0.15, Field-Tested 0.15 to 0.38, Well-Worn 0.38 to 0.45, Battle-Scarred 0.45 and up. Price is a step function of float, so the optimization target is usually "land w just under a tier boundary for the outcomes that matter".

## What a skin is actually worth

There is no single true price. Each marketplace is its own liquidity pool with its own fee, currency and buyer base, and gaps of 5 to 20% between venues on the same item and wear are normal. Your observation holds up: Steam is a fine reference for cheap, high-volume items and a poor one for anything expensive. The fix has two parts: separate executable prices from reference prices, and define fair value per price tier using the most liquid venue you can actually trade on.

**Executable vs reference prices**

An executable price is one you can transact at from the US for cash: CSFloat, Skinport, DMarket and similar Western venues. Only executable prices enter the EV and profit metrics. Steam is excluded from pricing as of 2026-11-09 (see below). A reference price is a benchmark you cannot trade at but that the market watches. Buff163 and YouPin (China) are the main ones: Buff163 has the largest transaction volume of any CS2 marketplace and a fee near 2.5%, so Western aggregators and traders quote it as the benchmark, but buying or selling there requires a Chinese phone number, real-name ID verification and Alipay or WeChat Pay. Use Buff163 only as a leading indicator and a sanity check on stale or manipulated Western listings, never as a value in the EV.

**Why Steam is not a price source**

- Steam charges about 15% to the seller and pays out in wallet funds that cannot be withdrawn, so serious sellers list elsewhere and Steam asks run 10 to 30% above third-party venues on high-tier items.
- Steam has a listing cap (reported at $2,000), so knives and gloves above it have no Steam price at all.
- Steam prices by item name only. Float, pattern and Doppler phase are invisible, so a 0.001 float or a Ruby phase shows the same price as a generic copy. Third-party sites price those attributes separately.
- Western third-party venues (CSFloat, Skinport, DMarket) have lower fees and float-aware pricing, and they are where a US trader actually exits. Their completed-sales data is thinner than Steam's on cheap items but far better on expensive ones.
- Steam's market endpoints allow roughly 200 to 300 requests per hour per IP and then block every market endpoint for hours (measured 2026-11-08 and 09, see `docs/DATA_NOTES.md`). A daily pass over about 5,000 cheap-tier names is not feasible, while Skinport returns the whole catalogue in two requests.
- Steam wallet funds cannot be withdrawn, so a Steam price is not comparable to a cash price. Pricing inputs on Steam and outputs on cash venues mixes two currencies in one profit number.

**Fair-value rule for this project**

| Price tier (approx.) | Executable reference (used in EV) | Why | Cross-check (not in EV) |
| --- | --- | --- | --- |
| Under about $5 (most trade-up inputs) | Skinport median of completed sales (30-day window); CSFloat sales where the name has been requested, combined by rule 6 | Bulk data, and cash prices consistent with the output side | Lowest listing on the same venue; Buff163 median |
| $5 to $200 (most outputs) | CSFloat and Skinport completed-sale medians, converted to USD, combined by rule 6 (not blended) | Where a US trader actually sells; Steam ask is inflated by the fee | Buff163 median |
| Over $200, knives, gloves, Doppler phases | CSFloat sold-price history for the exact variant | Steam is capped or missing; variant-level pricing needed | Buff163 variant price, manual check against listings |

Rules that apply at every tier:

1. Use completed sales, not the lowest listing. The cheapest ask is often stale or a manipulation; the last few sales are the price. Aggregators expose both listing counts and completed sales, and they are different numbers.
2. Value an output at what you can sell it for, net of fee, on the venue you would actually use. Value an input at what you must pay to buy it, including that venue's buyer fee if any. The same skin therefore has two prices in the model, and the gap between them is the first thing that kills marginal contracts.
3. Weight by volume. A skin with 3 sales in 30 days has a noisy price; carry the sale count and a dispersion measure (IQR of recent sale prices) next to every price so the EV calculation can propagate uncertainty.
4. Never average Doppler or Gamma Doppler phases into one price. A Ruby or Sapphire can be 10 to 30 times a Phase 4. The same caution applies to pattern-indexed skins (Case Hardened blue gems, fades).
5. Keep prices in native currency with a timestamp and convert to USD at the daily rate, so FX moves on Buff163 (CNY) and Skinport (EUR) do not show up as fake skin returns.
6. Do not blend venues (decision 2026-12-02, replaces the cross-venue median). Where both CSFloat and Skinport have a completed-sale price, an input is priced at the cheaper venue's buy price, since that is where you would buy it, and the venue is recorded on the row. An output is priced at the lower of the two venue nets for now: CSFloat's raw sale medians include sticker and low-float premiums (see `docs/DATA_NOTES.md`), so taking the higher net would systematically pick the inflated number. Phase 2 measured this (2026-12-02, `docs/PRICING_VALIDATION.md`): the raw CSFloat median is not inflated at the median (ratio to `base_price` 1.00) but is more than 5% high on one item in five, and CSFloat's seller fee could not be confirmed, so outputs stay on the lower net until that fee is confirmed from a real sale. The switch is `fair_value.output_rule`. CSFloat's 500 requests per day cannot cover the cheap tier, so cheap inputs are Skinport-only unless a contract ranks high enough to be queued for a CSFloat check (Phase 1).
7. A modeled cost must be payable (added 2026-12-02). A 30-day sale median can sit below every current listing. Rule 1 still holds, so the cost is the completed-sale price, but a contract is dropped from the ranking when an input has no listing or when its inputs at today's lowest asks cost more than 10% above the modeled cost (`evaluate.max_ask_premium`). The cost at ask is stored beside the modeled cost.
8. A venue's fee is applied the way the venue applies it. Skinport rounds its fee up to the eurocent, so the minimum fee is 0.01 EUR, which is a quarter of the price of a 0.04 EUR skin. `fee_increment` in `config/fees.yaml`.

Two diagnostics before trusting any venue for a tier. First, regress log(Skinport median sale) on log(CSFloat median sale) across items in that tier. A slope near 1 with a tight residual means the two cash venues agree up to a constant fee factor; a loose fit marks a tier where a single-venue price should not be trusted. Second, measure the Western-to-Buff163 spread by tier over time. If it is a near-constant fee multiple, Buff163 history (which aggregators carry in depth) becomes a usable proxy for backfilling Western history where Western sales are thin.

## Metrics for each contract

Your minimum set (input cost, expected output price, hit probability) is the right core. The refinements below are what separate a ranking that looks good from one that survives contact with the market. Every contract is a discrete random variable: outcome j occurs with probability p\_j and pays v\_j (net sale price at its own wear tier). Cost C is the sum of input purchase prices.

| Metric | Definition | Why it matters |
| --- | --- | --- |
| Cost C | Sum of the 10 (or 5) input prices at the buy venue, including buyer fees | Denominator for everything |
| Expected value EV | Sum of p\_j times v\_j, with v\_j net of the sell venue's fee | The headline number; positive EV after fees is rare |
| Expected return | (EV minus C) / C | Comparable across contracts of different size |
| Probability of profit | Sum of p\_j over outcomes where v\_j is greater than C | Separates steady earners from lottery tickets with the same EV |
| Downside | Worst outcome, and the 10th percentile payoff | How much you lose when the common outcome hits |
| Variance and SD | Standard spread of the payoff distribution | Many positive-EV contracts have SD several times the EV |
| Return per unit risk | Expected return divided by SD of return | A Sharpe-style ranking; prefer this to raw EV when choosing among positives |
| Float headroom | Distance of w from the nearest wear boundary on each outcome | Tells you how fragile the wear projection is to a slightly different input |
| Liquidity score | Recent sale count and median days-to-sell of each outcome | A $400 EV is worthless if the outcome sells twice a month |
| Price confidence | Dispersion of recent sales for each outcome, propagated into an EV interval via Monte Carlo | Lets you rank by lower-bound EV rather than point estimate |
| Capital turnover | Expected days from buying inputs to cashing out | Any trade hold on items bought on third-party venues delays the contract (length to be confirmed, see open questions); affects annualized return |
| EV stability | How much the contract's EV moved over the past 30 days of price history | Phase 2 input; a contract that was positive yesterday and negative today is noise |

**Fees to hard-code**

| Venue | Seller fee | Notes |
| --- | --- | --- |
| Buff163 | 2.5% in config, unconfirmed | CNY, Chinese payment rails. An undated official notice cuts it to 1.5%. Reference only. |
| CSFloat | 2% in config, unconfirmed | USD, float-aware. Terms state only a ceiling of 5%; the 2% is from a 2021 blog post. No buyer fee (confirmed). |
| Skinport | 8%, confirmed 2026-12-02 | EUR. Rounded up to the eurocent. 6% above 1000 EUR, 2% private. Was 12% until 2025-07-18. |
| DMarket | 10% in config, unconfirmed | USD. Published range is 2% (liquid) to 10% (illiquid), set per item. No client. |

Checked against each venue's own pages on 2026-12-02; quotes and sources are in `docs/PRICING_VALIDATION.md`. Fees live in `config/fees.yaml`, never in code, and every fair-value row carries whether the fees behind it are confirmed.

**How to rank**

Filter first, then rank. Drop any contract whose probability of profit is below a floor you choose (30% in config) or whose outcomes have fewer than a minimum number of recent sales (8, estimated in Phase 2), or that fails the buyability check in rule 7. Rank survivors by lower-bound expected return (point estimate minus one SD of the Monte Carlo EV distribution). Report the full table so a reader can see the trade-off between EV, hit rate and liquidity rather than a single score.

Two uncertainties are kept apart in the Monte Carlo. Payoff risk is which outcome you draw and what that one copy then sells for; it gives the SD, the 10th percentile and the probability of profit. EV uncertainty is how well each median is known (its standard error shrinks with the sale count); its SD is what the lower bound subtracts. Skinport gives window aggregates, not sales, so the spread of a sale is fitted from the median, the minimum and the count.

## Data sources and collection plan

Three kinds of data are needed: static item metadata, current prices with volume, and price history. The first is free and easy. The other two are where the effort goes.

| Need | Source | Access | Notes |
| --- | --- | --- | --- |
| Item metadata: collection, rarity, min and max float, StatTrak and souvenir flags, case contents | [ByMykel CSGO-API](https://github.com/ByMykel/CSGO-API) (skins\_not\_grouped.json, collections.json, crates.json) | Static JSON on GitHub, no key; use the raw.githubusercontent.com path, the GitHub Pages host 404s for some files | Parsed from Valve's items\_game.txt; this alone defines every possible contract |
| Third-party current prices and sales | CSFloat API (listings, sales history per market\_hash\_name); Skinport public API; Buff163 has no official public API | Free keys, strict rate limits (CSFloat blocks bursts within about 60 seconds) | Skinport is bulk and keyless: /v1/items and /v1/sales/history each return the whole catalogue in one request. CSFloat sales include float, so this is the float-aware price source |
| Cross-market history in one schema | Aggregators: [CSPriceAPI](https://cspriceapi.com/historical-data), Pricempire, SteamAnalyst, SteamWebAPI | Free tiers with limits; paid for depth | CSPriceAPI covers 13+ markets with daily and hourly history and separates listing counts from completed sales; check free-tier depth before relying on it |
| Valve update timeline (for Phase 2 event study) | Steam news for app 730; Pricempire's updates page tags market impact | Public | Hand-build a table of dated events: case retirements, operations, the 22 Oct 2025 and 21 May 2026 trade-up changes |

**Collection plan**

1. Pull the metadata once and build the contract universe: for every collection and rarity, the list of inputs and outputs with float ranges. Store as a small relational set (items, collections, outcomes).
2. Decide the item universe for pricing. Every skin at Mil-Spec through Covert in collections that have a next-tier outcome, in every wear, normal and StatTrak. That is on the order of a few thousand market\_hash\_names.
3. Snapshot prices daily. For each item, store venue, timestamp, lowest ask, median sale, sale count, native currency. Start with Skinport (bulk, completed sales) and CSFloat (float-aware, API key). Add an aggregator if the free tier covers enough items for the mid and high tiers.
4. History accumulates from daily snapshots starting 2026-11-08. Anything earlier, including the October 2025 change, needs an aggregator; see open questions.
5. Respect rate limits and terms. A full daily pass should be a handful of bulk requests. Run it as a scheduled job, cache aggressively, and never scrape HTML pages when a JSON endpoint exists.

**Storage**

SQLite or DuckDB is enough. Three tables: items (metadata), prices (one row per item, venue, timestamp) and events (dated Valve changes). Everything downstream is a query plus pandas.

## Analysis plan

Six phases. Each one produces something usable on its own, so the project has a result even if you stop early.

| Phase | What you build | Methods | Deliverable | Rough effort |
| --- | --- | --- | --- | --- |
| 0. Foundations | Metadata load, contract universe, price snapshot pipeline, fee config | Data engineering, SQL | Database that refreshes daily | 1 to 2 weeks |
| 1. Contract evaluator | EV, probability of profit, downside, SD, float headroom, liquidity for every feasible single- and two-collection contract | Discrete probability, Monte Carlo over price uncertainty | Ranked contract table and a notebook that explains one contract end to end | 1 to 2 weeks |
| 2. Pricing validation | Cross-venue agreement (Skinport vs CSFloat) by price tier and cheap-tier liquidity; the fair-value rule tested, not assumed | Log-log regression, residual analysis by tier, bootstrap CIs | Short write-up: which tiers have a trustworthy cash price, with the minimum sale count estimated from data | 1 week |
| 3. Market dynamics | How contract EV and skin prices respond to Valve changes and case retirements; whether profitable contracts get arbitraged away and how fast | Event study with pre- and post-windows, log returns, autocorrelation; optional ARIMA vs naive baseline | Event-study plots and a half-life estimate for contract profitability | 2 to 3 weeks |
| 4. Optimizer (stretch) | Given a budget and a target outcome, choose inputs that maximize lower-bound EV subject to float landing in the desired tier | Integer programming (scipy milp or pulp), greedy heuristic | Tool that proposes contracts from live prices | 1 to 2 weeks |
| 5. Dashboard | Static page on GitHub Pages listing the most profitable contracts from the latest refresh, with filters and per-contract detail | JSON export from the evaluator, plain HTML and JS, GitHub Actions deploy | Public URL that updates after each refresh | 1 week |

**Phase 1 detail**

Start with single-collection contracts (10 inputs from one collection). There are only a few hundred of these and the odds are trivial (1 / k for each outcome). That gives a working evaluator fast. Then add two-collection contracts, which is where the interesting EV shapes live: nine inputs from a collection with a boring, cheap outcome plus one from a collection with an expensive outcome. Keep the combinatorics under control by only mixing collections at the same rarity whose outcomes are priced.

For each contract, simulate 10,000 draws where both the outcome and each outcome's price are random (price drawn from recent sales). Report the mean, SD, 10th percentile and probability of profit from the simulation. This replaces the hand-written variance formula and handles price uncertainty for free.

As built (2026-12-02): inputs are items (a skin at a wear) evaluated at a representative float, the midpoint of the wear tier clipped to the skin's range, and a contract is flagged float-sensitive when any outcome changes wear tier inside that range. Each pool's candidate inputs are cut to the items no other item beats on both price and normalized float, which keeps a day's enumeration to about 1.7 million contracts. Contracts with a positive EV that clear the liquidity and buyability floors are stored daily (plus the best contract of every single pool, whatever its sign), so Phase 3 has a history. The "Limited Edition Item" pool is excluded as not tradeable (assumption, see open questions).

Input float model (decision 2026-12-02): an input's float is uniform inside its wear tier, not fixed at the midpoint (`evaluate.input_float_model: uniform`). The midpoint rule made the ranking pick contracts that land a hair under a wear boundary: 75% of the published top 300 had under 0.005 of float headroom, and 202 of them had been positive on all 18 days. Re-pricing those 300 on Skinport medians gave a median return of +21% at the midpoint, +6% with uniform floats and -37% at three quarters of the way through the tier. Each outcome is now priced as a probability-weighted mix of the wears its float can reach (w treated as normal, SD from the tier widths), and `contract_outcomes` holds one row per outcome and wear. Uniform is still an assumption: cheap listings may sit at the bad end of a tier, which only real listing floats can show. The optimizer still uses the point float with `optimize.w_margin`. History before the change is on the old model until `cs2skins evaluate-contracts --all-dates` is rerun.

**Phase 3 detail**

The event list is small but strong: the 22 Oct 2025 knife and float-normalization change (the Covert market reportedly lost close to $2 billion in value), the 21 May 2026 souvenir change (souvenir input prices spiked), plus every case retirement and operation launch in the window. For each event, estimate abnormal log returns in a window around the date for affected items versus a control group of unaffected items. The treatment groups are easy to define from metadata: Covert skins in cases with knives, low-tier souvenir skins, and so on. This is a difference-in-differences design, which is regression you already know.

The second Phase 3 question is arbitrage speed. Take the daily ranked contract table from Phase 1, mark every contract that is positive-EV on a given day, and track how many days it stays positive. The distribution of those durations tells you how efficient the market is, and whether a forecast could ever help.

As built (2026-12-02): both curated events predate the snapshots, so no event has been estimated. Run on placebo dates, the difference-in-differences design rejects on 5 of 13, far above the 1 in 20 it should, because items share a daily shock that a per-item standard error ignores. It needs a standard error clustered by day and a price-matched control group before it is used on a real event. The arbitrage-speed half is usable now: by Kaplan-Meier, half of newly positive contract families are no longer positive after about 7 days, on 18 observed days with 7 missing. AR(1) on returns does not beat the naive forecast.

**Phase 4 detail**

For a budget, and optionally a target outcome and wear, the optimizer picks integer counts of candidate inputs across any number of collections. The objective (expected value minus cost, with each outcome shrunk by one standard error of its median) is linear only while every outcome's wear is fixed, so the normalized-float axis is cut wherever any outcome changes tier and one integer program is solved per segment with scipy `milp`. A margin keeps the solution clear of the wear boundary above it. The greedy baseline is the best ten-of-one-item contract.

**Phase 5 detail**

The dashboard depends only on Phases 1 and 2, so it is built right after them; Phases 3 and 4 add history and a budget tool to it later. The refresh keeps running on the local PC and pushes a small generated `site/data/` folder, which a GitHub Actions workflow publishes. The page shows the same filtered ranking as Phase 1 (lower-bound expected return), states when prices were taken, and says plainly that the odds model and fees are unverified where that is still true. The full step list is in `CLAUDE.md`.

## Open questions

- [ ] Confirm the current odds model empirically. The per-input model above is what post-October 2025 sources describe, but Valve has never published it. A cheap test: run 20 to 30 real two-collection contracts with cheap Consumer-grade inputs and compare the outcome frequencies to the predicted probabilities with a chi-square test.
- [ ] Confirm the float formula the same way: predicted versus actual output float on those test contracts should match to several decimal places.
- [ ] Pin down exact current fees for each venue from the venues' own pages, including buyer-side fees and seller tiers. Done for Skinport (8%, 2026-12-02). Still open: the CSFloat seller fee actually charged (terms give only a 5% ceiling), and whether Skinport charges buyers anything.
- [ ] Decide how Phase 3 gets pre-November 2026 history: one paid aggregator month, or rescope the event study to events after snapshots began (2026-11-08).
- [ ] Measure the Western-to-Buff163 spread by tier. If it is stable, Buff163 history can backfill thin Western sales data; if not, Buff163 stays a reference only.
- [x] Decide whether StatTrak contracts are in scope for Phase 1. Included behind `evaluate.variants.stattrak` (on); the sale-count floor removes most of the thin ones. Turn the flag off to drop them.
- [ ] Decide whether to model the Covert to knife route. The outcome set per case can be large (every knife finish and wear in that case), so pricing it well needs variant-level data.
- [x] Set `CSFLOAT_API_KEY` and verify the CSFloat sales-history path in `config/settings.yaml`. Verified 2026-11-10.
- [ ] Before the first public deploy, check the Skinport and CSFloat API terms on republishing derived prices on a public page. Checked 2026-12-02 (`docs/PRICING_VALIDATION.md`, section 5): Skinport's terms and API docs are silent, CSFloat's terms restrict distribution, so per-item CSFloat prices are withheld from the site. The owner still has to decide whether to publish Skinport-derived prices; until then the scheduled job does not push `site/data/`.
- [ ] Confirm cheap inputs can actually be bought on cash venues at the modeled price (minimum order size, trade hold). Partly handled by the buyability filter (rule 7), which compares against the lowest ask but knows nothing about that listing's float, minimum order size or trade hold.
- [ ] Confirm the "Limited Edition Item" collection is not a valid trade-up pool. It is excluded on that assumption because it priced as a risk-free +190% contract.
- [ ] The top of the ranking still shows lower-bound returns of 30 to 45% on float-sensitive contracts. Find out how much is the mid-tier float assumption: pull real listing floats for the inputs of a few top contracts and re-evaluate.
- [ ] Give the event study a standard error clustered by day and a price-matched control group; it over-rejects on placebo dates.
- [ ] The refresh missed 7 of 25 days. Keep the PC awake for the scheduled runs or move the refresh.

## Sources

Trade-up mechanics and the 2025 and 2026 changes

- [CSDB: CS2 Trade Up Contracts, how they actually work](https://csdb.gg/trade-up-contracts-guide/)
- [TradeUpSpy: trade up guide, 2025 update](https://www.tradeupspy.com/tools/trade-up-guide)
- [Steam Community guide: trade ups and floats after the Retakes update](https://steamcommunity.com/sharedfiles/filedetails/?id=3594575259)
- [PirateSwap: Valve's October trade-up changes](https://pirateswap.com/blog/article/cs2-trade-up-changes-october-profit)
- [SteamDB: CS2 trade-up contract guide](https://steamdb.com/en/articles/cs2-trade-up-contract-guide)
- [CSDelta: weighted float vs normal average](https://csdelta.com/blog/cs2-weighted-float-vs-normal-average-trade-ups-2026)
- [Pricempire: CS2 update of 22 May 2026, souvenir trade-ups](https://pricempire.com/cs2-updates/counter-strike-2-update-66793646)
- [Skinbase: souvenir trade ups after the 2026 change](https://skinbase.io/blog/cs2-souvenir-trade-ups-2026)
- [CaseBattles: trade-up contracts in 2026](https://casebattles.gg/blog/cs2-trade-up-contracts-guide)

Pricing across marketplaces

- [Skinbase: why CS2 skin prices differ between marketplaces](https://skinbase.io/blog/why-cs2-skin-prices-differ-between-marketplaces)
- [Skinbase: pros and cons of popular marketplaces](https://skinbase.io/blog/the-pros-and-cons-of-popular-cs2-skin-marketplaces)
- [CS2FloatChecker: marketplace comparison 2025](https://cs2floatchecker.com/blog/marketplace-comparison)
- [SteamAnalyst methodology](https://www.steamanalyst.com/methodology)
- [CSPriceAPI: sale volume vs listing count](https://cspriceapi.com/resources/how-to-get-cs2-sale-volume.md)
- [CSPriceAPI: data coverage](https://cspriceapi.com/docs/data-coverage.md)

Data access

- [ByMykel CSGO-API](https://github.com/ByMykel/CSGO-API)
- [CSGO-API discussion on float caps](https://www.github.com/ByMykel/CSGO-API/discussions/102)
- [Hridaya Steam Market Tracker: authentication and rate limits](https://www.mintlify.com/AjaXsb/Hridaya_Steam_Market_Tracker/configuration/authentication)
- [csfloat-rs: unofficial CSFloat API client](https://docs.rs/crate/csfloat-rs/latest)
- [CSPriceAPI: historical data](https://cspriceapi.com/historical-data)

Most of these are trading-site blogs rather than Valve documentation, since Valve publishes almost nothing about the contract. Where they disagree (odds model, exact fees), the doc says so and lists the check to run.
