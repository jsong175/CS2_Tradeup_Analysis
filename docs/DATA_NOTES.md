# Data notes

What the source data actually looks like, as opposed to what the documentation
says. Everything here was verified against live responses on 2026-11-08 while
building the Phase 0 pipeline. Each entry says what the pipeline does about it.

Keep this file updated when a source changes shape. It exists so the next person
to touch a parser does not have to rediscover any of it.

## ByMykel CSGO-API

**The GitHub Pages host 404s.** `https://bymykel.github.io/CSGO-API/api/en/skins_not_grouped.json`
returns HTTP 404 with the Pages 404 body. The raw repo path works:
`https://raw.githubusercontent.com/ByMykel/CSGO-API/main/public/api/en/<file>.json`.
Both are listed in `config/settings.yaml` under `metadata.bases` and tried in
order, so if Pages comes back it is a config reorder, not a code change.

Sizes: `skins_not_grouped.json` 32 MB / 21,407 records, `collections.json`
1.2 MB / 110 records, `crates.json` 7.2 MB / 481 records.

**`skins_not_grouped.json` has no collection field.** Collection membership comes
only from `collections.json` -> `contains`, joined on `skin_id`. There is no
other way to reconstruct it, which is why the contract universe depends on both
files agreeing.

**StatTrak must be matched anywhere in the name, not as a prefix.** Knives and
gloves put the star first: `★ StatTrak™ Bayonet | Fade (Factory New)`. Treating
StatTrak as a prefix misclassifies those 2,010 rows as normal, where they
collide with their normal twins on the `(skin_id, variant, wear)` key. With the
correct check, that key is unique across all 21,407 records.

**Doppler phases share one `market_hash_name`.** `★ Bayonet | Doppler (Factory New)`
is one name covering Black Pearl, Ruby, Sapphire and Phases 1 to 4, each a
separate `skin_id`. 122 names are affected (754 records carry a `phase`). So
`market_hash_name` is a pricing key, not an identity. The pipeline keeps the
item grain at `(skin_id, variant, wear)` and flags every such name
`phase_ambiguous`; `fair_value` caps those rows at medium confidence and notes
that the price is a blend. `SCOPE.md` rule 4 forbids using it as a variant price.

**Collections are about half non-weapon items.** Of 2,711 `contains` entries,
1,256 do not resolve to a weapon skin: agents, stickers, patches, graffiti and
music kits, which carry off-ladder rarities (Base Grade, High Grade, Remarkable,
Exotic, Master, Superior, Exceptional, Distinguished). They are dropped and
counted in the ingest report. 16 of the 110 collections have no weapon skins at
all and produce no trade-up pool, which the ingest reports as a note.

**A case can belong to several collections.** `crate-4006` maps to seven of the
old map collections and `crate-4013` to six. The knife/glove pool for a
collection is therefore the union of the rare pools of every crate linked to it,
not a single case lookup.

**Knife and glove rarities sit off the weapon ladder.** In `contains_rare` knives
are labelled Covert and gloves Extraordinary. `rarity.py` keeps them in
`RARE_POOL_RARITIES`, separate from `WEAPON_RARITY_LADDER`, because the only
route to them is the 5-input contract.

**40 records have no wear.** Vanilla knives (`★ Bayonet`) have no pattern, no
float range and no wear suffix. They are stored with `wear` NULL and
`is_vanilla` true. The input side of the pricing universe requires a wear and so
skips them; the outcome side does not, because a vanilla knife is a genuine
outcome of the 5-Covert route and does have a real `market_hash_name`. They only
appear once `universe.include_knife_glove_route` is turned on.

**Wear rows already respect the float cap.** A skin only has records for the
wears its range can reach: an AK-47 Redline (0.10 to 0.70) has no Factory New
row. `rarity.reachable_wears` reproduces this, and `metadata.wear_rows_for`
exists to audit the two against each other.

## Skinport

Works with no key and is the best value per request of any source.

**Brotli is mandatory.** Any client that does not send `Accept-Encoding: br`
gets HTTP 406 `{"errors":[{"id":"not_acceptable", ...}]}`. `http.HttpClient`
always advertises it and `brotli` is a hard dependency.

**Both endpoints are bulk.** `/v1/items` and `/v1/sales/history` each return the
whole catalogue in one response when no `market_hash_name` is given: about
37,200 and 37,500 rows, 15 MB and 21 MB. A full pass over the pricing universe
is therefore two requests, which is why the rate limiter is set to 1/min against
a documented 8 per 5 minutes. Responses are cached 5 minutes server side.

**`/v1/sales/history` is genuine completed-sales data**, aggregated into 24h, 7d,
30d and 90d windows with min, max, avg, median and volume each. This is the
completed-sales source `SCOPE.md` asks for, and the min-to-max spread is the
dispersion measure stored next to every price. `/v1/items` is listing-derived
and is recorded as `kind = listing` so the fair-value rule can prefer sales.

