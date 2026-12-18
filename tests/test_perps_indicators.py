"""indicators.py: pure fixed-window indicators and the seasonal volume baseline.

Values are checked against hand-worked cases and against plain reference computations written from
the spec text (6.2). Nothing here touches the network, the clock or the disk.
"""
from __future__ import annotations

import math
import random
import statistics
from collections import deque
from datetime import datetime, timezone

import pytest

from ctmc.perps.indicators import (VolumeBaseline, adx, atr, book_imbalance, buy_ratio, cvd_divergence,
                                   cvd_slope, donchian, efficiency_ratio, ema, ema_last, rolling_volume,
                                   rolling_vwap, session_vwap, structure, swing_points, trend_state,
                                   true_ranges, vwap, wick_profile)
from ctmc.perps.models import INSUFFICIENT, Bar, BookSnapshot, TrendState

LA = "America/Los_Angeles"
MIN, HOUR, DAY = 60, 3600, 86400
T0 = 1736899200                     # 2025-01-15 00:00 UTC


def utc(text: str) -> int:
    return int(datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp())


def mk(t, o, h, l, c, v=1.0, buy_v=None, closed=True) -> Bar:
    return Bar(t, o, h, l, c, v, buy_v, None, closed, "")


def ramp(n: int, step: float = 1.0, half_range: float = 10.0, start: float = 1000.0) -> list[Bar]:
    """n hourly bars whose close moves by step each bar, high and low half_range away from it.
    Every true range is 2 * half_range (for |step| <= half_range), so ATR is exactly that."""
    return [mk(T0 + i * HOUR, start + step * i, start + step * i + half_range,
               start + step * i - half_range, start + step * i, 100.0, 50.0) for i in range(n)]


def walk(n: int, seed: int = 1, tf_s: int = HOUR) -> list[Bar]:
    rng = random.Random(seed)
    px, out = 100.0, []
    for i in range(n):
        o = px
        c = max(1.0, o * (1 + rng.gauss(0, 0.01)))
        h = max(o, c) * (1 + abs(rng.gauss(0, 0.004)))
        l = min(o, c) * (1 - abs(rng.gauss(0, 0.004)))
        v = rng.uniform(10, 100)
        out.append(Bar(T0 + i * tf_s, o, h, l, c, v, v * rng.uniform(0.2, 0.8), 5, True, ""))
        px = c
    return out


def ref_atr(bars, n):
    w = bars[-(10 * n + 1):]
    trs = [max(b.h - b.l, abs(b.h - a.c), abs(b.l - a.c)) for a, b in zip(w, w[1:])]
    out = sum(trs[:n]) / n
    for tr in trs[n:]:
        out = (out * (n - 1) + tr) / n
    return out


def ref_adx(bars, n):
    w = bars[-(11 * n + 1):]
    trs, pdm, mdm = [], [], []
    for a, b in zip(w, w[1:]):
        up, down = b.h - a.h, a.l - b.l
        pdm.append(up if up > down and up > 0 else 0.0)
        mdm.append(down if down > up and down > 0 else 0.0)
        trs.append(max(b.h - b.l, abs(b.h - a.c), abs(b.l - a.c)))

    def smooth(xs):
        s = sum(xs[:n]) / n
        out = [s]
        for x in xs[n:]:
            s = (s * (n - 1) + x) / n
            out.append(s)
        return out

    dx = []
    for t, p, m in zip(smooth(trs), smooth(pdm), smooth(mdm)):
        pdi, mdi = 100 * p / t, 100 * m / t
        dx.append(0.0 if pdi + mdi == 0 else 100 * abs(pdi - mdi) / (pdi + mdi))
    assert len(dx) == 10 * n + 1
    out = sum(dx[:n]) / n
    for x in dx[n:]:
        out = (out * (n - 1) + x) / n
    return out


# --- ema ----------------------------------------------------------------------------------------

def test_ema_is_seeded_with_the_sma_and_uses_exactly_the_last_5p_values():
    assert ema([float(v) for v in range(1, 11)], 2) == pytest.approx([None] + [i + 0.5 for i in range(1, 10)])
    out = ema([float(v) for v in range(1, 13)], 2)            # 12 values: only the last 10 count
    assert out[:3] == [None, None, None]
    assert out[3:] == pytest.approx([i + 0.5 for i in range(3, 12)], rel=1e-12)
    assert ema([1.0, 2.0, 3.0, 4.0, 5.0], 1) == [1.0, 2.0, 3.0, 4.0, 5.0]


def test_ema_with_fewer_than_5p_values_is_unknown_everywhere():
    assert ema([float(v) for v in range(9)], 2) == [None] * 9
    assert ema([], 3) == []
    assert ema_last([float(v) for v in range(9)], 2) is None
    assert ema_last([], 1) is None


