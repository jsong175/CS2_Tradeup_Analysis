"""Phase 2: test the fair-value rule instead of assuming it.

Three questions, each answered from price_observations:

  1. Do the two cash venues agree? Regress log(Skinport sale median) on
     log(CSFloat sale median) per price tier. A slope near 1 with a tight
     residual means they agree up to a constant factor; a loose fit marks a
     tier where a single-venue price should not be trusted.
  2. How much of CSFloat's raw sale median is sticker and low-float premium?
     Compare it with CSFloat's own base_price for the generic item. This
     settles the output-side rule (lower net vs best net).
  3. How many sales make a median trustworthy? Compare Skinport's 7-day median
     with its own 30-day median for the same name, as a function of how many
     sales the 7-day window held. The fewer the sales, the further a median
     strays; the minimum sale count is where the curve reaches its floor.

The fitting functions are pure and unit-tested on synthetic data. The loaders
read the observation layer, so nothing here depends on the fair-value rule it
is testing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import duckdb
import numpy as np
import pandas as pd

from .config import Config


@dataclass(frozen=True)
class LogLogFit:
    n: int
    slope: float
    intercept: float           # in logs; exp(intercept) is the level ratio at $1
    resid_sd: float            # SD of log residuals: about the % scatter
    r2: float
    slope_ci: tuple[float, float]
    resid_sd_ci: tuple[float, float]
    median_ratio: float        # median of y / x, the plain-language summary

    def describe(self) -> str:
        return (
            f"n={self.n}, slope {self.slope:.3f} "
            f"[{self.slope_ci[0]:.3f}, {self.slope_ci[1]:.3f}], "
            f"residual SD {self.resid_sd:.3f} "
            f"[{self.resid_sd_ci[0]:.3f}, {self.resid_sd_ci[1]:.3f}], "
            f"R2 {self.r2:.3f}, median ratio {self.median_ratio:.3f}"
        )


def _ols(lx: np.ndarray, ly: np.ndarray) -> tuple[float, float, float, float]:
    slope, intercept = np.polyfit(lx, ly, 1)
    resid = ly - (intercept + slope * lx)
    total = ((ly - ly.mean()) ** 2).sum()
    r2 = 1.0 - (resid ** 2).sum() / total if total > 0 else float("nan")
    return float(slope), float(intercept), float(resid.std(ddof=2)), float(r2)


def loglog_fit(
    x: np.ndarray,
    y: np.ndarray,
    *,
    n_boot: int = 2000,
    ci: tuple[float, float] = (0.025, 0.975),
    rng: np.random.Generator | None = None,
) -> LogLogFit | None:
    """OLS of log(y) on log(x) with bootstrap intervals. None if too few points.

    The bootstrap resamples items (pairs), which is the right unit: the
    question is how the fit would move with a different set of skins. It makes
    no normality assumption about the residuals, which matters here because a
    few stickered outliers give them a fat right tail.
    """
    x, y = np.asarray(x, dtype=float), np.asarray(y, dtype=float)
    ok = (x > 0) & (y > 0) & np.isfinite(x) & np.isfinite(y)
    x, y = x[ok], y[ok]
    if x.size < 8 or np.ptp(np.log(x)) == 0:
        return None
    lx, ly = np.log(x), np.log(y)
    slope, intercept, resid_sd, r2 = _ols(lx, ly)

    rng = rng or np.random.default_rng(0)
    slopes, sds = [], []
    for _ in range(n_boot):
        pick = rng.integers(0, x.size, x.size)
        if np.ptp(lx[pick]) == 0:
            continue
        b_slope, _, b_sd, _ = _ols(lx[pick], ly[pick])
        slopes.append(b_slope)
        sds.append(b_sd)
    return LogLogFit(
        n=int(x.size),
        slope=slope,
        intercept=intercept,
        resid_sd=resid_sd,
        r2=r2,
        slope_ci=tuple(float(v) for v in np.quantile(slopes, ci)),
        resid_sd_ci=tuple(float(v) for v in np.quantile(sds, ci)),
        median_ratio=float(np.median(y / x)),
    )


# ---- loaders --------------------------------------------------------------

PAIRS_SQL = """
WITH latest AS (
    SELECT market_hash_name, venue, kind, stat, window_days, price_usd, sale_count,
           ROW_NUMBER() OVER (
               PARTITION BY market_hash_name, venue, kind, stat, window_days
               ORDER BY observed_at DESC
           ) AS r
    FROM price_observations
    WHERE observed_at < ?::DATE + INTERVAL 1 DAY
      AND observed_at >= ?::DATE - INTERVAL 30 DAY
      AND price_usd IS NOT NULL
)
SELECT
    pu.market_hash_name, pu.variant, pu.rarity,
    sp.price_usd  AS skinport_usd,  sp.sale_count AS skinport_sales,
    cs.price_usd  AS csfloat_usd,   cs.sale_count AS csfloat_sales,
    base.price_usd AS csfloat_base_usd
