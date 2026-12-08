/* CS2 trade-up dashboard. Plain JS, no build step, no framework.
 *
 * Reads site/data/{meta,contracts,optimizer}.json, which `cs2skins export-site`
 * writes. Every string from the data is inserted with textContent, never as
 * HTML.
 */
"use strict";

const $ = (id) => document.getElementById(id);
const SVG = "http://www.w3.org/2000/svg";

const state = { contracts: [], meta: null, optimizer: [], sort: { key: "rank", dir: 1 }, open: null };

const WEAR_SHORT = {
  "Factory New": "FN", "Minimal Wear": "MW", "Field-Tested": "FT",
  "Well-Worn": "WW", "Battle-Scarred": "BS",
};

// ---- formatting ------------------------------------------------------------

const usd = (v) => (v == null ? "n/a" : "$" + v.toFixed(v < 10 ? 2 : v < 1000 ? 2 : 0));
const pct = (v, digits = 1) => (v == null ? "n/a" : (v * 100).toFixed(digits) + "%");
const signedPct = (v) => (v == null ? "n/a" : (v >= 0 ? "+" : "") + (v * 100).toFixed(1) + "%");

function shortName(name) {
  return name.replace(/\(([^)]+)\)$/, (m, wear) => "(" + (WEAR_SHORT[wear] || wear) + ")");
}

function el(tag, props, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else node.setAttribute(key, value);
  }
  for (const child of children) if (child != null) node.append(child);
  return node;
}

function svgEl(tag, attrs) {
  const node = document.createElementNS(SVG, tag);
  for (const [key, value] of Object.entries(attrs || {})) node.setAttribute(key, value);
  return node;
}

function venueLink(venue, name) {
  const q = encodeURIComponent(name);
  if (venue === "skinport") return "https://skinport.com/market?search=" + q;
  if (venue === "csfloat") return "https://csfloat.com/search?market_hash_name=" + q;
  return null;
}

// ---- banner and caveats ----------------------------------------------------

function renderBanner(meta) {
  const banner = $("banner");
  banner.textContent = "";
  const taken = new Date(meta.price_as_of);
  const hours = (Date.now() - taken.getTime()) / 36e5;
  const age = hours < 1 ? "under an hour ago"
    : hours < 48 ? Math.round(hours) + " hours ago"
    : Math.round(hours / 24) + " days ago";
  const stale = hours > meta.stale_after_hours;
  banner.className = "banner" + (stale ? " stale" : "");
  banner.append(
    el("strong", { text: stale ? "Stale prices. " : "Prices as of " }),
    document.createTextNode(
      (stale ? "Last taken " : "") +
      taken.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }) +
      " (" + age + ")." +
      (stale
        ? " The refresh has not run for more than " + meta.stale_after_hours +
          " hours, so nothing below should be acted on."
        : "")
    )
  );
}

function renderCaveats(meta) {
  const list = $("caveats");
  list.textContent = "";
  const add = (text) => list.append(el("li", { text }));
  if (!meta.odds_model_verified) {
    add("The outcome odds are an unverified assumption. Valve has never published them. " +
        "This page uses the per-input model that post-October 2025 sources describe: a " +
        "collection is drawn by its share of the inputs, then one skin uniformly within it.");
  }
  const venues = Object.values(meta.fees.venues);
  const unconfirmed = venues.filter((v) => !v.confirmed);
  const fees = venues
    .map((v) => v.display_name + " " + pct(v.seller_fee, 0) + (v.confirmed ? " (confirmed)" : " (unconfirmed)"))
    .join(", ");
  add("Seller fees used: " + fees + "." +
      (unconfirmed.length
        ? " An unconfirmed fee has not been checked against the venue's own fee page, so nets on that venue may be too high."
        : ""));
  add("Input floats are not known. " +
      (meta.filters.input_float_model === "uniform"
        ? "Each input is assumed to land anywhere in its wear tier with equal chance, so an " +
          "outcome near a wear boundary is listed once per wear it can reach, with the " +
          "probability split between them. "
        : "Each input is assumed to sit at the midpoint of its wear tier. ") +
      "A contract tagged float-sensitive has an outcome that changes wear tier " +
      "somewhere inside that range, so real floats can change its value a lot. Check the " +
      "floats of the items you would actually buy.");
  add("Prices are 30-day completed-sale medians, not live listings. Cost at ask shows what " +
      "the same inputs cost at today's lowest listings; contracts more than " +
      pct(meta.filters.max_ask_premium, 0) + " dearer at ask are left out.");
  if (meta.withheld_item_prices.length) {
    add("Per-item prices from " + meta.withheld_item_prices.join(", ") +
        " are not shown, under that venue's terms. Contract totals still include them.");
  }
  add("History started " + meta.history.first_day + " and " + meta.history.missing_days +
      " days are missing, so day counts are a lower bound." +
      (meta.history.profit_half_life_days
        ? " So far, half of the contracts that turn positive stop being positive within about " +
          meta.history.profit_half_life_days + " days."
        : ""));
}

