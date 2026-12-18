"""regime.py: trend / range / chop, recent failed breakouts and the price-shock guard
(docs/PERPS_SPEC.md 6.3).

The bars are written so the inputs are exact: 15m bars with 14-point bodies and 9-point wicks make
the wick fractions add up to exactly 0.5625 and the efficiency ratio exactly |ups - downs| / 20; a
1h staircase has an ADX of exactly 100 and identical 1h bars exactly 0. That lets every threshold be
tested right at its boundary. Nothing here touches the network, the clock or the disk.
"""
from __future__ import annotations

import copy
import dataclasses
import math
from collections import deque

import pytest

from ctmc.perps.config import PERPS_DEFAULTS
from ctmc.perps.indicators import adx, efficiency_ratio
from ctmc.perps.models import Bar
from ctmc.perps.regime import classify, price_shock, recent_failed_breakout

M1, M15, H = 60, 900, 3600
T0 = 1736899200              # 2025-01-15 00:00 UTC
RCFG = copy.deepcopy(PERPS_DEFAULTS["regime"])
UP = math.inf


def mk(t, o, h, l, c, closed=True) -> Bar:
    return Bar(int(t), o, h, l, c, 1.0, None, None, closed, "")


def m15_bars(steps, start=1000.0, wicks=9.0) -> list[Bar]:
    """15m bars that each open at the previous close and move by the given step, with wicks of the
    given size above and below the body (one size for all bars, or one per bar)."""
    sizes = wicks if isinstance(wicks, list) else [wicks] * len(steps)
    out, c = [], start
    for i, (s, w) in enumerate(zip(steps, sizes)):
        o, c = c, c + s
        out.append(mk(T0 + i * M15, o, max(o, c) + w, min(o, c) - w, c))
    return out


def er_steps(ups: int, downs: int) -> list[float]:
    """21 steps of 14 points; the last 20 give an efficiency ratio of |ups - downs| / 20."""
    moves, u, d = [], ups, downs
    while u or d:                                    # interleaved, so the bars look like a market
        if u:
            moves.append(14.0)
            u -= 1
        if d:
            moves.append(-14.0)
            d -= 1
    return [14.0] + moves


def ramp_1h(n: int) -> list[Bar]:
    """n 1h bars, each with a higher high and a higher low: only +DI moves, so ADX is exactly 100."""
    return [mk(T0 - (n - k) * H, 100.0 + k, 100.5 + k, 99.5 + k, 100.2 + k) for k in range(n)]


def flat_1h(n: int) -> list[Bar]:
    """n identical 1h bars: neither side moves, so ADX is exactly 0."""
    return [mk(T0 - (n - k) * H, 100.0, 101.0, 99.0, 100.0) for k in range(n)]


def wavy_1h(n: int) -> list[Bar]:
    """A rising zigzag with a fractional ADX (about 26.5), for boundaries at a computed value."""
    out = []
    for k in range(n):
        base = 100.0 + 0.3 * k + (2.0 if k % 4 in (1, 2) else 0.0)
        out.append(mk(T0 - (n - k) * H, base, base + 1.0, base - 1.0, base + 0.5))
    return out


TREND_15M = m15_bars(er_steps(13, 7))       # ER exactly 0.30, wick mean exactly 0.5625
CHOP_15M = m15_bars(er_steps(11, 9))        # ER exactly 0.10, wick mean exactly 0.5625


def test_the_test_bars_are_exact():
    assert efficiency_ratio([b.c for b in TREND_15M], 20) == 0.30
    assert efficiency_ratio([b.c for b in CHOP_15M], 20) == 0.10
    assert len(TREND_15M) == len(CHOP_15M) == 21
    assert adx(ramp_1h(155)) == 100.0 and adx(flat_1h(155)) == 0.0
    assert 18 < adx(wavy_1h(155)) < 100


# --- classify -------------------------------------------------------------------------------------

def test_trend_needs_adx_and_er_at_or_above_their_thresholds():
    assert classify(TREND_15M, ramp_1h(155), RCFG) == "trend"              # ER exactly at trend_er
    assert classify(TREND_15M, ramp_1h(155), {**RCFG, "trend_er": math.nextafter(0.30, 1.0)}) == "unknown"
    assert classify(TREND_15M, ramp_1h(155), {**RCFG, "trend_adx": 100.0}) == "trend"
    assert classify(TREND_15M, ramp_1h(155), {**RCFG, "trend_adx": math.nextafter(100.0, UP)}) == "unknown"