def test_ema_last_is_the_last_ema_value_and_ignores_older_values():
    rng = random.Random(4)
    values = [rng.uniform(50, 150) for _ in range(500)]
    assert ema_last(values, 20) == ema(values, 20)[-1]
    assert ema_last(values, 20) == ema_last(values[-100:], 20)
    assert ema_last([math.nan] + [float(v) for v in range(10)], 2) == pytest.approx(8.5)   # outside the window
    assert ema_last([float(v) for v in range(9)] + [math.nan], 2) is None                    # inside it: unknown
    with pytest.raises(ValueError):
        ema([1.0] * 10, 0)


def test_ema_takes_any_iterable_not_only_a_list():
    # a one-pass iterator used to be read twice, so every value came back unknown
    values = [float(v) for v in range(1, 13)]
    assert ema(iter(values), 2) == ema(values, 2)
    assert ema((v for v in values), 2) == ema(values, 2)
    assert ema(deque(values), 2) == ema(tuple(values), 2) == ema(values, 2)
    assert ema(iter(values), 2)[-1] == ema_last(iter(values), 2)


# --- true ranges, ATR, ADX ----------------------------------------------------------------------

def test_true_range_uses_the_previous_close():
    bars = [mk(T0, 9, 10, 8, 9), mk(T0 + 60, 9.5, 12, 9.5, 11), mk(T0 + 120, 11, 11.5, 10.8, 11),
            mk(T0 + 180, 9, 9, 8, 8.5)]
    assert true_ranges(bars) == pytest.approx([3.0, 0.7, 3.0])
    assert true_ranges(bars[:1]) == [] and true_ranges([]) == []


def test_atr_is_wilders_rma_over_exactly_10n_true_ranges():
    bars = walk(400, seed=2)
    assert atr(bars, 14) == pytest.approx(ref_atr(bars, 14), rel=1e-12)
    assert atr(bars[-141:], 14) == atr(bars, 14)
    assert atr(bars[-140:], 14) is None
    assert atr(ramp(141), 14) == pytest.approx(20.0)
    assert atr(ramp(101), 10) == pytest.approx(20.0) and atr(ramp(100), 10) is None
    assert atr(deque(bars, maxlen=200), 14) == atr(bars, 14)  # a bounded tail straight from a BarSeries
    forming = mk(bars[-1].t + HOUR, bars[-1].c, bars[-1].c * 1.5, bars[-1].c * 0.5, bars[-1].c, closed=False)
    assert atr(bars + [forming], 14) == atr(bars, 14)          # a forming bar is not history yet


def test_adx_uses_exactly_11n_plus_1_bars():
    bars = walk(400, seed=3)
    assert adx(bars, 14) == pytest.approx(ref_adx(bars, 14), rel=1e-12)
    assert adx(bars[-155:], 14) == adx(bars, 14)
    assert adx(bars[-154:], 14) is None
    assert adx(ramp(155), 14) == pytest.approx(100.0)          # every bar a higher high and higher low
    assert adx(ramp(155, step=-1.0), 14) == pytest.approx(100.0)
    flat = [mk(T0 + i * HOUR, 100, 101, 99, 100) for i in range(155)]
    assert adx(flat, 14) == 0.0                                # no directional movement at all


# --- trend state and structure ------------------------------------------------------------------

def test_trend_state_needs_5_slow_plus_5_bars():
    assert trend_state(ramp(254), "1h") == TrendState("1h", 0, 0.0, INSUFFICIENT)
    assert not trend_state(ramp(254), "1h").known
    st = trend_state(ramp(255), "1h")
    assert st.known and st.tf == "1h" and st.direction == 1


def test_trend_state_on_weekly_bars_needs_105_bars_with_ema_10_20():
    st = trend_state(ramp(105), "1w", 10, 20)
    assert (st.tf, st.direction, st.note) == ("1w", 1, "")
    assert st.strength == pytest.approx(5.0 / (2 * 20.0), rel=1e-9)   # |EMA10 - EMA20| = 5, ATR(10) = 20
    assert trend_state(ramp(104), "1w", 10, 20) == TrendState("1w", 0, 0.0, INSUFFICIENT)


def test_trend_state_direction_and_strength():
    up = trend_state(ramp(300), "4h")
    assert up.direction == 1
    assert up.strength == pytest.approx(15.0 / (2 * 20.0), rel=1e-9)  # EMA20 - EMA50 = 15, ATR(14) = 20
    down = trend_state(ramp(300, step=-1.0, start=2000.0), "4h")
    assert (down.direction, down.strength) == (-1, pytest.approx(0.375, rel=1e-9))
    tight = trend_state(ramp(300, half_range=0.5), "4h")       # the gap between the averages dwarfs ATR
    assert (tight.direction, tight.strength) == (1, 1.0)
    flat = trend_state([mk(T0 + i * HOUR, 100, 101, 99, 100) for i in range(300)], "4h")
    assert (flat.direction, flat.strength, flat.known) == (0, 0.0, True)