FROM pricing_universe pu
JOIN latest sp ON sp.market_hash_name = pu.market_hash_name AND sp.r = 1
    AND sp.venue = 'skinport' AND sp.kind = 'completed_sale'
    AND sp.stat = 'median' AND sp.window_days = 30
LEFT JOIN latest cs ON cs.market_hash_name = pu.market_hash_name AND cs.r = 1
    AND cs.venue = 'csfloat' AND cs.kind = 'completed_sale' AND cs.stat = 'median'
LEFT JOIN latest base ON base.market_hash_name = pu.market_hash_name AND base.r = 1
    AND base.venue = 'csfloat' AND base.kind = 'reference_model'
WHERE NOT pu.phase_ambiguous
"""


def load_venue_pairs(
    cfg: Config, con: duckdb.DuckDBPyConnection, as_of: date
) -> pd.DataFrame:
    """One row per name: Skinport and CSFloat sale medians, and CSFloat's base.

    Tier is assigned from the Skinport price, the venue every row has, so the
    tier boundaries do not depend on the venue being tested against it.
    """
    frame = con.execute(PAIRS_SQL, [as_of, as_of]).fetch_df()
    frame["tier"] = [cfg.tier_for(float(p)).name for p in frame["skinport_usd"]]
    return frame


def cross_venue_agreement(
    pairs: pd.DataFrame, min_sales: int = 5, rng: np.random.Generator | None = None
) -> dict[str, LogLogFit | None]:
    """log(Skinport) on log(CSFloat) per tier, on names both venues have sold.

    Thin medians are left out on both sides: the question is whether the
    venues agree when each has a real price, not whether two noisy numbers do.
    """
    both = pairs.dropna(subset=["csfloat_usd", "skinport_usd"])
    both = both[
        (both["csfloat_sales"] >= min_sales) & (both["skinport_sales"] >= min_sales)
    ]
    rng = rng or np.random.default_rng(0)
    fits: dict[str, LogLogFit | None] = {}
    for tier in ["cheap", "mid", "high", "all"]:
        subset = both if tier == "all" else both[both["tier"] == tier]
        fits[tier] = loglog_fit(
            subset["csfloat_usd"].to_numpy(), subset["skinport_usd"].to_numpy(), rng=rng
        )
    return fits


@dataclass(frozen=True)
class PremiumSummary:
    n: int
    median: float              # median of raw sale median / base_price
    q25: float
    q75: float
    share_above_5pct: float
    median_ci: tuple[float, float]


def csfloat_premium(
    pairs: pd.DataFrame,
    min_sales: int = 5,
    n_boot: int = 2000,
    rng: np.random.Generator | None = None,
) -> dict[str, PremiumSummary | None]:
    """CSFloat's raw sale median over its own base_price, per tier.

    base_price is CSFloat's float- and sticker-neutral estimate for the generic
    item. A ratio above 1 is premium that a generic copy would not earn, which
    is exactly what must not leak into an output's value.
    """
    rows = pairs.dropna(subset=["csfloat_usd", "csfloat_base_usd"])
    rows = rows[(rows["csfloat_sales"] >= min_sales) & (rows["csfloat_base_usd"] > 0)]
    rng = rng or np.random.default_rng(0)
    out: dict[str, PremiumSummary | None] = {}
    for tier in ["cheap", "mid", "high", "all"]:
        subset = rows if tier == "all" else rows[rows["tier"] == tier]
        ratio = (subset["csfloat_usd"] / subset["csfloat_base_usd"]).to_numpy()
        if ratio.size < 8:
            out[tier] = None
            continue
        boots = [
            np.median(ratio[rng.integers(0, ratio.size, ratio.size)])
            for _ in range(n_boot)
        ]
        out[tier] = PremiumSummary(
            n=int(ratio.size),
            median=float(np.median(ratio)),
            q25=float(np.quantile(ratio, 0.25)),
            q75=float(np.quantile(ratio, 0.75)),
            share_above_5pct=float((ratio > 1.05).mean()),
            median_ci=tuple(float(v) for v in np.quantile(boots, [0.025, 0.975])),
        )
    return out


def which_csfloat_price_tracks_skinport(pairs: pd.DataFrame, min_sales: int = 5) -> dict:
    """Is Skinport closer to CSFloat's raw sale median or to its base_price?

    Median absolute log gap to each, on names that have all three. If the
    base_price sits closer, the raw median is the one carrying the premium.
    """
    rows = pairs.dropna(subset=["csfloat_usd", "csfloat_base_usd", "skinport_usd"])
    rows = rows[(rows["csfloat_sales"] >= min_sales) & (rows["skinport_sales"] >= min_sales)]
    if rows.empty:
        return {"n": 0}
    raw = np.log(rows["skinport_usd"] / rows["csfloat_usd"])
    base = np.log(rows["skinport_usd"] / rows["csfloat_base_usd"])
    return {
        "n": int(len(rows)),
        "median_gap_raw": float(raw.median()),
        "median_gap_base": float(base.median()),
        "mad_raw": float(raw.abs().median()),
        "mad_base": float(base.abs().median()),
    }


# ---- minimum sale count ---------------------------------------------------

WINDOWS_SQL = """
WITH snap AS (
    SELECT MAX(observed_at) AS at
    FROM price_observations
    WHERE venue = 'skinport' AND kind = 'completed_sale'
      AND observed_at < ?::DATE + INTERVAL 1 DAY
)
SELECT o.market_hash_name, o.window_days, o.price_usd, o.sale_count
FROM price_observations o, snap
WHERE o.venue = 'skinport' AND o.kind = 'completed_sale' AND o.stat = 'median'
  AND o.observed_at = snap.at AND o.window_days IN (7, 30)