def test_adx_exactly_at_the_trend_and_range_thresholds():
    h1 = wavy_1h(155)
    a = adx(h1)
    assert classify(TREND_15M, h1, {**RCFG, "trend_adx": a}) == "trend"
    assert classify(TREND_15M, h1, {**RCFG, "trend_adx": math.nextafter(a, UP)}) == "unknown"
    assert classify(TREND_15M, h1, {**RCFG, "trend_adx": 99.0, "range_adx": a}) == "unknown"     # strict <
    assert classify(TREND_15M, h1, {**RCFG, "trend_adx": 99.0, "range_adx": math.nextafter(a, UP)}) == "range"


def test_range_is_a_weak_adx_without_chop():
    assert classify(TREND_15M, flat_1h(155), RCFG) == "range"
    assert classify(TREND_15M, flat_1h(155), {**RCFG, "range_adx": 0.0}) == "unknown"
    assert classify(TREND_15M, flat_1h(155), {**RCFG, "range_adx": math.nextafter(0.0, 1.0)}) == "range"


def test_between_range_and_trend_is_unknown():
    # ADX 26.5 is not weak enough for a range, and ER 0.10 is too choppy for a trend (but the wicks
    # are thin, so it is not chop either)
    thin = m15_bars(er_steps(11, 9), wicks=1.0)
    assert classify(thin, wavy_1h(155), RCFG) == "unknown"


def test_chop_is_low_er_with_heavy_wicks_and_is_checked_before_range():
    assert classify(CHOP_15M, flat_1h(155), RCFG) == "chop"                # ADX 0 alone would say range
    assert classify(CHOP_15M, ramp_1h(155), RCFG) == "chop"
    assert classify(m15_bars(er_steps(11, 9), wicks=1.0), flat_1h(155), RCFG) == "range"   # thin wicks


def test_chop_boundaries_are_strict():
    assert classify(CHOP_15M, flat_1h(155), {**RCFG, "chop_er": 0.10}) == "range"
    assert classify(CHOP_15M, flat_1h(155), {**RCFG, "chop_er": math.nextafter(0.10, 1.0)}) == "chop"
    assert classify(CHOP_15M, flat_1h(155), {**RCFG, "chop_wick": 0.5625}) == "range"
    assert classify(CHOP_15M, flat_1h(155), {**RCFG, "chop_wick": math.nextafter(0.5625, 0.0)}) == "chop"


def test_chop_wins_over_trend_when_both_hold():
    cfg = {**RCFG, "chop_er": 0.5}                   # overlapping thresholds: ER 0.30 is chop and trend
    assert classify(TREND_15M, ramp_1h(155), cfg) == "chop"


def test_the_wick_mean_covers_exactly_the_last_12_bars():
    cfg = {**RCFG, "chop_wick": 0.5625}
    thirteenth = m15_bars(er_steps(11, 9), wicks=[9.0] * 8 + [40.0] + [9.0] * 12)
    assert classify(thirteenth, flat_1h(155), cfg) == "range"              # the 13th bar back is not counted
    twelfth = m15_bars(er_steps(11, 9), wicks=[9.0] * 9 + [40.0] + [9.0] * 11)
    assert classify(twelfth, flat_1h(155), cfg) == "chop"


def test_too_little_data_is_unknown():
    assert classify(CHOP_15M, flat_1h(155), RCFG) == "chop"
    assert classify(CHOP_15M[1:], flat_1h(155), RCFG) == "unknown"        # 20 closes: no ER of 20 moves
    # without ADX the regime is unknown even when the 15m bars look like chop: unknown is penalised in
    # the context score and chop is not, so calling it chop would help a setup that we know less about
    assert classify(CHOP_15M, flat_1h(154), RCFG) == "unknown"
    assert classify(TREND_15M, ramp_1h(154), RCFG) == "unknown"
    assert classify(CHOP_15M, None, RCFG) == "unknown"
    assert classify(None, flat_1h(155), RCFG) == "unknown"
    assert classify([], [], RCFG) == "unknown"


def test_forming_bars_are_not_history():
    m15 = TREND_15M + [mk(T0 + 21 * M15, 1084.0, 2000.0, 900.0, 1990.0, closed=False)]
    h1 = ramp_1h(155) + [mk(T0, 50.0, 300.0, 40.0, 60.0, closed=False)]
    assert classify(m15, h1, RCFG) == "trend"
    short = TREND_15M[1:] + [mk(T0 + 21 * M15, 1084.0, 1100.0, 1080.0, 1098.0, closed=False)]
    assert classify(short, ramp_1h(155), RCFG) == "unknown"                 # still only 20 closed bars
    assert classify(TREND_15M, ramp_1h(154) + [mk(T0, 254.0, 255.0, 253.0, 254.0, closed=False)],
                    RCFG) == "unknown"