**Prices are EUR** and are stored natively with the FX rate alongside, so a euro
move never reads as a skin return.

**Coverage, measured:** 7,894 of the 8,111 names in the pricing universe got a
fair value (97.3%) from a Skinport-only pass plus a 150-name Steam sample.
Skinport alone accounts for nearly all of it.

## Steam Community Market

**Not a price source since 2026-11-09.** The client was removed and, per
CLAUDE.md, Steam market requests must not be added back. The measurements
below are kept because they are the evidence for that decision and because
406 names carry Steam observations from the two days it ran; those rows are
flagged `executable = false` and the venue is reference-only in
`config/fees.yaml`, so they can never enter EV.

**`priceoverview` needs no login and works**, but rate limiting is aggressive and
the failure mode is silent: HTTP 429 with a bare `null` body, no `Retry-After`.
The status code is the only signal, so `HttpClient` also treats a `null` body on
a 200 as throttling.

**The 429 is an IP-level penalty window, not a per-request budget.** Measured
2026-11-08 with `-v`: 44 requests at a steady one per 5 seconds (12/min), each
answered in 0.1 to 0.2s, then at request 45 every request got 429 for over 15
minutes. The first version of the client retried each request five times with
exponential back-off (2, 4, 8, 16, 32s) and then moved to the next name and did
it again, so during the window it was still sending a request every 7 to 10
seconds. That almost certainly kept the window open: the 429s never let up
while the retries continued. Earlier the same day a 150-name pass at 12/min
completed cleanly, and the very first probe of the day was also 429'd for
several minutes, so the budget is plausibly longer than a minute and shared
with whatever else the IP has done recently.

The Steam client now treats a 429 as a venue-wide event. Per-request retry on
429 is off (`retry_on_429: false`; 5xx are still retried), the first 429 stops
all sending for a cooldown that doubles from 5 to 30 minutes, the pass resumes
on the same name afterwards, and after four consecutive cooldowns with no
success it stops with its work saved. The steady rate is 10/min. The pass is
also resumable (names with a Steam price newer than 20 hours are skipped) and
limited to names whose fair value is under $10, which is the only tier Steam
is the reference for. Whether 10/min clears the window for a full 9-hour pass
is not yet known; the `-v` log of the next overnight run will say.

**The penalty window is site-wide and lasts hours.** Probed 2026-11-08 at
19:45 UTC, 95 minutes after the block began and with almost nothing sent in
the preceding hour: `priceoverview`, `market/search/render` and
`market/pricehistory` all answered `429 null`, no `Retry-After`. So the block
covers every `steamcommunity.com/market` endpoint for the IP, and a pass that
starts inside it cannot wait it out. Still 429 at 20:16 UTC, 2h07m after the
block began, with four single probes sent in the meantime. Hence the fail-fast rule: a 429 on the
first request of a pass ends the pass immediately with the time of the last
success, and the nightly job carries on to fair value and export. A pass that
was already under way when a 429 arrives uses the cooldown ladder instead.

**It is a budget per rolling window, not a rate.** 2026-11-09: an even 10/min
stream (one request every 6s, no bursts) ran 263 names in 31 minutes and was
then cut off for over an hour. With 44 (Nov 8) and about 60 (Nov 9, killed
early) on other occasions, the budget looks like roughly 200-300 requests per
hour, shared with any other market traffic from the IP. Note the Steam Web
API's 100,000 calls/day quota is a different, keyed service
(`api.steampowered.com`) and does not cover the market endpoints at all.

Response: the limiter now enforces a rolling-hour cap (170) independently of
the per-minute rate (3), lowers the cap by 25% after any 429, and the pass has
an 18-hour runtime cap so nights hand off cleanly. Whether 170/hour survives a
full night is the open experiment; the log will say.

Third-party mirrors checked 2026-11-09 for a cheaper route: csgotrader's free
feed is gone and csgobackpack is dead; SteamApis, SteamWebAPI, Pricempire and
CSPriceAPI all have one-call bulk Steam price endpoints but none of them in a
usable free tier (SteamApis' 500 free requests/month turned out not to cover
it; SteamWebAPI from 25 EUR/month, CSPriceAPI from $50/month). Decision: stay
on Steam direct, paced as above.

**Steam vs Skinport on the 355 names that had both (2026-11-09).** Steam
24-hour sale median against Skinport 30-day sale median, both USD:

| Skinport price | names | Steam / Skinport, median | middle 50% |
| --- | --- | --- | --- |
| under $0.50 | 254 | 1.79x | 1.56 to 2.23 |
| $1 to 2 | 10 | 1.37x | 1.28 to 1.42 |
| $2 to 5 | 13 | 1.26x | 1.15 to 1.34 |
| $5 to 20 | 26 | 1.22x | 1.12 to 1.28 |
| $20 and up | 52 | 1.26x | 1.20 to 1.34 |

