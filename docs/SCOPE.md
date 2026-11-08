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

- A float of 0.01 on a skin capped at 0.08 to 1.00 is a terrible input (normalized to about 0), but the same 0.01 on a 0.00 to 0.80 skin is excellent. Input float caps now matter as much as output caps.
- One contract yields a different float for every possible outcome, so one contract can produce Factory New on one outcome and Field-Tested on another. Price each outcome at its own wear tier.

Wear tiers by float: Factory New below 0.07, Minimal Wear 0.07 to 0.15, Field-Tested 0.15 to 0.38, Well-Worn 0.38 to 0.45, Battle-Scarred 0.45 and up. Price is a step function of float, so the optimization target is usually "land w just under a tier boundary for the outcomes that matter".

## What a skin is actually worth

There is no single true price. Each marketplace is its own liquidity pool with its own fee, currency and buyer base, and gaps of 5 to 20% between venues on the same item and wear are normal. Your observation holds up: Steam is a fine reference for cheap, high-volume items and a poor one for anything expensive. The fix has two parts: separate executable prices from reference prices, and define fair value per price tier using the most liquid venue you can actually trade on.

**Executable vs reference prices**

An executable price is one you can transact at from the US: Steam, CSFloat, Skinport, DMarket and similar Western venues. Only executable prices enter the EV and profit metrics. A reference price is a benchmark you cannot trade at but that the market watches. Buff163 and YouPin (China) are the main ones: Buff163 has the largest transaction volume of any CS2 marketplace and a fee near 2.5%, so Western aggregators and traders quote it as the benchmark, but buying or selling there requires a Chinese phone number, real-name ID verification and Alipay or WeChat Pay. Use Buff163 only as a leading indicator and a sanity check on stale or manipulated Western listings, never as a value in the EV.

**Why Steam diverges at the top**

- Steam charges about 15% to the seller and pays out in wallet funds that cannot be withdrawn, so serious sellers list elsewhere and Steam asks run 10 to 30% above third-party venues on high-tier items.
- Steam has a listing cap (reported at $2,000), so knives and gloves above it have no Steam price at all.
- Steam prices by item name only. Float, pattern and Doppler phase are invisible, so a 0.001 float or a Ruby phase shows the same price as a generic copy. Third-party sites price those attributes separately.
- Western third-party venues (CSFloat, Skinport, DMarket) have lower fees and float-aware pricing, and they are where a US trader actually exits. Their completed-sales data is thinner than Steam's on cheap items but far better on expensive ones.

**Fair-value rule for this project**

| Price tier (approx.) | Executable reference (used in EV) | Why | Cross-check (not in EV) |
| --- | --- | --- | --- |
| Under about $5 (most trade-up inputs) | Steam median of recent sales | Deep volume, casual buyers, fees are small in absolute terms | CSFloat or Skinport listing; Buff163 median |
| $5 to $200 (most outputs) | Median of CSFloat and Skinport completed sales, converted to USD | Where a US trader actually sells; Steam ask is inflated by the fee | Steam median sale, Steam buy-order top, Buff163 median |
| Over $200, knives, gloves, Doppler phases | CSFloat sold-price history for the exact variant | Steam is capped or missing; variant-level pricing needed | Buff163 variant price, manual check against listings |

Rules that apply at every tier:

1. Use completed sales, not the lowest listing. The cheapest ask is often stale or a manipulation; the last few sales are the price. Aggregators expose both listing counts and completed sales, and they are different numbers.
2. Value an output at what you can sell it for, net of fee, on the venue you would actually use. Value an input at what you must pay to buy it, including that venue's buyer fee if any. The same skin therefore has two prices in the model, and the gap between them is the first thing that kills marginal contracts.
3. Weight by volume. A skin with 3 sales in 30 days has a noisy price; carry the sale count and a dispersion measure (IQR of recent sale prices) next to every price so the EV calculation can propagate uncertainty.
4. Never average Doppler or Gamma Doppler phases into one price. A Ruby or Sapphire can be 10 to 30 times a Phase 4. The same caution applies to pattern-indexed skins (Case Hardened blue gems, fades).
5. Keep prices in native currency with a timestamp and convert to USD at the daily rate, so FX moves on Buff163 (CNY) and Skinport (EUR) do not show up as fake skin returns.