def test_an_unusable_bar_makes_the_regime_unknown():
    wick = list(CHOP_15M)
    wick[-3] = dataclasses.replace(wick[-3], o=math.nan)                   # its wicks cannot be known
    assert classify(wick, flat_1h(155), RCFG) == "unknown"
    inverted = list(CHOP_15M)
    inverted[-1] = dataclasses.replace(inverted[-1], h=inverted[-1].l - 1.0)
    assert classify(inverted, flat_1h(155), RCFG) == "unknown"
    close = list(CHOP_15M)
    close[-15] = dataclasses.replace(close[-15], c=math.nan)              # inside the ER window only
    assert classify(close, flat_1h(155), RCFG) == "unknown"
    h1 = flat_1h(155)
    h1[100] = dataclasses.replace(h1[100], h=math.nan)
    assert classify(TREND_15M, h1, RCFG) == "unknown"


def test_classify_reads_deques_and_the_default_config():
    assert classify(deque(TREND_15M), deque(ramp_1h(155)), PERPS_DEFAULTS["regime"]) == "trend"
    assert classify(deque(TREND_15M), deque(ramp_1h(400)), RCFG) == "trend"         # longer history is fine


@pytest.mark.parametrize("key", ["trend_adx", "trend_er", "range_adx", "chop_er", "chop_wick"])
def test_classify_needs_every_threshold(key):
    missing = {k: v for k, v in RCFG.items() if k != key}
    with pytest.raises(ValueError):
        classify(TREND_15M, ramp_1h(155), missing)
    for bad in (math.nan, math.inf, None, "22", True):
        with pytest.raises(ValueError):
            classify(TREND_15M, ramp_1h(155), {**RCFG, key: bad})


def test_classify_needs_a_config():
    with pytest.raises(ValueError):
        classify(TREND_15M, ramp_1h(155), None)


# --- recent_failed_breakout -----------------------------------------------------------------------

def quiet(n: int) -> list[Bar]:
    """n quiet 15m bars: high 100.5, low 99.5, close 100."""
    return [mk(T0 + i * M15, 100.0, 100.5, 99.5, 100.0) for i in range(n)]


def closes(bars: list[Bar], at: dict[int, float]) -> list[Bar]:
    """A copy with bar i closed at at[i] (its high or low stretched to fit)."""
    out = list(bars)
    for i, c in at.items():
        b = out[i]
        out[i] = dataclasses.replace(b, c=c, h=max(b.h, c), l=min(b.l, c))
    return out


def test_failed_breakout_needs_lookback_plus_n_bars():
    assert recent_failed_breakout(quiet(36), "long") is False
    assert recent_failed_breakout(quiet(35), "long") is None
    assert recent_failed_breakout(quiet(36), "short") is False
    assert recent_failed_breakout([], "long") is None
    assert recent_failed_breakout(None, "short") is None


def test_a_breakout_that_closes_back_below_the_level_failed():
    assert recent_failed_breakout(closes(quiet(36), {30: 101.0, 31: 100.4}), "long") is True
    assert recent_failed_breakout(closes(quiet(36), {30: 101.0, 31: 100.8, 32: 100.4}), "long") is True


def test_a_breakout_that_holds_did_not_fail():
    assert recent_failed_breakout(closes(quiet(36), {30: 101.0, 31: 100.6, 32: 100.9}), "long") is False
    # a close exactly at the level is not back below it
    assert recent_failed_breakout(closes(quiet(36), {30: 101.0, 31: 100.5, 32: 100.5}), "long") is False
    # a close back below only on the third bar after is not within 2 bars
    assert recent_failed_breakout(closes(quiet(36), {28: 101.0, 29: 100.6, 30: 100.6, 31: 100.0}),
                                  "long") is False


def test_only_breakouts_whose_follow_through_is_known_count():
    bars = quiet(36)                                         # last index 35, within 2: i <= 33
    assert recent_failed_breakout(closes(bars, {34: 101.0, 35: 100.0}), "long") is False
    assert recent_failed_breakout(closes(bars, {33: 101.0, 34: 100.6, 35: 100.0}), "long") is True
    assert recent_failed_breakout(closes(bars, {33: 101.0, 34: 100.0}), "long") is True
    assert recent_failed_breakout(closes(bars, {33: 101.0, 34: 100.6, 35: 100.6}), "long") is False