Steam is higher on 97% of names, 1.64x at the median. Log-log correlation is
0.994 with slope 0.925: the two venues move together almost perfectly, with a
premium that shrinks as the item gets dearer (about 1.5x at $1, 1.22x at $20)
and about 33% scatter around the fit, nearly all of it under $0.50 where
Steam's price floors distort cheap items. The few names where Steam is lower
are pattern-priced skins (AK-47 Case Hardened at 0.55x): blue gems inflate
Skinport's median while Steam prices by name only, SCOPE.md rule 4 in action.
The premium is the captive-currency premium of non-withdrawable wallet funds,
not information. Against Skinport's 7-day median the picture is identical
(1.61x), so it is not a window artefact. Caveat: 72% of the sample is under
$0.50 because the Steam queue ran cheapest-first.

**Decision 2026-11-09 (SCOPE.md and CLAUDE.md updated by the owner):** Steam is
dropped as a price source at every tier. Executable prices are cash venues
only (Skinport, CSFloat, DMarket); a Steam wallet price is not comparable to a
cash price, and the market endpoints cannot sustain a daily pass. Skinport
carries the cheap tier, CSFloat joins once its key is set, and the fair-value
rule blends venues by median where more than one has a completed sale. The
Phase 2 diagnostic becomes Skinport vs CSFloat. Earlier decision (2026-11-08,
Skinport as a temporary fallback) is superseded. Alternatives not taken yet:
logged-in `pricehistory` (one request buys years of history, needs cookies in
`.env`), an aggregator with bulk Steam prices (needs a key and a free-tier
check), or demoting Steam to cross-check only in `config/fees.yaml`.

**`priceoverview` mixes an ask and a sale in one response.** `lowest_price` is
the cheapest listing; `median_price` with `volume` is the median of completed
sales over 24 hours. They are stored as `listing` and `completed_sale`
respectively, which is what lets the fair-value rule honour `SCOPE.md` rule 1.

**Price strings are locale-formatted.** `$1,234.56` and `1.234,56€` both occur
depending on the requested currency. `steam.parse_money` decides the decimal
separator from whichever separator appears last.

**`pricehistory` needs session cookies** (`sessionid` and `steamLoginSecure`).
Without them `backfill_history` skips with a clear reason. The cookies are read
from `.env` and never logged or stored.

**`itemordershistogram` is not implemented.** It needs an `item_nameid` that is
only available by scraping the market page HTML, and `CLAUDE.md` forbids
scraping HTML where a JSON endpoint exists. The buy-order book is a nice-to-have
cross-check, not an input to the fair value, so it is left out. `kind = buy_order`
exists in the schema for when it is added.

## CSFloat

**Every endpoint needs a key.** An unauthenticated `/v1/listings` call returns
HTTP 403 `{"code":1,"message":"You need to be logged in to search listings"}`.
Without `CSFLOAT_API_KEY` the client skips cleanly, which shows up as lower
confidence on mid and high tier names rather than as a failure.

**Verified with a key 2026-11-10.** `/v1/history/{market_hash_name}/sales`
returns the 40 most recent sales for the name: `price` in integer cents,
`sold_at`, `item.float_value` and `item.paint_seed`, and a `reference` block
with CSFloat's own `base_price` (a float- and sticker-neutral estimate for the
generic item), `predicted_price` and `quantity` (current listings). Responses
carry `x-ratelimit-limit: 500`, `x-ratelimit-remaining` and a reset timestamp
about 24 hours out: **500 requests per day per key.** The remaining counter is
not a single number: consecutive responses in the first live pass read 467,
477, 444, 69, 476, 257, 216, 499, so it is tracked per backend node and any
one reading is unreliable. The client only stops on three consecutive low
readings. The first pass of 120 requests finished with no 429 and every
response at HTTP 200.

**40 sales is a day for a liquid item and two months for a slow one.** AK-47
Redline FT: 40 sales in under a day. XM1014 Entombed WW ($3): 40 sales over
52 days, 18 inside 30 days. The parser therefore filters on `sold_at` against
the fair-value lookback rather than trusting the count, and the stored
`sale_count` is the number inside the window.

**Raw sale medians carry float and sticker premiums.** Redline FT's 40 sales
ran $23.63 to $298.14 (median $32.00) because stickered and low-float copies
sell through the same name, against Skinport's $25.90 and CSFloat's own
`base_price` of $24.00. The pipeline stores the windowed sale median as the
completed-sale price and `base_price` separately as `kind = reference_model`,
which the fair-value rule never reads. Which is the better "generic item"
price is a Phase 2 question; both are now in the data to answer it.