def widening(n: int, step: float = 1.0, start: float = 1000.0) -> list[Bar]:
    """A steady uptrend whose high-low range widens bar by bar, so ATR depends on its period."""
    return [mk(T0 + i * HOUR, start + step * i, start + step * i + 5 + 0.05 * i,
               start + step * i - 5 - 0.05 * i, start + step * i) for i in range(n)]


def test_trend_strength_uses_atr_of_min_14_and_half_the_slow_period():
    bars = widening(300)
    assert trend_state(bars, "1h").strength == pytest.approx(15.0 / (2 * ref_atr(bars, 14)), rel=1e-9)
    weekly = widening(105)
    assert trend_state(weekly, "1w", 10, 20).strength == pytest.approx(5.0 / (2 * ref_atr(weekly, 10)), rel=1e-9)


def closes_to_bars(closes) -> list[Bar]:
    return [mk(T0 + i * HOUR, c, c + 10, c - 10, c) for i, c in enumerate(closes)]


def test_no_trend_while_the_fast_average_is_falling():
    closes = [1000.0 + i for i in range(290)]
    top = closes[-1]
    closes += [top - 20.0] * 4 + [top]
    ef, ef5, es = ema_last(closes, 20), ema_last(closes[:-5], 20), ema_last(closes, 50)
    assert closes[-1] > ef > es and ef < ef5                 # the case this test is about
    assert trend_state(closes_to_bars(closes), "1h").direction == 0
    assert structure(closes_to_bars(closes)) == 1
    mirror = [3000.0 - c for c in closes]                     # the same picture upside down
    assert trend_state(closes_to_bars(mirror), "1h").direction == 0
    assert structure(closes_to_bars(mirror)) == -1


def test_no_structure_while_the_slow_average_is_falling():
    closes = [1000.0 + i for i in range(295)]
    closes += [closes[-1] - 40.0] * 5
    ef, es, es5 = ema_last(closes, 20), ema_last(closes, 50), ema_last(closes[:-5], 50)
    assert ef > es and es < es5                              # the case this test is about
    assert structure(closes_to_bars(closes)) == 0
    assert trend_state(closes_to_bars(closes), "1h").direction == 0
    mirror = [3000.0 - c for c in closes]
    assert structure(closes_to_bars(mirror)) == 0
    assert structure(closes_to_bars(mirror[:-5])) == -1      # before the bounce it was a downtrend


def test_a_pullback_below_the_fast_average_drops_the_trend_but_keeps_the_structure():
    bars = ramp(299)
    prev = bars[-1].c
    bars.append(mk(bars[-1].t + HOUR, prev, prev + 2, prev - 26, prev - 23))   # closes under EMA20
    st = trend_state(bars, "15m")
    assert (st.direction, st.strength, st.known) == (0, 0.0, True)
    assert structure(bars) == 1


def test_structure():
    assert structure(ramp(255)) == 1
    assert structure(ramp(255, step=-1.0, start=2000.0)) == -1
    assert structure([mk(T0 + i * HOUR, 100, 101, 99, 100) for i in range(255)]) == 0
    assert structure(ramp(254)) is None
    assert structure(ramp(105), 10, 20) == 1 and structure(ramp(104), 10, 20) is None


def test_an_unreadable_close_makes_the_trend_unknown_not_flat():
    bars = ramp(300)
    bars[-3] = mk(bars[-3].t, bars[-3].o, bars[-3].h, bars[-3].l, math.nan)
    assert trend_state(bars, "1h") == TrendState("1h", 0, 0.0, INSUFFICIENT)
    assert structure(bars) is None


def test_fixed_windows_give_the_same_value_from_300_and_from_3000_bars():
    bars = walk(3000, seed=9)
    closes = [b.c for b in bars]
    tail = bars[-300:]
    assert ema_last(closes[-300:], 20) == ema_last(closes, 20)
    assert ema_last(closes[-300:], 50) == ema_last(closes, 50)
    assert atr(tail, 14) == atr(bars, 14) is not None
    assert adx(tail, 14) == adx(bars, 14) is not None
    assert trend_state(tail, "1h") == trend_state(bars, "1h")
    assert trend_state(tail, "1h").known
    assert trend_state(tail[-105:], "1w", 10, 20) == trend_state(bars, "1w", 10, 20)
    assert structure(tail) == structure(bars)


# --- VWAP ---------------------------------------------------------------------------------------