def test_only_breakouts_inside_the_lookback_count():
    bars = quiet(50)                                         # the last 24 bars start at index 26
    assert recent_failed_breakout(closes(bars, {25: 101.0, 26: 100.0}), "long") is False
    assert recent_failed_breakout(closes(bars, {26: 101.0, 27: 100.0}), "long") is True


def test_the_level_is_the_high_of_the_n_bars_before():
    bars = quiet(36)
    spike_out = dataclasses.replace(bars[17], h=102.0)       # 13 bars before bar 30: not in its n = 12
    early = list(bars)
    early[17] = spike_out
    assert recent_failed_breakout(closes(early, {30: 101.0, 31: 100.0}), "long") is True
    late = list(bars)
    late[18] = dataclasses.replace(bars[18], h=102.0)        # 12 bars before: 101 is no breakout of 102
    assert recent_failed_breakout(closes(late, {30: 101.0, 31: 100.0}), "long") is False


def test_failed_breakdown_mirror_for_shorts():
    bars = quiet(36)
    assert recent_failed_breakout(closes(bars, {30: 99.0, 31: 99.6}), "short") is True
    assert recent_failed_breakout(closes(bars, {30: 99.0, 31: 99.5, 32: 99.2}), "short") is False
    assert recent_failed_breakout(closes(bars, {34: 99.0, 35: 100.0}), "short") is False
    assert recent_failed_breakout(closes(bars, {30: 101.0, 31: 100.0}), "short") is False
    assert recent_failed_breakout(closes(bars, {30: 99.0, 31: 99.6}), "long") is False


def test_a_forming_bar_is_no_follow_through():
    bars = closes(quiet(36), {34: 101.0})
    forming = mk(T0 + 36 * M15, 101.0, 101.0, 99.0, 99.5, closed=False)
    assert recent_failed_breakout(bars + [forming], "long") is False
    assert recent_failed_breakout(quiet(35) + [forming], "long") is None


def test_an_unusable_bar_in_the_window_is_unknown():
    bars = closes(quiet(40), {30: 101.0, 31: 100.0})
    broken = list(bars)
    broken[20] = dataclasses.replace(broken[20], h=math.nan)
    assert recent_failed_breakout(broken, "long") is None
    early = list(bars)
    early[2] = dataclasses.replace(early[2], h=math.nan)     # outside the last 36 bars: not read
    assert recent_failed_breakout(early, "long") is True


def test_failed_breakout_with_other_windows():
    bars = closes(quiet(9), {7: 101.0, 8: 100.0})            # lookback 6 + n 3; i <= 8 - 1
    assert recent_failed_breakout(bars, "long", lookback=6, n=3, within=1) is True
    held = closes(quiet(9), {7: 101.0, 8: 100.7})
    assert recent_failed_breakout(held, "long", lookback=6, n=3, within=1) is False
    late = closes(quiet(9), {6: 101.0, 7: 100.7, 8: 100.0})  # back below only 2 bars later
    assert recent_failed_breakout(late, "long", lookback=6, n=3, within=1) is False
    assert recent_failed_breakout(late, "long", lookback=6, n=3, within=2) is True
    assert recent_failed_breakout(bars[1:], "long", lookback=6, n=3, within=1) is None
    assert recent_failed_breakout(deque(bars), "long", lookback=6, n=3, within=1) is True


@pytest.mark.parametrize("kw", [{"side": "buy"}, {"lookback": 0}, {"n": 0}, {"within": 0}, {"lookback": 2},
                                {"lookback": True}, {"n": 1.5}, {"within": None}])
def test_failed_breakout_refuses_bad_arguments(kw):
    args = {"side": "long", "lookback": 24, "n": 12, "within": 2, **kw}
    with pytest.raises(ValueError):
        recent_failed_breakout(quiet(40), **args)


# --- price_shock ----------------------------------------------------------------------------------

def minutes(cs) -> list[Bar]:
    return [mk(T0 + i * M1, c, c + 0.05, c - 0.05, c) for i, c in enumerate(cs)]


def test_price_shock_at_exactly_mult_atr():
    assert price_shock(minutes([100.0, 100.5, 101.0, 101.5, 101.8, 102.0]), 1.0) is True
    assert price_shock(minutes([100.0, 100.5, 101.0, 101.5, 101.8, 101.9]), 1.0) is False
    assert price_shock(minutes([100.0, 100.0, 100.0, 100.0, 100.0, 101.5]), 0.75) is True     # 1.5 >= 1.5
    assert price_shock(minutes([100.0, 100.0, 100.0, 100.0, 100.0, 101.5]), math.nextafter(0.75, UP)) is False