**Budget decision 2026-11-10.** One request per name against 500/day makes a
full pass of 8,111 names a 16-day affair, so the client does not attempt one.
`csfloat.queue()` requests every high-tier name once a day (CSFloat is their
only executable reference, about 330 names) and then a rotating sample of
mid-tier names (least recently seen first) so Skinport vs CSFloat covers the
mid tier in about three weeks. Cheap-tier names are never requested. Each of
the four daily runs is capped at 120 requests and stops early if the
remaining-quota header drops to the reserve.

## FX

Frankfurter (`https://api.frankfurter.dev/v1`) is free, needs no key, and serves
both `latest` and historical dates. It quotes units per 1 USD, so the stored
`usd_per_unit` is the reciprocal. It publishes on business days only, so a
weekend observation falls back to the most recent rate within 7 days, and the
response echoes the date actually served, which is what gets stored.

## Steam news

`ISteamNews/GetNewsForApp/v2/` for appid 730 works with no key and is the source
for `event_candidates`. Nothing is promoted into `events` automatically: an
invented case-retirement date would quietly corrupt every abnormal-return
estimate in Phase 3.

## Found while building the evaluator (Phase 1 and 2, 2026-12-02)

**"Limited Edition Item" is a collection in the metadata and not a pool.**
`collection-set-xpshop-wpn-01` holds four unrelated Armory skins (XM1014
Solitude, M4A1-S Solitude, Desert Eagle Heat Treated, AK-47 Aphrodite) with no
linked crate. The universe builder sees a Restricted and two Classified skins
and builds a pool, which priced as a risk-free +190% contract. It is excluded
in `evaluate.exclude_collections` on the assumption that these items cannot be
traded up. Not verified against the game.

**A sale median can be below every listing.** PP-Bizon Osiris (Factory New):
30-day Skinport sale median $2.40, cheapest current listing $3.17. MP5-SD
Necro Jr. (Well-Worn): median 0.02 EUR, cheapest listing 0.04. On cent-priced
items the median is often the price floor of a month ago. The evaluator keeps
the sale median as the cost (SCOPE rule 1) and drops contracts whose inputs
are unlisted or more than 10% dearer at ask.

**Skinport's fee is 8%, rounded up to the eurocent.** Confirmed on its fee
page 2026-12-02; the 12% used until then was the pre-July-2025 rate. The
rounding makes the minimum fee 0.01 EUR, a quarter of a 0.04 EUR sale.

**Skinport `min` is a usable spread, `max` is not.** The 30-day maximum is a
stickered or low-float copy (Redline FT: 13 to 485 EUR around a 23 EUR median).
The Monte Carlo fits its sale spread from the median, the minimum and the
count only.

**Rolling medians make poor return series.** 54% of daily returns of the 7-day
median are exactly zero and 71% for the 30-day. Lag-1 autocorrelation is about
-0.27 on the 24-hour and 30-day medians (a median hopping to a neighbouring
sale and back) and about zero on the 7-day.

**The refresh missed 7 of 25 days** (2026-11-21, 22 and 26 to 30). Coverage is
read from `price_observations`, not from the log files.

**scipy's HiGHS prints to the console.** `milp` occasionally writes
`HighsMipSolverData::transformNewIntegerFeasibleSolution` straight from the C
library, past Python's stdout. It is noise in the refresh log, not an error.

## Open items found while building, for `SCOPE.md`

**The float example in SCOPE.md contradicts its own formula.** The pricing
section says "A float of 0.01 on a skin capped at 0.08 to 1.00 is a terrible
input (normalized to about 0)". Two problems: 0.01 is below that skin's minimum
so the item cannot exist, and a normalized value near 0 is the *best* possible
input, not a terrible one, since it maps to the bottom of each outcome's range.
The LaTeX formula immediately above it is unambiguous and the code implements
that. The point the prose is reaching for is sound and is what
`test_the_same_raw_float_normalizes_differently_on_two_skins` pins down: a raw
0.10 normalizes to 0.022 on a 0.08-to-1.00 skin and to 0.125 on a
0.00-to-0.80 skin, so input caps matter as much as the float. Worth fixing the
example when SCOPE.md is next edited.

**Steam has not yet priced most of the cheap tier.** Only 150 names have been
through a Steam pass, so about 4,500 cheap-tier names fall back to Skinport.
Those rows carry the note "tier cheap prefers ['steam']; fell back to skinport".
Running the overnight Steam pass fixes it; until then part of the cheap tier is
priced on the wrong venue and the rows say so.

On the 23 cheap-tier names that do have Steam data, the Steam median sale runs
18 to 55% above the Skinport median, which is the Steam premium `SCOPE.md`
predicts and exactly what the Phase 2 log-log regression is meant to measure.