def test_vwap_weights_the_typical_price_by_volume():
    assert vwap([mk(T0, 10, 12, 8, 10, v=1.0), mk(T0 + 60, 20, 22, 18, 20, v=3.0)]) == pytest.approx(17.5)
    assert vwap([]) is None
    assert vwap([mk(T0, 10, 12, 8, 10, v=0.0)]) is None


def minutes(start: int, offsets, px=lambda m: 100.0, v=1.0) -> list[Bar]:
    return [mk(start + 60 * m, px(m), px(m) + 1, px(m) - 1, px(m), v) for m in offsets]


def test_rolling_vwap_needs_1430_of_the_last_1440_minutes():
    px = lambda m: 100.0 + (m % 7)                                    # noqa: E731
    gaps10 = set(range(100, 1000, 100))                               # nine missing minutes ...
    keep = [m for m in range(1440) if m not in gaps10 and m != 1200]  # ... and a tenth
    bars = minutes(T0, keep, px)
    assert len(bars) == 1430
    assert rolling_vwap(bars) == pytest.approx(vwap(bars))
    old = [mk(T0 - 60, 9e5, 9e5 + 1, 9e5 - 1, 9e5, v=1e6)]            # opened before the window
    assert rolling_vwap(old + bars) == pytest.approx(vwap(bars))
    assert rolling_vwap(bars[1:]) is None                             # 1429 bars
    assert rolling_vwap(bars[:-1]) is None                            # the window moves with the last bar


def test_rolling_vwap_small_windows_and_no_volume():
    bars = minutes(T0, range(13), px=lambda m: float(m + 10))
    assert rolling_vwap(bars, n=10, tolerance=0) == pytest.approx(vwap(bars[3:]))
    assert rolling_vwap(bars + bars[-1:], n=10, tolerance=0) == pytest.approx(vwap(bars[3:]))   # counted once
    assert rolling_vwap(minutes(T0, range(10), v=0.0), n=10, tolerance=0) is None
    assert rolling_vwap([], n=10) is None


def test_session_vwap_starts_at_00_utc_and_waits_for_min_minutes():
    day = T0 + DAY
    yesterday = minutes(day - HOUR, range(60), px=lambda m: 50.0)
    today = minutes(day, range(240), px=lambda m: 100.0)
    bars = yesterday + today
    assert session_vwap(bars, day + 240 * MIN) == pytest.approx(100.0)
    assert session_vwap(bars, day + 240 * MIN - 1) is None
    assert session_vwap(bars, day + 30 * MIN, min_minutes=10) == pytest.approx(100.0)
    assert session_vwap(yesterday, day + 300 * MIN) is None           # nothing traded today yet


# --- swings -------------------------------------------------------------------------------------

def swings_input(highs, lows, closed_last=True):
    out = [mk(T0 + i * HOUR, (h + l) / 2, h, l, (h + l) / 2) for i, (h, l) in enumerate(zip(highs, lows))]
    if not closed_last:
        out[-1] = mk(out[-1].t, out[-1].o, out[-1].h, out[-1].l, out[-1].c, closed=False)
    return out


def test_swing_points_find_strict_confirmed_pivots():
    highs = [11, 12, 15, 12, 11, 13, 14, 13, 12]
    lows = [5, 4, 1, 4, 5, 3, 2, 3, 4]
    hs, ls = swing_points(swings_input(highs, lows))
    assert hs == [(2, 15.0), (6, 14.0)] and ls == [(2, 1.0), (6, 2.0)]
    hs, _ = swing_points(swings_input([20, 21] + highs, [0, 0] + lows))   # indexes follow the input list
    assert hs == [(4, 15.0), (8, 14.0)]
    hs, ls = swing_points(swings_input([11, 12, 15, 15, 12, 11], [5, 4, 1, 1, 4, 5]))
    assert hs == [] and ls == []                                          # equal neighbours: no pivot
    assert swing_points(swings_input([11, 12, 15, 12], [5, 4, 1, 4])) == ([], [])   # not confirmed yet
    assert swing_points(swings_input([11, 15, 12], [5, 1, 4]), left=1, right=1) == ([(1, 15.0)], [(1, 1.0)])


def test_a_forming_bar_never_confirms_a_swing():
    highs, lows = [11, 12, 15, 12, 11], [5, 4, 1, 4, 5]
    assert swing_points(swings_input(highs, lows)) == ([(2, 15.0)], [(2, 1.0)])
    assert swing_points(swings_input(highs, lows, closed_last=False)) == ([], [])


# --- taker flow ---------------------------------------------------------------------------------

def flow(deltas, v=10.0, lows=None, highs=None) -> list[Bar]:
    """Bars with volume v whose taker delta (2 * buy_v - v) is each value of deltas."""
    out = []
    for i, d in enumerate(deltas):
        l = 100.0 if lows is None else lows[i]
        h = l + 2.0 if highs is None else highs[i]
        out.append(mk(T0 + i * MIN, l + 1, h, l, l + 1, v, (v + d) / 2))
    return out