// ---- filters and sorting ---------------------------------------------------

function label(c) {
  return c.inputs.map((i) => i.n + "x " + shortName(i.name)).join(" + ");
}

function filtered() {
  const budget = parseFloat($("f-budget").value);
  const rarity = $("f-rarity").value;
  const prob = parseFloat($("f-prob").value);
  const liq = parseFloat($("f-liq").value);
  const variant = $("f-variant").value;
  const stable = $("f-stable").checked;
  const rows = state.contracts.filter((c) =>
    (isNaN(budget) || c.cost <= budget) &&
    (!rarity || c.input_rarity === rarity) &&
    (isNaN(prob) || c.p_profit * 100 >= prob) &&
    (isNaN(liq) || c.liquidity >= liq) &&
    (!variant || c.variant === variant) &&
    (!stable || !c.float_sensitive)
  );
  const { key, dir } = state.sort;
  const value = (c) => (key === "label" ? label(c) : c[key]);
  rows.sort((a, b) => {
    const x = value(a), y = value(b);
    if (x == null) return 1;
    if (y == null) return -1;
    return (typeof x === "string" ? x.localeCompare(y) : x - y) * dir;
  });
  return rows;
}

// ---- charts ----------------------------------------------------------------

const tip = () => $("tip");
function showTip(event, text) {
  const node = tip();
  node.textContent = text;
  node.hidden = false;
  const pad = 12;
  const width = node.offsetWidth;
  let x = event.clientX + pad;
  if (x + width > window.innerWidth - 4) x = event.clientX - width - pad;
  node.style.left = Math.max(4, x) + "px";
  node.style.top = event.clientY + pad + "px";
}
function hideTip() { tip().hidden = true; }

/* Small single-series line: best expected return of the family per day. The
 * dashed line is zero, so a glance says whether it stayed positive. */
function sparkline(history) {
  const points = history.filter((h) => h.r != null);
  const svg = svgEl("svg", { class: "spark", viewBox: "0 0 120 28", role: "img" });
  if (points.length < 2) {
    svg.setAttribute("aria-label", "Not enough history yet");
    return svg;
  }
  const t0 = Date.parse(points[0].d), t1 = Date.parse(points[points.length - 1].d);
  const values = points.map((p) => p.r);
  const lo = Math.min(0, ...values), hi = Math.max(0, ...values);
  const x = (d) => 2 + 116 * ((Date.parse(d) - t0) / Math.max(t1 - t0, 1));
  const y = (r) => 25 - 22 * ((r - lo) / Math.max(hi - lo, 1e-9));
  svg.append(svgEl("line", { class: "zero-line", x1: 0, x2: 120, y1: y(0), y2: y(0) }));
  svg.append(svgEl("path", {
    class: "series-line",
    d: points.map((p, i) => (i ? "L" : "M") + x(p.d).toFixed(1) + " " + y(p.r).toFixed(1)).join(" "),
  }));
  const last = points[points.length - 1];
  svg.append(svgEl("circle", { class: "series-dot", cx: x(last.d), cy: y(last.r), r: 3 }));
  svg.setAttribute("aria-label",
    "Expected return from " + signedPct(points[0].r) + " on " + points[0].d +
    " to " + signedPct(last.r) + " on " + last.d);
  return svg;
}