Two diagnostics before trusting any venue for a tier. First, regress log(Steam median sale) on log(CSFloat median sale) across items in that tier. A slope near 1 with a tight residual means Steam is a reliable proxy up to a constant fee factor; a loose fit or a slope that bends at the top end is the empirical version of your intuition, and it tells you exactly where to switch venues. Second, measure the Western-to-Buff163 spread by tier over time. If it is a near-constant fee multiple, Buff163 history (which aggregators carry in depth) becomes a usable proxy for backfilling Western history where Western sales are thin.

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
| Capital turnover | Expected days from buying inputs to cashing out | Steam has a 7-day trade hold on purchased items; affects annualized return |
| EV stability | How much the contract's EV moved over the past 30 days of price history | Phase 2 input; a contract that was positive yesterday and negative today is noise |

**Fees to hard-code**

| Venue | Seller fee | Notes |
| --- | --- | --- |
| Steam Community Market | about 15% | Wallet funds only, listing cap, 7-day hold on purchases |
| Buff163 | about 2.5% | CNY, Chinese payment rails, hard for Western users to withdraw |
| CSFloat | about 2% (some sources say up to 8% depending on tier) | USD, float-aware |
| Skinport | about 6 to 12% depending on seller tier | EUR |
| DMarket | about 5 to 7% | USD |

Fee figures are quoted by third-party guides and vary by seller tier and date. Confirm each one against the venue's own fee page before using it in the model, and store them in a config file, not in code.

**How to rank**

Filter first, then rank. Drop any contract whose probability of profit is below a floor you choose (say 30%) or whose outcomes have fewer than a minimum number of recent sales. Rank survivors by lower-bound expected return (point estimate minus one SD of the Monte Carlo EV distribution). Report the full table so a reader can see the trade-off between EV, hit rate and liquidity rather than a single score.

## Data sources and collection plan

Three kinds of data are needed: static item metadata, current prices with volume, and price history. The first is free and easy. The other two are where the effort goes.