def test_buy_ratio():
    bars = [mk(T0, 1, 2, 0.5, 1, v=10.0, buy_v=6.0), mk(T0 + 60, 1, 2, 0.5, 1, v=30.0, buy_v=12.0)]
    assert buy_ratio(bars) == pytest.approx(0.45)
    assert buy_ratio(bars + [mk(T0 + 120, 1, 2, 0.5, 1, v=5.0, buy_v=None)]) is None
    assert buy_ratio([mk(T0, 1, 2, 0.5, 1, v=0.0, buy_v=0.0)]) is None
    assert buy_ratio([]) is None
    assert buy_ratio([mk(T0, 1, 2, 0.5, 1, v=10.0, buy_v=0.0)]) == 0.0   # a known zero, not unknown


def test_cvd_slope_is_the_least_squares_slope_over_mean_volume():
    assert cvd_slope(flow([4, 4, 4, 4])) == pytest.approx(0.4)
    assert cvd_slope(flow([-6, -6, -6])) == pytest.approx(-0.6)
    deltas = [3, -1, 4, 1, -5, 9, -2, 6]
    bars = flow(deltas)
    cum = [sum(deltas[:i + 1]) for i in range(len(deltas))]
    want = statistics.linear_regression(range(len(cum)), cum).slope / 10.0
    assert cvd_slope(bars) == pytest.approx(want)
    assert cvd_slope(flow([4])) is None
    assert cvd_slope(bars + [mk(T0 + 900, 1, 2, 0.5, 1, v=5.0, buy_v=None)]) is None
    assert cvd_slope(flow([0, 0], v=0.0)) is None


def test_cvd_divergence_long_and_short():
    lows = [100.0, 99.0, 98.0, 98.5]
    # cumulative delta -5, -10, -7, -6: price made a lower low, delta a higher low
    assert cvd_divergence(flow([-5, -5, 3, 1], lows=lows), "long", n=4) is True
    # cumulative delta -5, -10, -15, -14: both made lower lows
    assert cvd_divergence(flow([-5, -5, -5, 1], lows=lows), "long", n=4) is False
    highs = [100.0, 101.0, 102.0, 101.5]
    lows_s = [h - 2 for h in highs]
    # cumulative delta 5, 10, 7, 6: price made a higher high, delta a lower high
    assert cvd_divergence(flow([5, 5, -3, -1], lows=lows_s, highs=highs), "short", n=4) is True
    assert cvd_divergence(flow([5, 5, 5, -1], lows=lows_s, highs=highs), "short", n=4) is False
    assert cvd_divergence(flow([-5, -5, 3, 1], lows=lows), "short", n=4) is False
    window = flow([-5, -5, 3, 1], lows=lows)
    assert cvd_divergence(window[:3], "long", n=4) is None                 # too few bars
    window[1] = mk(window[1].t, 100, 101, 99, 100, v=10.0, buy_v=None)
    assert cvd_divergence(window, "long", n=4) is None
    with pytest.raises(ValueError):
        cvd_divergence(window, "sideways", n=4)


def test_cvd_divergence_looks_only_at_the_last_n_bars():
    lows = [90.0, 100.0, 99.0, 98.0, 98.5]                     # the 90 low is older than the window
    assert cvd_divergence(flow([-10, -5, -5, 3, 1], lows=lows), "long", n=4) is True


# --- bar shape, book, efficiency, channel -------------------------------------------------------

def test_wick_profile():
    assert wick_profile(mk(T0, 10, 15, 9, 12)) == pytest.approx({"upper": 0.5, "lower": 1 / 6, "body": 1 / 3})
    assert wick_profile(mk(T0, 12, 15, 9, 10)) == pytest.approx({"upper": 0.5, "lower": 1 / 6, "body": 1 / 3})
    assert wick_profile(mk(T0, 10, 10, 10, 10)) == {"upper": 0.0, "lower": 0.0, "body": 0.0}


def test_book_imbalance_counts_sizes_near_the_mid():
    book = BookSnapshot("BTC", T0, "binance",
                        bids=[(99.9, 5.0), (99.6, 3.0), (99.0, 100.0)],
                        asks=[(100.1, 2.0), (100.4, 2.0), (101.0, 50.0)])
    assert book_imbalance(book) == pytest.approx((8 - 4) / 12)
    assert book_imbalance(book, within=0.02) == pytest.approx((108 - 54) / 162)
    one_sided = BookSnapshot("BTC", T0, "binance", bids=[(99.9, 5.0)], asks=[(100.1, 0.0), (103.0, 9.0)])
    assert book_imbalance(one_sided) == pytest.approx(1.0)
    assert book_imbalance(BookSnapshot("BTC", T0, "binance", bids=[(99.9, 5.0)], asks=[])) is None
    assert book_imbalance(None) is None
    empty = BookSnapshot("BTC", T0, "binance", bids=[(99.9, 0.0)], asks=[(100.1, 0.0)])
    assert book_imbalance(empty) is None
    garbage = BookSnapshot("BTC", T0, "binance", bids=[(-10.0, 5.0), (99.0, 5.0)], asks=[(5.0, 3.0)])
    assert book_imbalance(garbage) is None                    # no usable mid, no imbalance