"""


def load_window_pairs(con: duckdb.DuckDBPyConnection, days: list[date]) -> pd.DataFrame:
    """Skinport 7-day and 30-day medians side by side, one snapshot per day."""
    frames = []
    for day in days:
        long = con.execute(WINDOWS_SQL, [day]).fetch_df()
        if long.empty:
            continue
        wide = long.pivot_table(
            index="market_hash_name", columns="window_days",
            values=["price_usd", "sale_count"], aggfunc="first",
        )
        wide.columns = [f"{'median' if a == 'price_usd' else 'sales'}_{b}" for a, b in wide.columns]
        wide = wide.dropna().reset_index()
        wide["snapshot"] = day
        frames.append(wide)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


SALE_COUNT_BINS = [1, 2, 3, 4, 5, 6, 8, 10, 15, 20, 30, 50, 100]


def median_noise_by_sale_count(
    windows: pd.DataFrame, reference_min_sales: int = 60
) -> pd.DataFrame:
    """How far a median of n sales strays, by n.

    For names whose 30-day median rests on at least `reference_min_sales`
    sales, the 30-day median is treated as the true price and the 7-day
    median as an estimate from fewer sales. The absolute log gap between them
    is the error of a median of n = (7-day sales) observations. Reported per
    bin of n: the median gap, the 90th percentile, and the count.

    The gap has a floor that no sample size removes, because a week's prices
    can genuinely differ from the month's. The curve flattens onto that floor.
    """
    rows = windows[windows["sales_30"] >= reference_min_sales].copy()
    rows["gap"] = np.log(rows["median_7"] / rows["median_30"]).abs()
    edges = SALE_COUNT_BINS + [np.inf]
    rows["bin"] = pd.cut(rows["sales_7"], edges, right=False, labels=SALE_COUNT_BINS)
    table = (
        rows.groupby("bin", observed=True)["gap"]
        .agg(n="size", median_gap="median", p90_gap=lambda s: s.quantile(0.90))
        .reset_index()
        .rename(columns={"bin": "min_sales_in_bin"})
    )
    table["min_sales_in_bin"] = table["min_sales_in_bin"].astype(int)
    return table


def noise_floor(noise: pd.DataFrame, deep_from: int = 20) -> float | None:
    """The gap that no sample size removes: the median gap of the deep bins."""
    deep = noise[noise["min_sales_in_bin"] >= deep_from]
    if deep.empty or deep["n"].sum() == 0:
        return None
    return float(np.average(deep["median_gap"], weights=deep["n"]))


def recommend_min_sale_count(
    noise: pd.DataFrame,
    floor_ratio: float = 1.5,
    min_names: int = 30,
    deep_from: int = 20,
) -> int | None:
    """Smallest sale count from which a median is about as good as it gets.

    The typical gap falls with n and then flattens onto a floor set by real
    week-to-month price movement. More sales cannot beat the floor, so the
    useful minimum is where the curve reaches it: the smallest bin whose
    median gap is within `floor_ratio` of the floor, with every larger bin
    also within it so one lucky bin cannot set the answer. Bins with fewer
    than `min_names` names are too noisy to judge and are skipped, which
    means the answer can never be below the first well-populated bin.
    """
    floor = noise_floor(noise, deep_from)
    if floor is None:
        return None
    usable = noise[noise["n"] >= min_names].sort_values("min_sales_in_bin")
    answer = None
    for _, row in usable[::-1].iterrows():
        if row["median_gap"] <= floor_ratio * floor:
            answer = int(row["min_sales_in_bin"])
        else:
            break
    return answer


# ---- report ---------------------------------------------------------------

@dataclass
class ValidationReport:
    as_of: date
    agreement: dict
    premium: dict
    tracking: dict
    noise: pd.DataFrame
    recommended_min_sales: int | None
    floor: float | None
    floor_ratio: float
    n_pairs: int

    def lines(self) -> list[str]:
        out = [f"pricing validation as of {self.as_of}", ""]
        out.append("1. log(Skinport) on log(CSFloat), sale medians, both with enough sales")
        for tier, fit in self.agreement.items():
            out.append(f"   {tier:<6} {fit.describe() if fit else 'too few names'}")
        out += ["", "2. CSFloat raw sale median / CSFloat base_price"]
        for tier, s in self.premium.items():
            out.append(
                f"   {tier:<6} too few names" if s is None else
                f"   {tier:<6} n={s.n}, median {s.median:.3f} "
                f"[{s.median_ci[0]:.3f}, {s.median_ci[1]:.3f}], middle 50% "
                f"{s.q25:.3f} to {s.q75:.3f}, {s.share_above_5pct:.0%} of names above 1.05"
            )
        t = self.tracking
        if t.get("n"):
            out.append(
                f"   Skinport vs CSFloat on {t['n']} names: median log gap "
                f"{t['median_gap_raw']:+.3f} to the raw median, "
                f"{t['median_gap_base']:+.3f} to base_price; median absolute gap "
                f"{t['mad_raw']:.3f} vs {t['mad_base']:.3f}"
            )
        out += ["", "3. |log(7-day median / 30-day median)| on Skinport, by 7-day sales"]
        out.append("   sales>=      names   median gap    p90 gap")
        for row in self.noise.itertuples(index=False):
            out.append(
                f"   {row.min_sales_in_bin:>6} {row.n:>10,} {row.median_gap:>12.3f} "
                f"{row.p90_gap:>10.3f}"
            )
        if self.floor is not None:
            out.append(
                f"   floor (median gap at 20+ sales) {self.floor:.3f}; smallest sale "
                f"count within {self.floor_ratio:g}x of it: {self.recommended_min_sales}"
            )
        return out


def run_validation(
    cfg: Config, con: duckdb.DuckDBPyConnection, as_of: date | None = None
) -> ValidationReport:
    target = as_of or con.execute(
        "SELECT MAX(CAST(observed_at AS DATE)) FROM price_observations"
    ).fetchall()[0][0]
    settings = cfg.settings.get("validation", {})
    floor_ratio = float(settings.get("noise_floor_ratio", 1.5))
    min_sales = int(settings.get("min_sales_for_fit", 5))
    rng = np.random.default_rng(int(settings.get("seed", 20261202)))

    pairs = load_venue_pairs(cfg, con, target)
    # One snapshot a week: adjacent days share most of their 30-day window and
    # would count the same sales several times over.
    days = [
        row[0]
        for row in con.execute(
            """
            SELECT DISTINCT CAST(observed_at AS DATE) AS d FROM price_observations
            WHERE venue = 'skinport' AND kind = 'completed_sale'
              AND CAST(observed_at AS DATE) <= ? ORDER BY d DESC
            """,
            [target],
        ).fetchall()
    ]
    weekly: list[date] = []
    for day in days:
        if not weekly or (weekly[-1] - day).days >= 7:
            weekly.append(day)
    noise = median_noise_by_sale_count(
        load_window_pairs(con, weekly), int(settings.get("reference_min_sales", 60))
    )
    return ValidationReport(
        as_of=target,
        agreement=cross_venue_agreement(pairs, min_sales, rng),
        premium=csfloat_premium(pairs, min_sales, rng=rng),
        tracking=which_csfloat_price_tracks_skinport(pairs, min_sales),
        noise=noise,
        recommended_min_sales=recommend_min_sale_count(noise, floor_ratio),
        floor=noise_floor(noise),
        floor_ratio=floor_ratio,
        n_pairs=int(pairs["csfloat_usd"].notna().sum()),
    )