def test_price_shock_counts_drops_too():
    assert price_shock(minutes([100.0, 99.5, 99.0, 98.5, 98.2, 98.0]), 1.0) is True
    assert price_shock(minutes([100.0, 99.5, 99.0, 98.5, 98.2, 98.1]), 1.0) is False


def test_price_shock_compares_the_close_n_bars_back_only():
    assert price_shock(minutes([100.0, 103.0, 104.0, 103.0, 101.0, 100.5]), 1.0) is False   # spike and back
    assert price_shock(minutes([90.0, 100.0, 100.0, 100.0, 100.0, 100.0, 101.5]), 1.0) is False


def test_price_shock_unknown_without_atr_or_bars():
    six = minutes([100.0, 100.5, 101.0, 101.5, 101.8, 102.0])
    for atr in (None, math.nan, math.inf, 0.0, -1.0, True):
        assert price_shock(six, atr) is None
    assert price_shock(six[1:], 1.0) is None
    assert price_shock([], 1.0) is None
    assert price_shock(None, 1.0) is None


def test_price_shock_ignores_a_forming_bar():
    six = minutes([100.0, 100.5, 101.0, 101.5, 101.8, 101.9])
    forming = mk(T0 + 6 * M1, 101.9, 130.0, 101.9, 129.0, closed=False)
    assert price_shock(six + [forming], 1.0) is False
    assert price_shock(six[1:] + [forming], 1.0) is None


def test_price_shock_with_unusable_closes_is_unknown():
    six = minutes([100.0, 100.5, 101.0, 101.5, 101.8, 102.0])
    for i in (0, 5):
        broken = list(six)
        broken[i] = dataclasses.replace(broken[i], c=math.nan)
        assert price_shock(broken, 1.0) is None


def test_price_shock_with_other_settings():
    four = minutes([100.0, 100.4, 100.9, 101.5])
    assert price_shock(four, 1.0, mult=1.5, n=3) is True
    assert price_shock(four, 1.0, mult=1.6, n=3) is False
    assert price_shock(deque(four), 1.0, mult=1.5, n=3) is True


@pytest.mark.parametrize("kw", [{"mult": 0.0}, {"mult": -1.0}, {"mult": math.nan}, {"mult": True},
                                {"n": 0}, {"n": 1.5}, {"n": True}])
def test_price_shock_refuses_bad_settings(kw):
    with pytest.raises(ValueError):
        price_shock(minutes([100.0] * 10), 1.0, **kw)


def test_price_shock_window_is_counted_in_closed_bars_so_a_gap_can_hide_or_show_a_shock():
    # spec 6.3: the last n closed 1m bars, not the last n minutes. Missing minutes stretch the window
    # back in time, which can hide a shock as well as show one; an unfilled gap blocks entries by
    # itself (6.6 rule 5), so only venue-confirmed empty minutes ever reach this
    spike = minutes([100.0, 103.0, 101.0, 100.0, 100.0, 100.0, 100.5, 101.0, 102.0, 102.5, 103.0])
    assert price_shock(spike, 1.0) is True                                  # minute 5 -> 10: +3.0
    assert price_shock(spike[:6] + spike[10:], 1.0) is False                # minutes 6-9 missing: vs minute 1
    calm = minutes([100.0, 97.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0])
    assert price_shock(calm, 1.0) is False
    assert price_shock(calm[:6] + calm[10:], 1.0) is True                   # vs minute 1 at 97


# --- untrusted numbers ----------------------------------------------------------------------------

HUGE = 10 ** 400            # JSON can carry an int no float can hold: unusable, never a crash


def test_an_int_too_big_for_a_float_is_unusable_not_a_crash():
    six = minutes([100.0, 100.5, 101.0, 101.5, 101.8, 102.0])
    assert price_shock(six, HUGE) is None
    for i in (0, 5):
        broken = list(six)
        broken[i] = dataclasses.replace(broken[i], c=HUGE)
        assert price_shock(broken, 1.0) is None
    with pytest.raises(ValueError):
        price_shock(six, 1.0, mult=HUGE)
    with pytest.raises(ValueError):
        classify(TREND_15M, ramp_1h(155), {**RCFG, "trend_adx": HUGE})
    wick = list(CHOP_15M)
    wick[-1] = dataclasses.replace(wick[-1], o=HUGE)
    assert classify(wick, flat_1h(155), RCFG) == "unknown"
    bars = closes(quiet(40), {30: 101.0, 31: 100.0})
    bars[20] = dataclasses.replace(bars[20], h=HUGE)
    assert recent_failed_breakout(bars, "long") is None