def test_efficiency_ratio():
    assert efficiency_ratio([1.0, 2.0, 1.0, 2.0, 3.0], 4) == pytest.approx(0.5)
    assert efficiency_ratio([5.0, 1.0, 2.0, 3.0, 4.0], 3) == pytest.approx(1.0)   # only the last n moves
    assert efficiency_ratio([2.0, 2.0, 2.0], 2) == 0.0
    assert efficiency_ratio([1.0, 2.0], 2) is None
    assert efficiency_ratio([1.0, math.nan, 2.0], 2) is None


def test_donchian():
    bars = [mk(T0 + i * MIN, 10, h, l, 10) for i, (h, l) in enumerate([(15, 5), (12, 9), (11, 8), (13, 9.5)])]
    assert donchian(bars, 3) == (13.0, 8.0)
    assert donchian(bars, 4) == (15.0, 5.0)
    assert donchian(bars, 5) is None


def test_rolling_volume_needs_three_consecutive_5m_bars():
    t = T0 + 3600
    five = [mk(t + k * 300, 10, 11, 9, 10, v=float(k + 1)) for k in range(4)]
    assert rolling_volume(five) == (t + 1200, 9.0)
    assert rolling_volume(five[:3]) == (t + 900, 6.0)
    assert isinstance(rolling_volume(five)[0], int)
    assert rolling_volume(five[:2]) is None
    assert rolling_volume([five[0], five[1], five[3]]) is None            # 5 minutes missing
    broken = five[:2] + [mk(t + 600, 10, 11, 9, 10, v=math.nan)]
    assert rolling_volume(broken) is None


# --- VolumeBaseline -----------------------------------------------------------------------------

def test_volume_baseline_rejects_bad_settings():
    with pytest.raises(ValueError):
        VolumeBaseline("Not/AZone")
    with pytest.raises(ValueError):
        VolumeBaseline(LA, weekday_samples=4, min_samples=5)
    with pytest.raises(ValueError):
        VolumeBaseline(LA, weekend_samples=0)


def weekday_ends(local_hhmm: str, days) -> list[int]:
    """UTC end times of a slot on January 2025 days (PST, UTC-8)."""
    hh, mm = map(int, local_hhmm.split(":"))
    return [utc(f"2025-01-{d:02d}T00:00") + (hh + 8) * HOUR + mm * MIN for d in days]


def test_robust_z_against_earlier_days_of_the_same_slot():
    base = VolumeBaseline(LA)
    ends = weekday_ends("09:30", [6, 7, 8, 9, 10])             # Monday .. Friday
    for end, vol in zip(ends, [10.0, 12.0, 14.0, 16.0, 18.0]):
        base.add(end, vol)
    monday = weekday_ends("09:30", [13])[0]
    assert base.samples(monday) == 5
    want = (20.0 - 14.0) / (1.4826 * 2.0)                      # median 14, MAD 2
    assert base.z(monday, 20.0) == pytest.approx(want)
    base.add(monday, 20.0)                                     # its own sample never scores it
    assert base.samples(monday) == 5
    assert base.z(monday, 20.0) == pytest.approx(want)
    assert base.samples(monday + 300) == 0                     # another slot
    assert base.z(monday + 300, 20.0) is None


def test_z_falls_back_to_mean_and_sample_stdev_when_mad_is_zero():
    base = VolumeBaseline(LA)
    for end, vol in zip(weekday_ends("12:00", [6, 7, 8, 9, 10]), [10.0, 10.0, 10.0, 10.0, 20.0]):
        base.add(end, vol)
    q = weekday_ends("12:00", [13])[0]
    assert base.z(q, 15.0) == pytest.approx((15.0 - 12.0) / statistics.stdev([10, 10, 10, 10, 20]))
    flat = VolumeBaseline(LA)
    for end in weekday_ends("12:00", [6, 7, 8, 9, 10]):
        flat.add(end, 10.0)
    assert flat.z(q, 15.0) is None                             # no spread at all


