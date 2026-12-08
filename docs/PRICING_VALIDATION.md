# Pricing validation (Phase 2)

Checked 2026-12-02 on 18 days of snapshots (2026-11-08 to 2026-12-02). Numbers
come from `cs2skins validate-prices`; the plots are in
`notebooks/02_pricing_validation.ipynb`. Rerun both as history accumulates:
every estimate here rests on a few hundred items and three weeks.

## Summary

| Question | Answer | Action taken |
| --- | --- | --- |
| Do Skinport and CSFloat agree? | Yes, up to a constant factor. Slope 1.00, scatter about 11% in the mid tier and 7% in the high tier. | None. Both venues stay in the rule. |
| Is CSFloat's raw sale median inflated by stickers and floats? | Not at the median (ratio to its own `base_price` is 1.00). One item in five is more than 5% above base. | Outputs stay on the lower net. See below for why. |
| How many sales make a median trustworthy? | 8. Below 6 the typical error is 10% or more. | `min_sale_count` raised from the placeholder 5 to 8. |
| Are the fees right? | Skinport was wrong (12%, now 8%). Only Skinport could be confirmed. | Skinport set to 8% and `confirmed: true`. Others stay unconfirmed. |

## 1. Cross-venue agreement

Log-log regression of the Skinport 30-day sale median on the CSFloat 30-day
sale median, items with at least 5 sales on both venues. Intervals are 95%
bootstrap intervals over items (2,000 resamples).

| Tier | Items | Slope | Residual SD | R2 | Median Skinport / CSFloat |
| --- | --- | --- | --- | --- | --- |
| Cheap (under $5) | too few | | | | |
| Mid ($5 to $200) | 419 | 0.981 [0.969, 0.991] | 0.114 [0.080, 0.152] | 0.987 | 0.957 |
| High (over $200) | 56 | 1.032 [0.999, 1.073] | 0.072 [0.059, 0.083] | 0.983 | 1.040 |
| All | 482 | 1.003 [0.993, 1.010] | 0.114 [0.083, 0.147] | 0.992 | 0.960 |

Which tiers have a trustworthy cash price:

- **Mid: yes, to about 11%.** A slope of 1 means the venues differ by a
  constant factor at every price, with Skinport about 4% lower. The residual SD
  is the honest width of "the price" of a typical mid-tier item.
- **High: yes, to about 7%, for the generic copy.** Fewer items and a tighter
  fit. This says nothing about pattern or phase premiums, which a name-level
  median cannot see.
- **Cheap: single-venue, and it stays that way.** CSFloat's 500 requests a day
  cannot cover the cheap tier, so there is nothing to regress. A cheap price is
  a Skinport median protected by the sale-count floor and the buyability
  filter, not by a second venue. The evaluator's top-up queue adds a CSFloat
  price only for the names inside the best-ranked contracts.

## 2. CSFloat raw sale median against its own base price

CSFloat publishes `base_price`, a float- and sticker-neutral estimate for the
generic copy. Ratio of the raw 30-day sale median to it, items with at least 5
sales:

| Tier | Items | Median ratio | Middle 50% | Share above 1.05 |
| --- | --- | --- | --- | --- |
| Mid | 549 | 1.003 [0.999, 1.009] | 0.976 to 1.037 | 20% |
| High | 176 | 0.999 [0.989, 1.013] | 0.957 to 1.048 | 23% |
| All | 732 | 1.003 [0.998, 1.008] | 0.972 to 1.040 | 20% |

The raw median is not systematically inflated. The Redline example in
`DATA_NOTES.md` (median $32 against a base of $24) was one sticker-heavy item,
not the pattern. Skinport sits slightly closer to `base_price` than to the raw
median (median absolute log gap 0.049 against 0.056), a small difference.

**Decision on the output rule: stay on `lower_net`.** The premium evidence on
its own would support valuing outputs at the better net. Two things argue
against switching today:

1. The better net is almost always CSFloat's, and CSFloat's seller fee is the
   one that could not be confirmed (section 4). Switching would move every
   output onto an unconfirmed 2% fee whose stated ceiling is 5%.
2. The tail is real: for one item in five the raw median is more than 5% above
   the generic-copy price, and a contract only needs one such outcome to look
   better than it is.

Revisit once a real CSFloat sale shows the fee actually charged. The switch is
`fair_value.output_rule` in `config/fees.yaml`; nothing else changes.

## 3. Minimum sale count

Skinport's 7-day median against its own 30-day median, for items whose 30-day
median rests on at least 60 sales. The absolute log gap is the error of a
median of n sales, n being the 7-day count.

| 7-day sales | Items | Median gap | 90th percentile gap |
| --- | --- | --- | --- |
| 1 | 13 | 0.223 | 0.429 |
| 2 | 7 | 0.121 | 0.629 |
| 3 | 10 | 0.110 | 0.166 |
| 4 | 11 | 0.233 | 0.470 |
| 5 | 18 | 0.107 | 0.492 |
| 6 to 7 | 61 | 0.074 | 0.278 |
| 8 to 9 | 67 | 0.050 | 0.157 |
| 10 to 14 | 348 | 0.037 | 0.143 |
| 15 to 19 | 428 | 0.036 | 0.125 |
| 20 to 29 | 561 | 0.037 | 0.124 |
| 30 to 49 | 357 | 0.036 | 0.138 |
| 50 to 99 | 153 | 0.029 | 0.085 |
| 100 and up | 25 | 0.041 | 0.089 |