/* Larger version for the detail panel, with axis labels and a hover crosshair. */
function historyChart(history) {
  const points = history.filter((h) => h.r != null);
  const W = 520, H = 150, L = 44, R = 10, T = 10, B = 22;
  const svg = svgEl("svg", { class: "history", viewBox: `0 0 ${W} ${H}`, role: "img",
    "aria-label": "Best expected return of this collection pairing by day" });
  if (points.length < 2) return svg;
  const t0 = Date.parse(points[0].d), t1 = Date.parse(points[points.length - 1].d);
  const values = points.map((p) => p.r);
  const lo = Math.min(0, ...values), hi = Math.max(0, ...values);
  const x = (d) => L + (W - L - R) * ((Date.parse(d) - t0) / Math.max(t1 - t0, 1));
  const y = (r) => H - B - (H - T - B) * ((r - lo) / Math.max(hi - lo, 1e-9));

  for (const tick of [lo, (lo + hi) / 2, hi]) {
    svg.append(svgEl("line", { class: "grid-line", x1: L, x2: W - R, y1: y(tick), y2: y(tick) }));
    const text = svgEl("text", { class: "axis-text", x: L - 6, y: y(tick) + 4, "text-anchor": "end" });
    text.textContent = signedPct(tick);
    svg.append(text);
  }
  if (lo < 0) svg.append(svgEl("line", { class: "zero-line", x1: L, x2: W - R, y1: y(0), y2: y(0) }));
  for (const [point, anchor] of [[points[0], "start"], [points[points.length - 1], "end"]]) {
    const text = svgEl("text", { class: "axis-text", x: x(point.d), y: H - 6, "text-anchor": anchor });
    text.textContent = point.d;
    svg.append(text);
  }
  svg.append(svgEl("path", {
    class: "series-line",
    d: points.map((p, i) => (i ? "L" : "M") + x(p.d).toFixed(1) + " " + y(p.r).toFixed(1)).join(" "),
  }));
  // Each observed day gets a dot: gaps in the dates are days with no snapshot.
  for (const p of points) svg.append(svgEl("circle", { class: "series-dot", cx: x(p.d), cy: y(p.r), r: 3 }));

  const cross = svgEl("line", { class: "cross", y1: T, y2: H - B, visibility: "hidden" });
  svg.append(cross);
  const hit = svgEl("rect", { x: L, y: T, width: W - L - R, height: H - T - B, fill: "transparent" });
  hit.addEventListener("mousemove", (event) => {
    const box = svg.getBoundingClientRect();
    const px = ((event.clientX - box.left) / box.width) * W;
    let best = points[0];
    for (const p of points) if (Math.abs(x(p.d) - px) < Math.abs(x(best.d) - px)) best = p;
    cross.setAttribute("x1", x(best.d));
    cross.setAttribute("x2", x(best.d));
    cross.setAttribute("visibility", "visible");
    showTip(event, best.d + ": " + signedPct(best.r));
  });
  hit.addEventListener("mouseleave", () => { cross.setAttribute("visibility", "hidden"); hideTip(); });
  svg.append(hit);
  return svg;
}

/* Outcome distribution: bar length is the probability; the text beside each
 * bar carries the value, so nothing depends on color. */
function outcomeBars(contract) {
  const wrap = el("div", { class: "bars" });
  const top = Math.max(...contract.outcomes.map((o) => o.p));
  for (const o of contract.outcomes) {
    const fill = el("div", { class: "bar-fill" });
    const width = Math.max(2, 100 * (o.p / top) * 0.55);
    fill.style.width = width + "%";
    const value = el("span", { class: "bar-val", text: pct(o.p) });
    value.style.left = width + "%";
    const track = el("div", { class: "bar-track" }, fill, value);
    const describe = pct(o.p) + " chance, " +
      (o.net == null ? "price withheld" : "sells for about " + usd(o.net) + " net") +
      ", float " + o.float.toFixed(4) + ", " + (o.sales ?? 0) + " sales in 30 days";
    track.addEventListener("mousemove", (event) => showTip(event, describe));
    track.addEventListener("mouseleave", hideTip);
    const meta = [
      o.net == null ? "price withheld (" + o.venue + ")" : usd(o.net) + " net on " + o.venue,
      o.beats_cost ? "beats cost" : "below cost",
      "float " + o.float.toFixed(3),
      (o.sales ?? 0) + " sales",
    ];
    if (o.wear_can_change) meta.push("wear can change");
    wrap.append(el("div", { class: "bar-row", title: describe },
      el("div", { class: "who" },
        el("span", { class: "n", text: o.name }),
        el("span", { class: "m", text: meta.join(" · ") })),
      track));
  }
  return wrap;
}