def test_z_needs_min_samples_and_ignores_bad_volumes():
    base = VolumeBaseline(LA)
    ends = weekday_ends("16:00", [6, 7, 8, 9])
    for end, vol in zip(ends, [10.0, 12.0, 14.0, 16.0]):
        base.add(end, vol)
    q = weekday_ends("16:00", [13])[0]
    assert base.samples(q) == 4 and base.z(q, 20.0) is None
    friday = weekday_ends("16:00", [10])[0]
    for bad in (math.nan, math.inf, -1.0):
        base.add(friday, bad)
    assert base.samples(q) == 4
    base.add(friday, 18.0)
    assert base.samples(q) == 5 and base.z(q, 20.0) is not None
    assert base.z(q, math.nan) is None and base.z(q, -5.0) is None
    base.add(ends[0], 99.0)                                    # out of time order: ignored
    assert base.samples(q) == 5


def test_todays_sample_never_takes_an_earlier_days_place():
    # the engine adds today's sample when the 5m bar closes, before the decision reads the baseline:
    # z must still see weekday_samples earlier days, and min_samples counts earlier days only
    base = VolumeBaseline(LA, weekday_samples=5, weekend_samples=5, min_samples=5)
    for end, vol in zip(weekday_ends("09:30", [6, 7, 8, 9, 10]), [10.0, 12.0, 14.0, 16.0, 18.0]):
        base.add(end, vol)
    monday = weekday_ends("09:30", [13])[0]
    base.add(monday, 50.0)
    assert base.samples(monday) == 5
    assert base.z(monday, 20.0) == pytest.approx((20.0 - 14.0) / (1.4826 * 2.0))     # Jan 6 .. Jan 10
    tuesday = weekday_ends("09:30", [14])[0]
    assert base.samples(tuesday) == 5                          # still five: Jan 6 has dropped out
    assert base.z(tuesday, 20.0) == pytest.approx((20.0 - 16.0) / (1.4826 * 2.0))    # Jan 7 .. Jan 13
    weekend = VolumeBaseline(LA, weekday_samples=6, weekend_samples=4, min_samples=4)
    for d, vol in zip([4, 5, 11, 12], [10.0, 12.0, 14.0, 16.0]):                       # Sat, Sun, Sat, Sun
        weekend.add(weekday_ends("12:00", [d])[0], vol)
    saturday = weekday_ends("12:00", [18])[0]
    weekend.add(saturday, 99.0)
    assert weekend.samples(saturday) == 4 and weekend.z(saturday, 13.0) is not None


def test_each_slot_keeps_a_bounded_number_of_samples():
    base = VolumeBaseline(LA, weekday_samples=10, weekend_samples=8)
    days = [d for d in range(1, 32) if datetime(2025, 1, d).weekday() < 5][:12]    # twelve weekdays
    for k, end in enumerate(weekday_ends("10:00", days)):
        base.add(end, 10.0 + k)
    assert base.samples(utc("2025-02-03T18:00")) == 10        # a later Monday, 10:00 PST


def test_the_weekend_is_decided_by_the_local_date_one_second_before_the_end():
    base = VolumeBaseline(LA, weekday_samples=10, weekend_samples=8, min_samples=1)
    sat_midnight = utc("2025-01-11T08:00")    # Saturday 00:00 PST: the 5 minutes before it were Friday
    sun_midnight = utc("2025-01-12T08:00")    # Sunday 00:00 PST: a weekend sample
    mon_midnight = utc("2025-01-13T08:00")    # Monday 00:00 PST: the 5 minutes before it were Sunday
    for end in (sat_midnight, sun_midnight, mon_midnight):
        base.add(end, 10.0)
    assert base.samples(utc("2025-01-14T08:00")) == 1         # Tuesday 00:00: weekday slot 00:00
    assert base.samples(utc("2025-01-18T08:00")) == 1         # Saturday 00:00 is still weekday
    assert base.samples(utc("2025-01-19T08:00")) == 2         # Sunday 00:00: weekend
    assert base.samples(utc("2025-01-20T08:00")) == 2         # Monday 00:00: weekend
    assert base.samples(utc("2025-01-18T08:05")) == 0         # Saturday 00:05: a weekend slot, none yet


def fill(base: VolumeBaseline, start: int, end: int, vol=10.0) -> None:
    for ts in range(start, end + 1, 300):
        base.add(ts, vol)


@pytest.mark.parametrize("day", ["2025-03-09", "2026-03-08"])
def test_spring_forward_slots_are_simply_missing(day):
    base = VolumeBaseline(LA, min_samples=1)
    d0 = utc(f"{day}T00:00")
    fill(base, d0 + 8 * HOUR, d0 + 11 * HOUR)    # 00:00 PST .. 01:55 PST, then 03:00 PDT .. 04:00 PDT
    week = d0 + 7 * DAY                          # the next Sunday, on PDT (UTC-7)
    assert base.samples(week + 9 * HOUR + 30 * MIN) == 0      # 02:30: that slot did not exist
    assert base.samples(week + 10 * HOUR + 30 * MIN) == 1     # 03:30
    assert base.samples(week + 8 * HOUR + 30 * MIN) == 1      # 01:30
    assert base.samples(week + 7 * HOUR) == 1                 # 00:00 (it was 00:00 PST on the day itself)


