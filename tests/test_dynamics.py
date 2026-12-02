"""Phase 3: spells, Kaplan-Meier, the event study and the AR(1) baseline."""

from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from cs2skins import dynamics as dyn

D0 = date(2026, 11, 8)


def day(n: int) -> date:
    return D0 + timedelta(days=n)


# ---- coverage -------------------------------------------------------------

def test_missing_days_lists_the_holes():
    days = [day(0), day(1), day(4), day(5)]
    assert dyn.missing_days(days) == [day(2), day(3)]
    assert dyn.missing_days([]) == []
    assert dyn._longest_run([day(2), day(3), day(7)]) == 2


# ---- spells ---------------------------------------------------------------

def test_a_spell_with_a_known_start_and_end():
    observed = [day(n) for n in range(8)]
    spells = dyn.find_spells("k", observed, {day(2), day(3), day(4)})
    assert len(spells) == 1
    assert (spells[0].start, spells[0].end, spells[0].days) == (day(2), day(4), 3)
    assert spells[0].censored is False


def test_a_spell_still_running_at_the_end_is_censored():
    observed = [day(n) for n in range(6)]
    spells = dyn.find_spells("k", observed, {day(3), day(4), day(5)})
    assert [(s.days, s.censored) for s in spells] == [(3, True)]


def test_a_spell_already_running_on_the_first_day_is_dropped():
    """Its start is unknown, so its length would be understated."""
    observed = [day(n) for n in range(6)]
    spells = dyn.find_spells("k", observed, {day(0), day(1), day(4)})
    assert [(s.start, s.days, s.censored) for s in spells] == [(day(4), 1, False)]


def test_a_hole_in_the_data_censors_the_spell_running_into_it():
    observed = [day(0), day(1), day(2), day(8), day(9)]
    spells = dyn.find_spells("k", observed, {day(1), day(2), day(8), day(9)}, max_gap_days=2)
    # The first spell ran into the six-day hole: at least 2 days, censored. What
    # is seen after the hole has no known start, so it is not counted.
    assert [(s.start, s.days, s.censored) for s in spells] == [(day(1), 2, True)]


def test_a_short_gap_does_not_break_a_spell():
    observed = [day(0), day(1), day(3), day(4)]
    spells = dyn.find_spells("k", observed, {day(1), day(3)}, max_gap_days=2)
    assert [(s.start, s.end, s.days, s.censored) for s in spells] == [
        (day(1), day(3), 3, False)]


def test_two_separate_spells():
    observed = [day(n) for n in range(9)]
    spells = dyn.find_spells("k", observed, {day(1), day(2), day(5), day(6), day(7)})
    assert [(s.days, s.censored) for s in spells] == [(2, False), (3, False)]


# ---- Kaplan-Meier ---------------------------------------------------------

def test_kaplan_meier_by_hand():
    # Durations 1, 2, 2+, 3, 5+ (+ = censored).
    curve = dyn.kaplan_meier([1, 2, 2, 3, 5], [False, False, True, False, True])
    rows = {r.days: r for r in curve.itertuples()}
    assert rows[1].at_risk == 5 and rows[1].survival == pytest.approx(4 / 5)
    assert rows[2].at_risk == 4 and rows[2].survival == pytest.approx(4 / 5 * 3 / 4)
    # At t = 3 only two spells are still at risk; one ends.
    assert rows[3].at_risk == 2 and rows[3].survival == pytest.approx(0.6 * 1 / 2)
    assert dyn.half_life(curve) == 3


def test_censoring_lengthens_the_estimate_compared_with_ignoring_it():
    durations, censored = [1, 1, 4, 4, 4, 4], [False, False, True, True, True, True]
    honest = dyn.kaplan_meier(durations, censored)
    naive = dyn.kaplan_meier(durations, [False] * 6)
    assert dyn.half_life(honest) is None          # fewer than half ever ended
    assert dyn.half_life(naive) == 4


def test_no_uncensored_spell_gives_an_empty_curve():
    curve = dyn.kaplan_meier([3, 4], [True, True])
    assert curve.empty and dyn.half_life(curve) is None


def _history() -> pd.DataFrame:
    rows = []
    for n in range(6):
        rows.append({"as_of": day(n), "family_id": "always", "positive": True})
        rows.append({"as_of": day(n), "family_id": "late", "positive": n >= 3})
        rows.append({"as_of": day(n), "family_id": "blip", "positive": n == 2})
    return pd.DataFrame(rows)