// ---- table -----------------------------------------------------------------

function tags(c) {
  const out = [];
  if (c.variant === "stattrak") out.push(el("span", { class: "tag", text: "StatTrak" }));
  if (c.float_sensitive) {
    out.push(el("span", { class: "tag warn", text: "float-sensitive",
      title: "An outcome changes wear tier inside the input tier's float range" }));
  }
  if (c.confidence !== "high") out.push(el("span", { class: "tag warn", text: c.confidence + " confidence" }));
  if (!c.fee_confirmed) {
    out.push(el("span", { class: "tag warn", text: "fee unconfirmed",
      title: "A price in this contract uses a venue fee that has not been confirmed" }));
  }
  return out;
}

function detailRow(c) {
  const inputs = el("table", {},
    el("thead", {}, el("tr", {},
      el("th", { text: "Buy" }), el("th", { text: "Where" }),
      el("th", { class: "num", text: "Modeled price" }), el("th", { class: "num", text: "Lowest ask" }),
      el("th", { class: "num", text: "Float assumed" }), el("th", { class: "num", text: "Sales / 30 d" }))),
    el("tbody", {}, ...c.inputs.map((i) => {
      const href = venueLink(i.venue, i.name);
      const where = href
        ? el("a", { href, target: "_blank", rel: "noopener noreferrer", text: i.venue })
        : document.createTextNode(i.venue || "n/a");
      return el("tr", {},
        el("td", { text: i.n + " x " + i.name }),
        el("td", {}, where),
        el("td", { class: "num", text: i.price == null ? "withheld" : usd(i.price) }),
        el("td", { class: "num", text: i.ask == null ? "n/a" : usd(i.ask) }),
        el("td", { class: "num", text: i.float.toFixed(3) }),
        el("td", { class: "num", text: String(i.sales ?? "n/a") }));
    })));

  const metric = (name, value) => el("div", {}, el("dt", { text: name }), el("dd", { text: value }));
  const metrics = el("dl", { class: "metrics" },
    metric("Cost", usd(c.cost)),
    metric("Cost at today's asks", usd(c.cost_at_ask)),
    metric("Expected value", usd(c.ev)),
    metric("90% interval of the EV", usd(c.ev_lo) + " to " + usd(c.ev_hi)),
    metric("Expected profit", usd(c.profit)),
    metric("Expected return", signedPct(c.ret)),
    metric("Lower-bound return", signedPct(c.lower_ret)),
    metric("P(profit), simulated", pct(c.p_profit)),
    metric("P(profit), point prices", pct(c.p_profit_point)),
    metric("Worst outcome", usd(c.worst)),
    metric("10th percentile payoff", usd(c.p10)),
    metric("SD of payoff", usd(c.sd)),
    metric("Return per unit risk", c.ret_per_risk == null ? "n/a" : c.ret_per_risk.toFixed(2)),
    metric("Average normalized float", c.w.toFixed(4)),
    metric("Float headroom", c.headroom.toFixed(4)),
    metric("Expected days to sell", c.days_to_sell.toFixed(1)));

  const left = el("div", {},
    el("div", { class: "panel" },
      el("h3", { text: "Inputs: the ten skins to buy" }),
      el("div", { class: "scroll" }, inputs),
      el("p", { class: "note", text:
        "Modeled price is the 30-day sale median on the cheaper venue. The float is an " +
        "assumption (mid-tier), not a property of any listing." })),
    el("div", { class: "panel", style: "margin-top:16px" },
      el("h3", { text: "Metrics" }), metrics));

  const right = el("div", {},
    el("div", { class: "panel" },
      el("h3", { text: "Outcome distribution: what can come out, and how likely" }),
      outcomeBars(c)),
    el("div", { class: "panel", style: "margin-top:16px" },
      el("h3", { text: "Best expected return in this collection pairing, by day" }),
      c.history.length > 1 ? historyChart(c.history) : el("p", { class: "note", text: "Not enough history yet." }),
      el("p", { class: "note", text:
        "Each dot is a day with a price snapshot. Positive for " + c.days_positive +
        " consecutive snapshot day" + (c.days_positive === 1 ? "" : "s") + "." })));

  return el("tr", { class: "detail" }, el("td", { colspan: "11" }, el("div", { class: "detail-grid" }, left, right)));
}

