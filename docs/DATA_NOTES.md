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

**`priceoverview` needs no login and works**, but rate limiting is aggressive and
the failure mode is silent: HTTP 429 with a bare `null` body, no `Retry-After`.
The status code is the only signal, so `HttpClient` also treats a `null` body on
a 200 as a soft failure and backs off. During early probing this IP was served
429 on every call for several minutes, then recovered on its own. The client
handles that as a venue outage rather than an error: it records the failures,
keeps what it got, abandons the pass after 12 consecutive failures, and lets the
rest of the pipeline run without Steam.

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

**The sales-history path is unverified.** It could not be checked without a key,
so `venues.csfloat.endpoints.sales` in `config/settings.yaml` is a best guess
and the client reports a persistent failure against it as a venue error naming
the config key to fix. Confirm it against the current API docs before relying on
the mid and high tiers, since CSFloat is the executable reference for both and
the only source whose sales carry the float.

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
