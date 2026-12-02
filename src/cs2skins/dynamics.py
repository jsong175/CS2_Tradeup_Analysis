"""Phase 3: how prices and contract profitability move over time.

Four pieces, each a pure function over a DataFrame with a thin loader:

  refresh gaps     which calendar days have no snapshot. Every daily series
                   below is only as good as its coverage, so this comes first.
  profit spells    how many days a contract family stays positive-EV once it
                   turns positive, estimated with Kaplan-Meier because many
                   spells are still running when the data ends.
  event study      difference-in-differences on log returns around a dated
                   event, treatment group from a metadata predicate.
  AR(1) vs naive   whether yesterday's return helps predict today's, against
                   the baseline of predicting no change.

Time-series vocabulary used here, for a reader who knows regression:

  log return       r_t = ln(P_t / P_{t-1}). Used instead of the price because
                   returns of a $2 skin and a $200 skin are comparable, and
                   because log returns add across days: the return over a week
                   is the sum of the seven daily ones.
  stationarity     a series is stationary when its mean and variance do not
                   drift over time. Prices are not (they wander); returns
                   roughly are. Regression on a non-stationary series finds
                   relationships that are not there, which is the reason for
                   working in returns.
  autocorrelation  the correlation of a series with its own past. It breaks
                   the independence assumption behind an ordinary standard
                   error, so it is measured here, not assumed away. See
                   `log_return_panel` for what a rolling-window price does
                   to it.
  event window     the days around an event over which the effect is
                   measured, with a pre-window as the baseline.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, timedelta

import duckdb
import numpy as np
import pandas as pd

from .config import Config


# ---- coverage -------------------------------------------------------------

def missing_days(days: list[date]) -> list[date]:
    """Calendar days between the first and last observation with no data."""
    if not days:
        return []
    have = set(days)
    span = (max(days) - min(days)).days
    return [d for d in (min(days) + timedelta(n) for n in range(span + 1)) if d not in have]


def coverage(con: duckdb.DuckDBPyConnection) -> dict:
    """Snapshot coverage of the daily series, from the data itself.

    Read from price_observations, not the log files: a log can exist for a run
    that wrote nothing, and a run can succeed with its log deleted.
    """
    days = [
        row[0]
        for row in con.execute(
            "SELECT DISTINCT CAST(observed_at AS DATE) FROM price_observations "
            "WHERE venue = 'skinport' AND kind = 'completed_sale' ORDER BY 1"
        ).fetchall()
    ]
    evaluated = [
        row[0]
        for row in con.execute(
            "SELECT DISTINCT as_of FROM contract_evaluations ORDER BY 1"
        ).fetchall()
    ]
    gaps = missing_days(days)
    return {
        "first": days[0] if days else None,
        "last": days[-1] if days else None,
        "days_with_data": len(days),
        "missing": gaps,
        "days_evaluated": len(evaluated),
        "longest_gap": _longest_run(gaps),
    }


def _longest_run(days: list[date]) -> int:
    best = run = 0
    previous = None
    for day in days:
        run = run + 1 if previous and (day - previous).days == 1 else 1
        best, previous = max(best, run), day
    return best


# ---- profit spells --------------------------------------------------------

@dataclass(frozen=True)
class Spell:
    key: str
    start: date
    end: date                  # last day seen positive
    days: int                  # calendar days from start to end, inclusive
    censored: bool             # still positive when observation stopped


def find_spells(
    key: str,
    observed: list[date],
    positive: set[date],
    max_gap_days: int = 2,
) -> list[Spell]:
    """Runs of consecutive observed days on which `key` was positive.

    `observed` is every day the evaluator ran; `positive` the subset on which
    this key had a positive EV. A spell begins on the first positive day after
    an observed non-positive day, so its true start is known to within a day,
    and ends the day before the next observed non-positive day.

    A spell is censored, meaning its true length is at least what was seen,
    when it is still running on the last observed day or when it runs into a
    hole in the data longer than `max_gap_days`. Spells already running on
    the first observed day are dropped: their start is unknown, and counting
    them from the first day would understate every one of them.
    """
    spells: list[Spell] = []
    start: date | None = None
    last: date | None = None
    previous: date | None = None
    started_known = False
    for i, day in enumerate(observed):
        gap_break = previous is not None and (day - previous).days > max_gap_days
        if start is not None and gap_break:
            if started_known:
                spells.append(Spell(key, start, last, (last - start).days + 1, True))
            start = None
        if day in positive:
            if start is None:
                start = day
                # Known start: yesterday was observed and was not positive.
                started_known = i > 0 and not gap_break and observed[i - 1] not in positive
            last = day
        elif start is not None:
            if started_known:
                spells.append(Spell(key, start, last, (last - start).days + 1, False))
            start = None
        previous = day
    if start is not None and started_known:
        spells.append(Spell(key, start, last, (last - start).days + 1, True))
    return spells


def kaplan_meier(durations: list[int], censored: list[bool]) -> pd.DataFrame:
    """Survival curve S(t) = P(spell lasts longer than t days).

    Kaplan-Meier is the standard way to estimate a duration distribution when
    some spells are still running. At each duration t where a spell ended,
    survival is multiplied by (1 - ended / at_risk), where at_risk counts the
    spells that lasted at least t. A censored spell stays in at_risk up to its
    observed length and then leaves without counting as an end, so it
    contributes what is known about it (it lasted at least this long) and
    nothing more. Dropping censored spells, or treating them as ended, would
    both bias the durations downward.
    """
    d = np.asarray(durations, dtype=float)
    c = np.asarray(censored, dtype=bool)
    rows = []
    survival = 1.0
    for t in sorted(set(d[~c].tolist())):
        at_risk = int((d >= t).sum())
        ended = int(((d == t) & ~c).sum())
        survival *= 1.0 - ended / at_risk
        rows.append({"days": int(t), "at_risk": at_risk, "ended": ended, "survival": survival})
    return pd.DataFrame(rows, columns=["days", "at_risk", "ended", "survival"])


def half_life(curve: pd.DataFrame) -> int | None:
    """Days by which half of the spells have ended. None if fewer than half did."""
    below = curve[curve["survival"] <= 0.5]
    return None if below.empty else int(below["days"].iloc[0])


def family_history(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """Best contract of each family per day: the series spells are built from.

    A family is one variant, input rarity and set of collections. Tracking the
    family, not one exact contract, follows the opportunity itself: the best
    split or wear inside it can change from day to day without the
    opportunity having gone anywhere.
    """
    return con.execute(
        """
        SELECT as_of, family_id, kind, variant, input_rarity,
               MAX(expected_return)      AS best_return,
               MAX(lower_bound_return)   AS best_lower_bound,
               BOOL_OR(expected_profit_usd > 0) AS positive,
               BOOL_OR(passes_filters AND expected_profit_usd > 0) AS positive_ranked
        FROM contract_evaluations
        GROUP BY ALL
        ORDER BY family_id, as_of
        """
    ).fetch_df()


def profit_spells(
    history: pd.DataFrame, column: str = "positive", max_gap_days: int = 2
) -> list[Spell]:
    """Spells of positive EV for every family in `history`."""
    observed = sorted(pd.to_datetime(history["as_of"]).dt.date.unique())
    spells: list[Spell] = []
    flagged = history[history[column].astype(bool)]
    for family, group in flagged.groupby("family_id"):
        positive = set(pd.to_datetime(group["as_of"]).dt.date)
        spells.extend(find_spells(str(family), observed, positive, max_gap_days))
    return spells


def current_streaks(history: pd.DataFrame, column: str = "positive") -> dict[str, int]:
    """Consecutive observed days, ending today, that each family was positive."""
    observed = sorted(pd.to_datetime(history["as_of"]).dt.date.unique())
    streaks: dict[str, int] = {}
    flagged = history[history[column].astype(bool)]
    for family, group in flagged.groupby("family_id"):
        positive = set(pd.to_datetime(group["as_of"]).dt.date)
        run = 0
        for day in reversed(observed):
            if day not in positive:
                break
            run += 1
        if run:
            streaks[str(family)] = run
    return streaks


# ---- log returns ----------------------------------------------------------

def log_return_panel(
    con: duckdb.DuckDBPyConnection, window_days: int = 7, min_sales: int = 5
) -> pd.DataFrame:
    """Daily log returns of Skinport sale medians, one row per name per day.

    The price is the last snapshot of each day's `window_days` median. Two
    things to know before regressing on it:

      * It is a rolling median. With a 7-day window, consecutive days share
        about six sevenths of their sales, so the series is far smoother than
        the market: most daily returns are exactly zero and the rest are
        jumps when the median steps to a neighbouring sale. A real price move
        therefore shows up late and spread over the window. Measured on
        2026-12-02 the lag-1 autocorrelation was about -0.02, so the overlap
        shows up as zeros and delay, not as momentum. The 24-hour window
        (window_days=1) avoids the overlap at the price of much more noise
        on anything that does not trade daily.
      * Returns are only formed between consecutive calendar days. A missing
        day leaves a hole, not a two-day return disguised as one.
    """
    frame = con.execute(
        """
        WITH daily AS (
            SELECT market_hash_name, CAST(observed_at AS DATE) AS day,
                   price_native AS price, sale_count,
                   ROW_NUMBER() OVER (
                       PARTITION BY market_hash_name, CAST(observed_at AS DATE)
                       ORDER BY observed_at DESC
                   ) AS r
            FROM price_observations
            WHERE venue = 'skinport' AND kind = 'completed_sale'
              AND stat = 'median' AND window_days = ?
        ),
        priced AS (
            SELECT market_hash_name, day, price, sale_count FROM daily
            WHERE r = 1 AND price > 0 AND sale_count >= ?
        )
        SELECT a.market_hash_name, a.day, LN(a.price / b.price) AS log_return
        FROM priced a
        JOIN priced b
          ON b.market_hash_name = a.market_hash_name AND b.day = a.day - INTERVAL 1 DAY
        """,
        [window_days, min_sales],
    ).fetch_df()
    frame["day"] = pd.to_datetime(frame["day"]).dt.date
    return frame


def lag1_autocorrelation(panel: pd.DataFrame) -> float | None:
    """Pooled correlation of a name's return with its own previous day's."""
    pairs = _lagged(panel)
    if len(pairs) < 30:
        return None
    return float(np.corrcoef(pairs["log_return"], pairs["previous"])[0, 1])


def _lagged(panel: pd.DataFrame) -> pd.DataFrame:
    previous = panel.rename(columns={"log_return": "previous"}).copy()
    previous["day"] = [d + timedelta(days=1) for d in previous["day"]]
    return panel.merge(previous, on=["market_hash_name", "day"])


# ---- event study ----------------------------------------------------------

def treated_names(con: duckdb.DuckDBPyConnection, predicate: dict) -> set[str]:
    """Names an event should have affected, from its metadata predicate.

    Keys (all optional, combined with AND): `rarities`, `variants`,
    `collections` (ids), and `in_case_with_rare_pool` (the skin's collection is
    linked to a case with a knife or glove pool). Everything else priced is
    the control group.
    """
    clauses, params = ["1 = 1"], []
    if predicate.get("rarities"):
        clauses.append("i.rarity IN (SELECT UNNEST(?::VARCHAR[]))")
        params.append(list(predicate["rarities"]))
    if predicate.get("variants"):
        clauses.append("i.variant IN (SELECT UNNEST(?::VARCHAR[]))")
        params.append(list(predicate["variants"]))
    if predicate.get("collections"):
        clauses.append("cs.collection_id IN (SELECT UNNEST(?::VARCHAR[]))")
        params.append(list(predicate["collections"]))
    if "in_case_with_rare_pool" in predicate:
        negate = "" if predicate["in_case_with_rare_pool"] else "NOT "
        clauses.append(
            f"""{negate}EXISTS (
                SELECT 1 FROM collection_crates cc
                JOIN crate_rare_pool rp USING (crate_id)
                WHERE cc.collection_id = cs.collection_id)"""
        )
    rows = con.execute(
        f"""
        SELECT DISTINCT i.market_hash_name
        FROM items i
        JOIN collection_skins cs USING (skin_id)
        JOIN pricing_universe pu USING (market_hash_name)
        WHERE {' AND '.join(clauses)}
        """,
        params,
    ).fetchall()
    return {row[0] for row in rows}


@dataclass(frozen=True)
class EventStudyResult:
    event_date: date
    window_days: int
    n_treated: int
    n_control: int
    did: float                 # extra mean daily log return of treated, post minus pre
    se: float                  # heteroskedasticity-robust (HC1)
    t_stat: float
    cumulative: float          # did * post-window days: the total abnormal move
    by_day: pd.DataFrame       # relative day, treated mean, control mean, gap

    def describe(self) -> str:
        return (
            f"event {self.event_date}, +/-{self.window_days} days: "
            f"{self.n_treated} treated, {self.n_control} control names; "
            f"DiD {self.did:+.4f} log points per day (SE {self.se:.4f}, "
            f"t {self.t_stat:+.2f}), cumulative {self.cumulative:+.1%}"
        )


def event_study(
    panel: pd.DataFrame,
    event_date: date,
    treated: set[str],
    window_days: int = 7,
    min_names: int = 20,
) -> EventStudyResult | None:
    """Difference-in-differences on log returns around one event.

    For every name, take its mean daily log return in the pre-window (the
    `window_days` days before the event) and in the post-window (the event day
    and the `window_days - 1` days after), and difference them. That removes
    anything constant about the name. Then regress the difference on a
    treated dummy:

        post_i - pre_i = a + b * treated_i + e_i

    `a` is what happened to everyone (the market moved), and `b` is the extra
    move in the treated group: the difference-in-differences estimate. One
    observation per name sidesteps the autocorrelation in daily returns, and
    the standard error is heteroskedasticity-robust (HC1) because cheap and
    expensive skins do not have the same return variance.

    The identifying assumption is parallel trends: without the event, treated
    and control names would have moved alike. `by_day` shows the daily gap in
    the pre-window so that can be looked at, not assumed.

    Known weakness, measured 2026-12-02: run on 13 placebo dates this design
    gave |t| > 1.96 on 5, where 1 in 20 is expected. Items share a daily shock
    (a market move, a snapshot taken at a different hour) that a per-item
    standard error treats as independent evidence, so the SE is too small.
    Until it is clustered by day and the control group is matched on price
    tier, read a t-statistic of 3 as about what a placebo gives.

    Returns None when either group has fewer than `min_names` names with
    returns in both windows.
    """
    rows = panel.copy()
    rows["rel"] = [(d - event_date).days for d in rows["day"]]
    rows = rows[(rows["rel"] >= -window_days) & (rows["rel"] < window_days)]
    rows["treated"] = rows["market_hash_name"].isin(treated)
    rows["post"] = rows["rel"] >= 0

    per_name = rows.pivot_table(
        index=["market_hash_name", "treated"], columns="post",
        values="log_return", aggfunc="mean",
    ).dropna()
    if True not in per_name.columns or False not in per_name.columns:
        return None
    delta = (per_name[True] - per_name[False]).to_numpy()
    flag = per_name.index.get_level_values("treated").to_numpy().astype(float)
    n_treated, n_control = int(flag.sum()), int((1 - flag).sum())
    if n_treated < min_names or n_control < min_names:
        return None

    design = np.column_stack([np.ones_like(flag), flag])
    beta, *_ = np.linalg.lstsq(design, delta, rcond=None)
    resid = delta - design @ beta
    bread = np.linalg.inv(design.T @ design)
    meat = design.T @ (design * (resid ** 2)[:, None])
    n, k = design.shape
    cov = bread @ meat @ bread * n / (n - k)
    se = float(np.sqrt(cov[1, 1]))

    by_day = (
        rows.groupby(["rel", "treated"])["log_return"].mean().unstack("treated")
        .rename(columns={True: "treated", False: "control"}).reset_index()
    )
    by_day["gap"] = by_day["treated"] - by_day["control"]
    return EventStudyResult(
        event_date=event_date,
        window_days=window_days,
        n_treated=n_treated,
        n_control=n_control,
        did=float(beta[1]),
        se=se,
        t_stat=float(beta[1] / se) if se > 0 else float("nan"),
        cumulative=float(np.expm1(beta[1] * window_days)),
        by_day=by_day,
    )


def events_in_range(
    con: duckdb.DuckDBPyConnection, first: date, last: date, window_days: int
) -> tuple[list[dict], list[dict]]:
    """Curated events split into (estimable, outside the price history)."""
    inside, outside = [], []
    for event_id, event_date, name, treatment in con.execute(
        "SELECT event_id, event_date, name, treatment FROM events ORDER BY event_date"
    ).fetchall():
        record = {
            "id": event_id, "date": event_date, "name": name,
            "treatment": json.loads(treatment or "{}"),
        }
        fits = (
            first is not None
            and event_date - timedelta(days=window_days) >= first
            and event_date + timedelta(days=window_days - 1) <= last
        )
        (inside if fits else outside).append(record)
    return inside, outside


# ---- AR(1) against the naive forecast --------------------------------------

@dataclass(frozen=True)
class ForecastComparison:
    n_train: int
    n_test: int
    phi: float                 # AR(1) coefficient on yesterday's return
    intercept: float
    rmse_ar1: float
    rmse_naive: float
    mae_ar1: float
    mae_naive: float

    @property
    def improvement(self) -> float:
        """Share of the naive RMSE that AR(1) removes. Negative = worse."""
        return 1.0 - self.rmse_ar1 / self.rmse_naive if self.rmse_naive else 0.0

    def describe(self) -> str:
        return (
            f"AR(1) phi {self.phi:+.3f} fitted on {self.n_train:,} returns; "
            f"out of sample on {self.n_test:,}: RMSE {self.rmse_ar1:.4f} vs naive "
            f"{self.rmse_naive:.4f} ({self.improvement:+.1%}), MAE {self.mae_ar1:.4f} "
            f"vs {self.mae_naive:.4f}"
        )


def ar1_vs_naive(panel: pd.DataFrame, train_share: float = 0.6) -> ForecastComparison | None:
    """Does yesterday's return predict today's better than predicting zero?

    AR(1) is the simplest time-series model and is plain regression:
    r_t = c + phi * r_{t-1} + e_t, pooled over names. The naive baseline is
    "no change", r_t = 0, which for prices is the random walk. The split is by
    date, earlier days for fitting and later days for testing, never at
    random: a random split would let the model see the future of the days it
    is tested on.

    Read the result with the price construction in mind: these are returns
    of rolling medians, so a phi different from zero would say something
    about the smoothing before it said anything about the market. On
    2026-12-02 phi was -0.02 and AR(1) did not beat the naive forecast.
    """
    pairs = _lagged(panel)
    days = sorted(pairs["day"].unique())
    if len(days) < 4:
        return None
    cut = days[max(int(len(days) * train_share) - 1, 0)]
    train, test = pairs[pairs["day"] <= cut], pairs[pairs["day"] > cut]
    if len(train) < 50 or len(test) < 50:
        return None
    phi, intercept = np.polyfit(train["previous"], train["log_return"], 1)
    predicted = intercept + phi * test["previous"]
    actual = test["log_return"]
    return ForecastComparison(
        n_train=len(train),
        n_test=len(test),
        phi=float(phi),
        intercept=float(intercept),
        rmse_ar1=float(np.sqrt(((actual - predicted) ** 2).mean())),
        rmse_naive=float(np.sqrt((actual ** 2).mean())),
        mae_ar1=float((actual - predicted).abs().mean()),
        mae_naive=float(actual.abs().mean()),
    )


# ---- report ---------------------------------------------------------------

def run_dynamics(cfg: Config, con: duckdb.DuckDBPyConnection) -> list[str]:
    """Everything Phase 3 can say from the data on hand, as printable lines."""
    settings = cfg.settings.get("dynamics", {})
    window = int(settings.get("event_window_days", 7))
    min_names = int(settings.get("min_names_per_group", 20))
    max_gap = int(settings.get("max_gap_days", 2))

    cover = coverage(con)
    out = ["coverage"]
    out.append(
        f"  {cover['days_with_data']} days with a Skinport snapshot from {cover['first']} "
        f"to {cover['last']}; {len(cover['missing'])} missing, longest hole "
        f"{cover['longest_gap']} days; {cover['days_evaluated']} days evaluated"
    )
    if cover["missing"]:
        out.append("  missing: " + ", ".join(str(d) for d in cover["missing"]))

    history = family_history(con)
    out += ["", "how long a positive-EV contract family stays positive"]
    if history.empty:
        out.append("  no contract evaluations yet")
    else:
        for label, column in (("any positive EV", "positive"),
                              ("positive and ranked", "positive_ranked")):
            spells = profit_spells(history, column, max_gap)
            if not spells:
                out.append(f"  {label}: no spell with a known start yet")
                continue
            curve = kaplan_meier([s.days for s in spells], [s.censored for s in spells])
            done = sum(not s.censored for s in spells)
            life = half_life(curve)
            out.append(
                f"  {label}: {len(spells):,} spells with a known start, {done:,} ended, "
                f"{len(spells) - done:,} still running or cut by a data hole; "
                f"half-life {'not reached' if life is None else f'{life} days'}"
            )
            for row in curve.head(6).itertuples(index=False):
                out.append(
                    f"    survive beyond {row.days:>2} days: {row.survival:.0%} "
                    f"({row.ended} of {row.at_risk} at risk ended)"
                )

    panel = log_return_panel(con, window_days=window)
    out += ["", "returns"]
    rho = lag1_autocorrelation(panel)
    out.append(
        f"  {len(panel):,} daily log returns of {window}-day medians; lag-1 "
        f"autocorrelation {'n/a' if rho is None else f'{rho:+.3f}'}"
    )
    comparison = ar1_vs_naive(panel)
    out.append(f"  {comparison.describe() if comparison else 'too little history for AR(1)'}")

    inside, outside = events_in_range(con, cover["first"], cover["last"], window)
    out += ["", "event study"]
    for event in inside:
        result = event_study(
            panel, event["date"], treated_names(con, event["treatment"]), window, min_names
        )
        out.append(
            f"  {event['id']}: "
            + (result.describe() if result else "too few names with returns in both windows")
        )
    for event in outside:
        out.append(
            f"  {event['id']} ({event['date']}) is outside the price history, which "
            f"starts {cover['first']}: not estimable without bought history"
        )
    if not inside:
        out.append(
            "  no curated event falls inside the price history yet; "
            "notebooks/03_market_dynamics.ipynb runs a placebo date to check the method"
        )
    return out