@pytest.mark.parametrize("day", ["2025-11-02", "2026-11-01"])
def test_fall_back_keeps_only_the_first_occurrence_of_the_repeated_hour(day):
    base = VolumeBaseline(LA, min_samples=1)
    d0 = utc(f"{day}T00:00")
    fill(base, d0 + 7 * HOUR, d0 + 9 * HOUR - 300, vol=10.0)     # 00:00 .. 01:55 PDT (first pass)
    fill(base, d0 + 9 * HOUR, d0 + 10 * HOUR - 300, vol=1e6)     # 01:00 .. 01:55 PST (the repeat)
    fill(base, d0 + 10 * HOUR, d0 + 11 * HOUR, vol=10.0)         # 02:00 .. 03:00 PST
    week = d0 + 7 * DAY                                          # the next Sunday, on PST (UTC-8)
    assert base.samples(week + 9 * HOUR + 5 * MIN) == 1          # 01:05: one sample, not two
    assert base.z(week + 9 * HOUR + 5 * MIN, 10.0) is None       # a single 10.0: no spread, so no score
    assert base.samples(week + 10 * HOUR + 30 * MIN) == 1        # 02:30
    assert base.samples(week + 8 * HOUR + 30 * MIN) == 1         # 00:30
    assert base.samples(d0 + 9 * HOUR + 5 * MIN) == 0            # the repeat itself scores against earlier days only


def test_the_dst_days_are_weekend_days():
    for day in ("2025-03-09", "2025-11-02", "2026-03-08", "2026-11-01"):
        assert datetime.fromisoformat(day).weekday() == 6


# --- numbers no float can hold ------------------------------------------------------------------

HUGE = 10 ** 400                    # a whole number from JSON that no float can hold


@pytest.mark.parametrize("bad", [HUGE, -HUGE], ids=["huge", "minus huge"])
def test_a_number_too_big_for_a_float_counts_as_unusable_like_nan(bad):
    # it used to raise OverflowError inside the checks that should have rejected it
    def changed(bars, **parts):
        b = bars[-1]
        bars[-1] = mk(b.t, parts.get("o", b.o), parts.get("h", b.h), b.l, parts.get("c", b.c),
                      parts.get("v", b.v), parts.get("buy_v", b.buy_v))
        return bars

    def fives(x):
        return [mk(T0 + i * 300, 100.0, 101.0, 99.0, 100.0, x if i == 2 else 5.0) for i in range(3)]

    def book(x):
        return BookSnapshot("BTC", T0, "binance", bids=[(x, 1.0), (99.9, 2.0)], asks=[(100.1, 1.0)])

    cases = {
        "atr": lambda x: atr(changed(ramp(300), h=x)),
        "adx": lambda x: adx(changed(ramp(300), h=x)),
        "trend_state": lambda x: trend_state(changed(ramp(300), c=x), "1h"),
        "structure": lambda x: structure(changed(ramp(300), c=x)),
        "swing_points": lambda x: swing_points(changed(ramp(12), h=x)[:-2] + ramp(2)),
        "donchian": lambda x: donchian(changed(ramp(30), h=x), 20),
        "efficiency_ratio": lambda x: efficiency_ratio([b.c for b in changed(ramp(30), c=x)], 10),
        "ema_last": lambda x: ema_last([b.c for b in changed(ramp(120), c=x)], 20),
        "vwap": lambda x: vwap(changed(ramp(30), v=x)),
        "buy_ratio": lambda x: buy_ratio(changed(ramp(30), buy_v=x)),
        "cvd_slope": lambda x: cvd_slope(changed(ramp(30), v=x, buy_v=x)),
        "cvd_divergence": lambda x: cvd_divergence(changed(ramp(30), buy_v=x), "long"),
        "wick_profile": lambda x: wick_profile(changed(ramp(2), o=x)[-1]),
        "rolling_volume": lambda x: rolling_volume(fives(x)),
        "book_imbalance": lambda x: book_imbalance(book(x)),
    }
    for name, f in cases.items():
        assert f(bad) == f(math.nan), name
    base = VolumeBaseline(LA, min_samples=1)
    base.add(T0 + 900, bad)
    assert base.samples(T0 + 900 + DAY) == 0
    base.add(T0 + 900, 10.0)
    assert base.z(T0 + 900 + DAY, bad) is None and base.z(T0 + 900 + 7 * DAY, 10.0) is None