def test_profit_spells_and_current_streaks_from_a_family_history():
    history = _history()
    spells = {s.key: s for s in dyn.profit_spells(history)}
    assert "always" not in spells                      # start unknown
    assert (spells["late"].days, spells["late"].censored) == (3, True)
    assert (spells["blip"].days, spells["blip"].censored) == (1, False)
    assert dyn.current_streaks(history) == {"always": 6, "late": 3}


# ---- event study ----------------------------------------------------------

def _panel(effect: float, seed: int = 0, names: int = 120) -> tuple[pd.DataFrame, set, date]:
    """Daily returns with a common market move and an extra post-event drift."""
    rng = np.random.default_rng(seed)
    event = day(10)
    treated = {f"t{i}" for i in range(names // 2)}
    rows = []
    for name in list(treated) + [f"c{i}" for i in range(names // 2)]:
        drift = rng.normal(0, 0.002)                   # name-specific trend
        for n in range(3, 18):
            market = 0.01 if n >= 10 else 0.0          # everyone moves after the event
            extra = effect if (name in treated and n >= 10) else 0.0
            rows.append({"market_hash_name": name, "day": day(n),
                         "log_return": drift + market + extra + rng.normal(0, 0.01)})
    return pd.DataFrame(rows), treated, event


def test_event_study_recovers_the_treatment_effect_not_the_market_move():
    panel, treated, event = _panel(effect=-0.02)
    result = dyn.event_study(panel, event, treated, window_days=7)
    assert (result.n_treated, result.n_control) == (60, 60)
    # The +1% a day that everyone got is differenced away.
    assert result.did == pytest.approx(-0.02, abs=0.004)
    assert result.t_stat < -5
    assert result.cumulative == pytest.approx(np.expm1(-0.02 * 7), abs=0.03)
    pre = result.by_day[result.by_day["rel"] < 0]["gap"]
    post = result.by_day[result.by_day["rel"] >= 0]["gap"]
    assert abs(pre.mean()) < 0.005 and post.mean() == pytest.approx(-0.02, abs=0.005)


def test_a_placebo_event_finds_nothing():
    panel, treated, event = _panel(effect=0.0, seed=5)
    result = dyn.event_study(panel, event, treated, window_days=7)
    assert abs(result.t_stat) < 2.5
    assert abs(result.did) < 0.004


def test_event_study_needs_enough_names_in_both_groups():
    panel, treated, event = _panel(effect=-0.02, names=20)
    assert dyn.event_study(panel, event, treated, window_days=7, min_names=20) is None
    # No data after the event at all.
    assert dyn.event_study(panel, day(40), treated, window_days=7) is None


# ---- AR(1) ----------------------------------------------------------------

def _ar_panel(phi: float, seed: int = 0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    rows = []
    for i in range(200):
        r = 0.0
        for n in range(20):
            r = phi * r + rng.normal(0, 0.02)
            rows.append({"market_hash_name": f"n{i}", "day": day(n), "log_return": r})
    return pd.DataFrame(rows)


def test_ar1_beats_naive_when_returns_really_are_autocorrelated():
    panel = _ar_panel(phi=0.5)
    assert dyn.lag1_autocorrelation(panel) == pytest.approx(0.5, abs=0.05)
    result = dyn.ar1_vs_naive(panel)
    assert result.phi == pytest.approx(0.5, abs=0.05)
    assert result.rmse_ar1 < result.rmse_naive
    assert result.improvement == pytest.approx(1 - np.sqrt(1 - 0.25), abs=0.04)


def test_ar1_does_not_beat_naive_on_white_noise():
    result = dyn.ar1_vs_naive(_ar_panel(phi=0.0, seed=2))
    assert abs(result.phi) < 0.05
    assert abs(result.improvement) < 0.01


def test_returns_across_a_missing_day_are_not_paired():
    panel = _ar_panel(phi=0.5)
    holed = panel[panel["day"] != day(10)]
    pairs = dyn._lagged(holed)
    assert day(10) not in set(pairs["day"]) and day(11) not in set(pairs["day"])


def test_too_little_history_is_reported_as_none():
    panel = _ar_panel(phi=0.5)
    assert dyn.ar1_vs_naive(panel[panel["day"] <= day(2)]) is None
    assert dyn.lag1_autocorrelation(panel.head(5)) is None