The gap falls with n and flattens at about 0.036, the part that is real
week-to-month movement and that no sample size removes. A median of 8 or more
sales is within 1.5 times that floor; from 10 it is on the floor.
`fair_value.min_sale_count` is now 8, and the evaluator uses the same number
for the thinnest outcome of a contract.

Caveats: the bins under 6 hold a handful of items each, so the left end is
noisy; and this is Skinport against itself, so it measures sampling noise, not
bias. Note also the 90th percentile: even with 20 sales, one median in ten is
off by more than 12%.

## 4. Fees, checked against each venue's own pages

| Venue | In config | Status | What the venue's own pages say |
| --- | --- | --- | --- |
| Skinport | 8%, fee rounded up to the eurocent | **Confirmed** | "The regular sales fee is 8% of the selling price." Rounded up to the nearest eurocent, VAT included. 6% above 1000 EUR, 2% on private sales. It was 12% until 2025-07-18, the figure this project used until now. Source: skinport.com/faq/sales-fee. No statement on a buyer fee either way. |
| CSFloat | 2% | Not confirmed | Terms of service (2026-05-12) state only "a fee of up to 5.0% of the final sale price". The 2% comes from a 2021 blog post. Buyers pay no transaction fee (confirmed). Sale proceeds are held about 8 days. A 0.5 to 2.5% withdrawal fee was announced in 2021 and is not modeled. |
| DMarket | 10% | Not confirmed as a flat rate | Fee page: 2% for liquid CS2 skins up to 10% for illiquid ones, per item, shown only when listing. Set to the top of the range. No client, so it enters no EV. |
| Buff163 | 2.5% | Not confirmed | An undated official notice cuts it to 1.5%; third-party sites say 2.5% or 3%. Reference venue only, never in EV. |

Effect of the Skinport correction: every Skinport net rose by about 4.5%
(0.92 / 0.88), which moves marginal contracts from negative to positive. The
rounding matters at the bottom: on a 0.04 EUR sale the fee is 0.01 EUR, a
quarter of the price.

Still open: the CSFloat fee, any buyer-side fee on Skinport, and the trade hold
on items bought on either venue before they can go into a contract.

## 5. Republishing terms, checked before the first public deploy

- **Skinport.** The API documentation and the terms of service (2024-08-25)
  contain no clause on the API, on scraping, or on reuse of price data. Nothing
  grants republication and nothing forbids it. Unclear, so it is raised with
  the owner; written permission would have to come from Skinport support.
- **CSFloat.** The terms license the service "for your own personal,
  non-commercial purposes", forbid automated extraction, and say the content
  may not be "disseminated or distributed to any other person". The API clause
  covers "data relating to your CSFloat account". Publishing per-item CSFloat
  prices is therefore not safe to assume.

What the pipeline does about it: `site.withhold_item_prices: [csfloat]` keeps
every per-item CSFloat price out of the published files. Contract-level figures
(cost, EV, return) are this project's own derived numbers and are published.
The scheduled job regenerates the files locally and pushes them only when run
with `-Publish`, so nothing is published until the owner decides.

## 6. What validation changed in the evaluator

Three artifacts dominated the first ranked table and are now handled:

- **A pool that is not a pool.** "Limited Edition Item" groups four unrelated
  Armory skins and priced as a risk-free +190% contract. It is excluded in
  `evaluate.exclude_collections` on the assumption that it is not a valid
  trade-up pool. Unverified: one real contract would settle it.
- **Sale medians below every listing.** A 30-day median can be a price nobody
  can pay today (PP-Bizon Osiris FN: median $2.40, cheapest listing $3.17). A
  contract is dropped when an input is unlisted or when its inputs cost more
  than 10% above the modeled cost at today's lowest asks
  (`evaluate.max_ask_premium`). The modeled cost itself still follows SCOPE
  rule 1 and uses completed sales.
- **The one-cent fee floor**, above.

What remains after those fixes is still optimistic at the top: the best ranked
contracts show lower-bound returns of 30 to 45%, nearly all are float-sensitive
and most rest on an outcome with fewer than 20 sales a month. A live market does not leave
that standing, so the likeliest explanations are the float assumption (inputs
evaluated mid-tier, while cheap listings sit at the bad end of the tier) and
thin outcome prices. The dashboard says so on the page.

## 7. Float assumption, checked 2026-12-02

The suspicion above was right. The published top 300 were re-priced on
Skinport 30-day medians alone, changing only where each input sits in its
wear tier:

| Input float | Median return | Share above zero | Share above 10% |
| --- | --- | --- | --- |
| Midpoint of the tier (the old rule) | +21% | 99% | 96% |
| Uniform inside the tier | +6% | 72% | 35% |
| Three quarters through the tier | -37% | 3% | 2% |

Three quarters of those contracts had less than 0.005 of float headroom, so
the midpoint put every outcome on the good side of a wear boundary that real
floats cross about half the time. That is selection, not luck: the ranking
looks for exactly those contracts. The evaluator now treats input floats as
uniform inside the tier and prices an outcome as a mix of the wears it can
reach (`evaluate.input_float_model`). The +6% is still an upper bound for
this list, because the 300 were chosen under the old rule; a rerun picks
contracts that hold up under the new one.