function renderTable() {
  const rows = filtered();
  const body = $("rows");
  body.textContent = "";
  $("count").textContent = rows.length + " of " + state.contracts.length + " contracts shown" +
    (state.meta ? " (" + state.meta.counts.ranked.toLocaleString() + " passed the filters at the last refresh)" : "");
  if (!rows.length) {
    body.append(el("tr", {}, el("td", { colspan: "11", class: "empty",
      text: "No contract matches these filters. Loosen the budget or the probability floor." })));
    return;
  }
  for (const c of rows) {
    const collections = [...new Set(c.inputs.map((i) => i.collection))].join(" + ");
    const sub = el("span", { class: "sub" }, ...tags(c),
      document.createTextNode(c.input_rarity + " to " + c.output_rarity + " · " + collections));
    const row = el("tr", { class: "row" + (state.open === c.id ? " open" : ""), tabindex: "0",
      "aria-expanded": String(state.open === c.id) },
      el("td", { class: "num", text: String(c.rank) }),
      el("td", { class: "label" }, el("span", { class: "name", text: label(c) }), sub),
      el("td", { class: "num", text: usd(c.cost) }),
      el("td", { class: "num", text: usd(c.ev) }),
      el("td", { class: "num", text: signedPct(c.ret) }),
      el("td", { class: "num", text: signedPct(c.lower_ret) }),
      el("td", { class: "num", text: pct(c.p_profit, 0) }),
      el("td", { class: "num", text: usd(c.p10) }),
      el("td", { class: "num", text: String(c.liquidity) }),
      el("td", { class: "num", text: String(c.days_positive) }),
      el("td", {}, sparkline(c.history)));
    const toggle = () => {
      state.open = state.open === c.id ? null : c.id;
      // The open contract goes in the URL, so a row can be linked to.
      history.replaceState(null, "", state.open ? "#" + state.open : location.pathname + location.search);
      renderTable();
    };
    row.addEventListener("click", toggle);
    row.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") { event.preventDefault(); toggle(); }
    });
    body.append(row);
    if (state.open === c.id) body.append(detailRow(c));
  }
}

function renderHeaders() {
  for (const th of document.querySelectorAll("#contracts th[data-key]")) {
    th.setAttribute("aria-sort",
      th.dataset.key === state.sort.key ? (state.sort.dir === 1 ? "ascending" : "descending") : "none");
  }
}

// ---- optimizer -------------------------------------------------------------