| Need | Source | Access | Notes |
| --- | --- | --- | --- |
| Item metadata: collection, rarity, min and max float, StatTrak and souvenir flags, case contents | [ByMykel CSGO-API](https://github.com/ByMykel/CSGO-API) (skins\_not\_grouped.json, collections.json, crates.json) | Static JSON on GitHub, no key | Parsed from Valve's items\_game.txt; this alone defines every possible contract |
| Steam current price and volume | Steam priceoverview and itemordershistogram endpoints | No login; roughly 15 to 20 requests per minute per IP | Gives lowest ask, median sale, 24h volume, and the buy-order book |
| Steam price history (years of daily median and volume) | Steam pricehistory endpoint | Requires logged-in session cookies; same rate limit | Best free long history for cheap items; one request per item, so a few thousand items takes hours at polite rates |
| Third-party current prices and sales | CSFloat API (listings, sales history per market\_hash\_name); Skinport public API; Buff163 has no official public API | Free keys, strict rate limits (CSFloat blocks bursts within about 60 seconds) | CSFloat sales include float, so this is the float-aware price source |
| Cross-market history in one schema | Aggregators: [CSPriceAPI](https://cspriceapi.com/historical-data), Pricempire, SteamAnalyst, SteamWebAPI | Free tiers with limits; paid for depth | CSPriceAPI covers 13+ markets with daily and hourly history and separates listing counts from completed sales; check free-tier depth before relying on it |
| Valve update timeline (for Phase 2 event study) | Steam news for app 730; Pricempire's updates page tags market impact | Public | Hand-build a table of dated events: case retirements, operations, the 22 Oct 2025 and 21 May 2026 trade-up changes |

**Collection plan**

1. Pull the metadata once and build the contract universe: for every collection and rarity, the list of inputs and outputs with float ranges. Store as a small relational set (items, collections, outcomes).
2. Decide the item universe for pricing. Every skin at Mil-Spec through Covert in collections that have a next-tier outcome, in every wear, normal and StatTrak. That is on the order of a few thousand market\_hash\_names.
3. Snapshot prices daily. For each item, store venue, timestamp, lowest ask, median sale, sale count, native currency. Start with Steam (free, deep history) and CSFloat (float-aware, API key). Add an aggregator if the free tier covers enough items for the mid and high tiers.
4. Backfill history for the Steam universe from pricehistory, and for the mid and high tiers from an aggregator, so Phase 2 has at least a year of daily data spanning the October 2025 change.
5. Respect rate limits and terms. Steam allows roughly 15 to 20 requests per minute; a full daily pass of 3,000 items is about 3 hours. Run it as a scheduled job, cache aggressively, and never scrape HTML pages when a JSON endpoint exists.

**Storage**

SQLite or DuckDB is enough. Three tables: items (metadata), prices (one row per item, venue, timestamp) and events (dated Valve changes). Everything downstream is a query plus pandas.

## Analysis plan

Four phases. Each one produces something usable on its own, so the project has a result even if you stop early.

| Phase | What you build | Methods | Deliverable | Rough effort |
| --- | --- | --- | --- | --- |
| 0. Foundations | Metadata load, contract universe, price snapshot pipeline, fee config | Data engineering, SQL | Database that refreshes daily | 1 to 2 weeks |
| 1. Contract evaluator | EV, probability of profit, downside, SD, float headroom, liquidity for every feasible single- and two-collection contract | Discrete probability, Monte Carlo over price uncertainty | Ranked contract table and a notebook that explains one contract end to end | 1 to 2 weeks |
| 2. Pricing validation | Steam vs third-party reliability by price tier; the fair-value rule tested, not assumed | Log-log regression, residual analysis by tier, bootstrap CIs | Short write-up: where Steam is trustworthy, with the cutoff estimated from data | 1 week |
| 3. Market dynamics | How contract EV and skin prices respond to Valve changes and case retirements; whether profitable contracts get arbitraged away and how fast | Event study with pre- and post-windows, log returns, autocorrelation; optional ARIMA vs naive baseline | Event-study plots and a half-life estimate for contract profitability | 2 to 3 weeks |
| 4. Optimizer (stretch) | Given a budget and a target outcome, choose inputs that maximize lower-bound EV subject to float landing in the desired tier | Integer programming (scipy milp or pulp), greedy heuristic | Tool that proposes contracts from live prices | 1 to 2 weeks |

**Phase 1 detail**

Start with single-collection contracts (10 inputs from one collection). There are only a few hundred of these and the odds are trivial (1 / k for each outcome). That gives a working evaluator fast. Then add two-collection contracts, which is where the interesting EV shapes live: nine inputs from a collection with a boring, cheap outcome plus one from a collection with an expensive outcome. Keep the combinatorics under control by only mixing collections at the same rarity whose outcomes are priced.

For each contract, simulate 10,000 draws where both the outcome and each outcome's price are random (price drawn from recent sales). Report the mean, SD, 10th percentile and probability of profit from the simulation. This replaces the hand-written variance formula and handles price uncertainty for free.

**Phase 3 detail**

The event list is small but strong: the 22 Oct 2025 knife and float-normalization change (the Covert market reportedly lost close to $2 billion in value), the 21 May 2026 souvenir change (souvenir input prices spiked), plus every case retirement and operation launch in the window. For each event, estimate abnormal log returns in a window around the date for affected items versus a control group of unaffected items. The treatment groups are easy to define from metadata: Covert skins in cases with knives, low-tier souvenir skins, and so on. This is a difference-in-differences design, which is regression you already know.

The second Phase 3 question is arbitrage speed. Take the daily ranked contract table from Phase 1, mark every contract that is positive-EV on a given day, and track how many days it stays positive. The distribution of those durations tells you how efficient the market is, and whether a forecast could ever help.

## Open questions

- [ ] Confirm the current odds model empirically. The per-input model above is what post-October 2025 sources describe, but Valve has never published it. A cheap test: run 20 to 30 real two-collection contracts with cheap Consumer-grade inputs and compare the outcome frequencies to the predicted probabilities with a chi-square test.
- [ ] Confirm the float formula the same way: predicted versus actual output float on those test contracts should match to several decimal places.
- [ ] Pin down exact current fees for each venue from the venues' own pages, including buyer-side fees and seller tiers.
- [ ] Check how far back the free tier of each aggregator's history goes, and for how many items. If it does not span October 2025, the Steam pricehistory endpoint is the fallback for the event study.
- [ ] Measure the Western-to-Buff163 spread by tier. If it is stable, Buff163 history can backfill thin Western sales data; if not, Buff163 stays a reference only.
- [ ] Decide whether StatTrak contracts are in scope for Phase 1. They double the universe and have thinner markets.
- [ ] Decide whether to model the Covert to knife route. The outcome set per case can be large (every knife finish and wear in that case), so pricing it well needs variant-level data.
- [ ] Decide the Steam price-tier cutoff from Phase 2 rather than from the rule of thumb in the pricing section.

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