function renderOptimizer() {
  const box = $("o-result");
  box.textContent = "";
  const pick = state.optimizer.find((o) => String(o.budget) === $("o-budget").value);
  if (!pick) return;
  if (!pick.found) {
    box.append(el("p", { class: "note", text: "No feasible mix within this budget." }));
    return;
  }
  const summary = "Cost " + usd(pick.cost) + ", expected value " + usd(pick.ev) + " (" +
    signedPct(pick.ret) + "), lower-bound profit " + usd(pick.lower_profit) + "." +
    (pick.greedy_lower_profit != null
      ? " The best ten-of-one-item contract in the same budget has a lower-bound profit of " +
        usd(pick.greedy_lower_profit) + "."
      : "");
  box.append(el("p", { text: summary }));
  box.append(el("div", { class: "scroll" }, el("table", {},
    el("thead", {}, el("tr", {}, el("th", { text: "Buy" }), el("th", { text: "Where" }),
      el("th", { class: "num", text: "Modeled price" }), el("th", { class: "num", text: "Float assumed" }))),
    el("tbody", {}, ...pick.inputs.map((i) => el("tr", {},
      el("td", { text: i.n + " x " + i.name }),
      el("td", { text: i.venue }),
      el("td", { class: "num", text: i.price == null ? "withheld" : usd(i.price) }),
      el("td", { class: "num", text: i.float.toFixed(3) })))))));
  box.append(el("p", { class: "note", text:
    "Outcomes: " + pick.outcomes.map((o) => pct(o.p, 0) + " " + shortName(o.name)).join(", ") + ". " +
    "The average normalized float must stay between " + pick.w_lo.toFixed(4) + " and " +
    pick.w_hi.toFixed(4) + " for these wears to hold; the mix lands at " + pick.w.toFixed(4) +
    " if every input sits mid-tier." }));
}

// ---- boot ------------------------------------------------------------------

async function load(name) {
  const response = await fetch("data/" + name + ".json", { cache: "no-cache" });
  if (!response.ok) throw new Error(name + ".json: HTTP " + response.status);
  return response.json();
}

async function main() {
  try {
    [state.meta, state.contracts, state.optimizer] = await Promise.all(
      [load("meta"), load("contracts"), load("optimizer")]);
  } catch (error) {
    const banner = $("banner");
    banner.className = "banner error";
    banner.textContent = "Could not load the data files (" + error.message +
      "). If you opened this file directly, serve the folder instead: python -m http.server";
    return;
  }
  renderBanner(state.meta);
  renderCaveats(state.meta);

  for (const rarity of [...new Set(state.contracts.map((c) => c.input_rarity))]) {
    $("f-rarity").append(el("option", { value: rarity, text: rarity }));
  }
  $("f-prob").value = Math.round((state.meta.filters.prob_profit_floor || 0) * 100);
  for (const id of ["f-budget", "f-rarity", "f-prob", "f-liq", "f-variant", "f-stable"]) {
    $(id).addEventListener("input", renderTable);
  }
  $("f-reset").addEventListener("click", () => {
    for (const id of ["f-budget", "f-liq"]) $(id).value = "";
    $("f-rarity").value = ""; $("f-variant").value = ""; $("f-stable").checked = false;
    $("f-prob").value = Math.round((state.meta.filters.prob_profit_floor || 0) * 100);
    state.sort = { key: "rank", dir: 1 };
    renderHeaders(); renderTable();
  });
  for (const th of document.querySelectorAll("#contracts th[data-key]")) {
    th.tabIndex = 0;
    const sort = () => {
      const key = th.dataset.key;
      // Rank, cost and names read best ascending; everything else best-first.
      const natural = ["rank", "label", "cost"].includes(key) ? 1 : -1;
      state.sort = state.sort.key === key ? { key, dir: -state.sort.dir } : { key, dir: natural };
      renderHeaders(); renderTable();
    };
    th.addEventListener("click", sort);
    th.addEventListener("keydown", (event) => { if (event.key === "Enter") sort(); });
  }

  for (const o of state.optimizer) {
    $("o-budget").append(el("option", { value: String(o.budget), text: "$" + o.budget }));
  }
  $("o-budget").addEventListener("input", renderOptimizer);

  $("foot").textContent = "Generated " + new Date(state.meta.generated_at).toLocaleString() +
    " from prices dated " + state.meta.as_of + ". Fee config version " + state.meta.fees.version +
    ". Outputs valued by the " + state.meta.output_rule.replace("_", " ") + " rule.";
  const linked = location.hash.slice(1);
  if (state.contracts.some((c) => c.id === linked)) state.open = linked;
  renderHeaders();
  renderTable();
  renderOptimizer();
  if (state.open) document.querySelector("tr.row.open")?.scrollIntoView({ block: "start" });
  setInterval(() => renderBanner(state.meta), 10 * 60 * 1000);
}

main();
