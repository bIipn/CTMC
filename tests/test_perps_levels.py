"""levels.py: unmitigated pivots, the prior day and week, period opens, the Asia range, the breakout
and target level lists and tick rounding (docs/PERPS_SPEC.md 6.4).

Every bar is written by hand around Wednesday 2025-01-15 (UTC), so each expected level can be read
off the setup. A small fake stands in for the BarStore (its two reads), and one test checks that a
real, seeded BarStore gives the same levels. Nothing here touches the network, the clock or the disk.
"""
from __future__ import annotations

import copy
import dataclasses
import math
from collections import deque
from types import SimpleNamespace

import pytest

from ctmc.perps.bars import BarStore, tf_end
from ctmc.perps.config import PERPS_DEFAULTS
from ctmc.perps.levels import (Level, asia_range, breakout_levels, period_open, prior_day, prior_week,
                               round_tick, target_levels, unmitigated_pivots)
from ctmc.perps.models import Bar

M5, M15, H, H4, D = 300, 900, 3600, 14400, 86400
JAN1 = 1735689600            # 2025-01-01 00:00 UTC, a Wednesday
DEC30 = 1735516800           # 2024-12-30 00:00 UTC, a Monday
PREV_MON = 1736121600        # 2025-01-06 00:00 UTC, a Monday
MON = 1736726400             # 2025-01-13 00:00 UTC, a Monday
WED = 1736899200             # 2025-01-15 00:00 UTC, a Wednesday
FEB1 = 1738368000            # 2025-02-01 00:00 UTC, a Saturday
SEP1 = 1756684800            # 2025-09-01 00:00 UTC, a Monday
NOW = WED + 10 * H           # a 5m decision: the trigger bar b is [09:55, 10:00)
SCFG = copy.deepcopy(PERPS_DEFAULTS["strategy"])

SPEC_KINDS = ("donchian", "prior_day_high", "prior_day_low", "asia_high", "asia_low", "pivot_1h",
              "pivot_4h", "prior_week_high", "prior_week_low", "week_open", "month_open",
              "swing_15m_low", "swing_15m_high", "recent_high", "recent_low")


def mk(t, o=100.0, h=100.5, l=99.5, c=100.0, closed=True) -> Bar:
    return Bar(int(t), o, h, l, c, 1.0, None, None, closed, "")


def flat(start, n, step) -> list[Bar]:
    """n quiet bars (100 +- 0.5), step seconds apart: no pivots and no extremes of their own."""
    return [mk(start + i * step) for i in range(n)]


def edit(bars, i, **changes) -> None:
    bars[i] = dataclasses.replace(bars[i], **changes)


def rows(pairs, field="h") -> list[Bar]:
    """Hourly bars from (extreme, close) pairs: field "h" sets the highs, "l" the lows."""
    out = []
    for i, (x, c) in enumerate(pairs):
        if field == "h":
            out.append(mk(WED + i * H, o=c, h=x, l=min(x, c) - 1.0, c=c))
        else:
            out.append(mk(WED + i * H, o=c, h=max(x, c) + 1.0, l=x, c=c))
    return out


def kinds_px(levels) -> list[tuple[float, str]]:
    return [(lv.px, lv.kind) for lv in levels]


def _closes_by(b, tf: str, until) -> bool:
    try:
        return tf_end(b.t, tf) <= until
    except (TypeError, ValueError, OverflowError):     # a bar no real store would hold
        return False


class FakeStore:
    """Stands in for BarStore: closed(symbol, tf, n, until=) and series(symbol, tf).current. It logs
    every read, so a test can check that only bounded tails are asked for (rule 8), each cut at a time
    (`until`, as the real store does: the bars closed by then, and the tail of those)."""

    def __init__(self, data, forming=None, symbol="BTC"):
        self.data = {tf: list(bars) for tf, bars in data.items()}
        self.forming = dict(forming or {})
        self.symbol = symbol
        self.reads: list[tuple[str, int | None]] = []
        self.untils: list[float | None] = []

    def _check(self, symbol):
        if symbol != self.symbol:
            raise KeyError(f"unknown symbol {symbol!r}")

    def closed(self, symbol, tf, n=None, *, until=None):
        self._check(symbol)
        self.reads.append((tf, n))
        self.untils.append(until)
        bars = self.data.get(tf, [])
        if until is not None:
            bars = [b for b in bars if _closes_by(b, tf, until)]
        if n is None:
            return list(bars)
        return list(bars[-n:]) if n > 0 else []

    def series(self, symbol, tf):
        self._check(symbol)
        return SimpleNamespace(current=self.forming.get(tf), closed=deque(self.data.get(tf, [])))


def scenario(last_1h_close: float = 100.0) -> dict[str, list[Bar]]:
    """Every timeframe closed by NOW (10:00 UTC on the Wednesday), with known levels:

    5m   the 4 hours before b ([05:55, 09:55)): high 109.5 (on p), low 90.5; 05:50 (outside) 125 / 75;
         b = [09:55, 10:00) closes at 112 with a high of 113 (never part of a level)
    15m  Asia today 108 / 92; 09:00 today 109; yesterday 130 / 70
    1h   pivot highs 105 (mitigated by closes of 106), 111, 103; pivot lows 95 (mitigated by closes of
         94), 89, 97; the last 24 bars: high 106, low 94.5 (equal pairs, so no pivots)
    4h   pivot highs 115 (mitigated), 120; pivot lows 85 (mitigated), 80
    1d   Jan 1 opens 96, Monday Jan 13 opens 98 (high 104), Tuesday Jan 14 is 110 / 90
    1w   the week of Jan 6 is 118 / 86
    """
    m5 = flat(WED + 5 * H, 60, M5)
    edit(m5, 10, h=125.0, l=75.0)
    edit(m5, 30, l=90.5)
    edit(m5, 58, h=109.5)
    edit(m5, 59, o=100.0, h=113.0, l=99.0, c=112.0)
    m15 = flat(WED - D, 96, M15) + flat(WED, 40, M15)
    edit(m15, 50, h=130.0, l=70.0)
    edit(m15, 96 + 10, h=108.0)
    edit(m15, 96 + 20, l=92.0)
    edit(m15, 96 + 36, h=109.0)
    h1 = flat(NOW - 200 * H, 200, H)
    edit(h1, 60, h=105.0)
    for i in (80, 81):
        edit(h1, i, h=107.0, c=106.0)
    edit(h1, 150, h=111.0)
    edit(h1, 170, h=103.0)
    edit(h1, 65, l=95.0)
    for i in (85, 86):
        edit(h1, i, l=93.0, c=94.0)
    edit(h1, 155, l=89.0)
    edit(h1, 175, l=97.0)
    for i in (185, 186):
        edit(h1, i, l=94.5)
    for i in (190, 191):
        edit(h1, i, h=106.0)
    if last_1h_close != 100.0:
        edit(h1, 199, h=last_1h_close + 1.0, c=last_1h_close)
    h4 = flat(WED + 4 * H - 99 * H4, 100, H4)
    edit(h4, 30, h=115.0)
    for i in (40, 41):
        edit(h4, i, h=117.0, c=116.0)
    edit(h4, 50, h=120.0)
    edit(h4, 35, l=85.0)
    for i in (45, 46):
        edit(h4, i, l=83.5, c=84.0)
    edit(h4, 55, l=80.0)
    d1 = flat(JAN1, 14, D)
    edit(d1, 0, o=96.0, l=95.5)
    edit(d1, 12, o=98.0, h=104.0, l=97.5)
    edit(d1, 13, h=110.0, l=90.0)
    w1 = [mk(DEC30), mk(PREV_MON, h=118.0, l=86.0)]
    return {"5m": m5, "15m": m15, "1h": h1, "4h": h4, "1d": d1, "1w": w1}


def store_of(data=None, **kw) -> FakeStore:
    return FakeStore(scenario() if data is None else data, **kw)


# --- Level ----------------------------------------------------------------------------------------

def test_level_is_a_frozen_value_with_the_spec_kinds():
    lv = Level(98450.0, "donchian")
    assert (lv.px, lv.kind) == (98450.0, "donchian")
    with pytest.raises(dataclasses.FrozenInstanceError):
        lv.px = 1.0
    assert Level(98450.0, "donchian") == lv and len({lv, Level(98450.0, "donchian")}) == 1
    for kind in SPEC_KINDS:                                    # recent_high and recent_low are new in 2.1
        assert Level(1.0, kind).kind == kind
    assert isinstance(Level(5, "week_open").px, float)


@pytest.mark.parametrize("px,kind", [(1.0, "pullback"), (1.0, ""), (1.0, "pivot_15m"), (math.nan, "donchian"),
                                     (math.inf, "donchian"), (0.0, "donchian"), (-5.0, "donchian"),
                                     (True, "donchian"), (None, "donchian"), ("100", "donchian")])
def test_level_refuses_unknown_kinds_and_unusable_prices(px, kind):
    with pytest.raises(ValueError):
        Level(px, kind)


# --- unmitigated_pivots ---------------------------------------------------------------------------

def test_pivot_high_stays_until_a_later_close_goes_above_it():
    base = [(100, 99), (101, 99), (102, 99), (110, 99), (102, 99), (101, 99), (100, 99)]
    assert unmitigated_pivots(rows(base)) == [110.0]
    # a later wick above it is not enough: only a close takes the level out
    assert unmitigated_pivots(rows(base + [(115, 105)])) == [110.0]
    # a close exactly at the pivot has not gone above it
    assert unmitigated_pivots(rows(base + [(110, 110)])) == [110.0]
    # a close above it mitigates it
    assert unmitigated_pivots(rows(base + [(112, 111)])) == []


def test_pivot_low_mirror():
    base = [(100, 101), (99, 101), (98, 101), (90, 101), (98, 101), (99, 101), (100, 101)]
    assert unmitigated_pivots(rows(base, "l"), side="low") == [90.0]
    assert unmitigated_pivots(rows(base + [(85, 95)], "l"), side="low") == [90.0]     # a wick below is not enough
    assert unmitigated_pivots(rows(base + [(90, 90)], "l"), side="low") == [90.0]     # a close at it is not below
    assert unmitigated_pivots(rows(base + [(88, 89)], "l"), side="low") == []
    assert unmitigated_pivots(rows(base, "l"), side="high") == []                     # lows are not highs


def test_pivots_come_oldest_first_and_a_close_between_them_takes_out_only_the_older():
    pairs = [(100, 99), (101, 99), (102, 99), (105, 99), (102, 99), (101, 99), (100, 99), (108, 99),
             (100, 99), (99.5, 99), (99.2, 99), (99.1, 99)]
    assert unmitigated_pivots(rows(pairs)) == [105.0, 108.0]
    pairs[7] = (108, 106)                                        # the newer pivot's own close is above 105
    assert unmitigated_pivots(rows(pairs)) == [108.0]


def test_pivots_follow_the_swing_points_rule():
    # the last `right` bars are never pivots: not confirmed yet
    assert unmitigated_pivots(rows([(100, 99)] * 6 + [(110, 99), (100, 99), (100, 99)])) == []
    # equal highs are not strictly above each other
    assert unmitigated_pivots(rows([(100, 99)] * 3 + [(110, 99), (110, 99)] + [(100, 99)] * 3)) == []
    # left / right: a pivot for 2/2 that a higher bar three to the left rules out for 3/3
    pairs = [(100, 99), (106, 99), (101, 99), (102, 99), (105, 99), (103, 99), (101, 99), (100, 99),
             (100, 99), (100, 99)]
    assert unmitigated_pivots(rows(pairs)) == []
    assert unmitigated_pivots(rows(pairs), left=2, right=2) == [105.0]


def test_a_forming_bar_neither_confirms_nor_mitigates():
    pairs = [(100, 99), (101, 99), (102, 99), (110, 99), (102, 99), (101, 99), (100, 99)]
    bars = rows(pairs) + [mk(WED + 7 * H, o=100, h=121, l=99, c=120, closed=False)]
    assert unmitigated_pivots(bars) == [110.0]
    assert unmitigated_pivots(rows(pairs[:6]) + [mk(WED + 6 * H, o=99, h=100, l=98, c=99, closed=False)]) == []


def test_pivots_with_too_few_or_no_bars():
    assert unmitigated_pivots(rows([(100, 99), (101, 99), (102, 99), (110, 99), (102, 99), (101, 99)])) == []
    assert unmitigated_pivots([]) == []
    assert unmitigated_pivots(None) == []
    assert unmitigated_pivots(deque(rows([(100, 99), (101, 99), (102, 99), (110, 99), (102, 99), (101, 99),
                                          (100, 99)]))) == [110.0]


def test_pivots_refuse_an_unknown_side_or_window():
    with pytest.raises(ValueError):
        unmitigated_pivots(rows([(100, 99)] * 8), side="long")
    for bad in ({"left": 0}, {"right": 0}, {"left": 1.5}, {"right": True}):
        with pytest.raises(ValueError):
            unmitigated_pivots(rows([(100, 99)] * 8), **bad)
    with pytest.raises(ValueError):
        unmitigated_pivots(None, left=0)


# --- prior day and prior week ---------------------------------------------------------------------

def test_prior_day_is_the_utc_day_before_nows_day():
    d1 = [mk(WED - 2 * D, h=108.0, l=92.0), mk(WED - D, h=110.0, l=90.0)]        # Jan 13, Jan 14
    assert prior_day(d1, NOW) == (110.0, 90.0)
    assert prior_day(d1, WED) == (110.0, 90.0)                  # 00:00: the day that just closed
    assert prior_day(d1, WED + D - 1) == (110.0, 90.0)
    assert prior_day(d1, WED - 1) == (108.0, 92.0)              # 23:59:59 on Jan 14: Jan 13
    assert prior_day(deque(d1), NOW) == (110.0, 90.0)


def test_prior_day_absent_is_none_never_an_older_day():
    d1 = [mk(WED - 2 * D, h=108.0, l=92.0), mk(WED - D, h=110.0, l=90.0)]
    assert prior_day(d1[:1], NOW) is None
    assert prior_day([d1[0], dataclasses.replace(d1[1], closed=False)], NOW) is None   # still forming
    assert prior_day([d1[0], dataclasses.replace(d1[1], h=math.nan)], NOW) is None     # unusable
    assert prior_day([d1[0], dataclasses.replace(d1[1], h=80.0)], NOW) is None         # high below low
    assert prior_day([], NOW) is None
    assert prior_day(None, NOW) is None
    for bad in (math.nan, math.inf, None, "NOW"):
        assert prior_day(d1, bad) is None


def test_prior_week_is_the_monday_week_before_nows_week():
    w1 = [mk(DEC30, h=120.0, l=80.0), mk(PREV_MON, h=118.0, l=86.0)]
    assert prior_week(w1, NOW) == (118.0, 86.0)
    assert prior_week(w1, MON) == (118.0, 86.0)                 # Monday 00:00: the week that just closed
    assert prior_week(w1, MON - 1) == (120.0, 80.0)             # Sunday 23:59:59: the week before
    assert prior_week(w1[:1], NOW) is None                       # absent: never an older week
    assert prior_week([w1[0], dataclasses.replace(w1[1], closed=False)], NOW) is None
    assert prior_week(None, NOW) is None
    assert prior_week(w1, math.nan) is None


# --- period opens ---------------------------------------------------------------------------------

def daily(start, n, opens=None) -> list[Bar]:
    """n daily bars; opens maps a day index to its open (the rest open at 100)."""
    out = []
    for i in range(n):
        o = (opens or {}).get(i, 100.0)
        out.append(mk(start + i * D, o=o, h=max(o, 100.0) + 1.0, l=min(o, 100.0) - 1.0, c=100.0))
    return out


def test_period_open_mid_week_and_mid_month():
    d1 = daily(DEC30, 16, {2: 96.0, 14: 98.0})                  # Jan 1 opens 96, Monday Jan 13 opens 98
    assert period_open(d1, NOW, "1w") == 98.0
    assert period_open(d1, NOW, "1M") == 96.0


def test_period_open_on_a_monday_needs_that_days_bar():
    d1 = daily(DEC30, 14)                                        # closed through Sunday Jan 12
    now = MON + 10 * H
    assert period_open(d1, now, "1w") is None                    # Monday's bar is not there yet
    forming = mk(MON, o=98.0, h=99.0, l=97.0, c=98.5, closed=False)
    assert period_open(d1 + [forming], now, "1w") == 98.0         # its open is fixed from 00:00
    assert period_open(d1 + [forming], MON, "1w") == 98.0


def test_period_open_on_the_first_of_a_month():
    d1 = daily(JAN1, 31, {26: 97.0})                              # Jan 1 .. Jan 31; Monday Jan 27 opens 97
    now = FEB1 + 10 * H                                           # Saturday Feb 1
    assert period_open(d1, now, "1M") is None
    forming = mk(FEB1, o=101.0, h=102.0, l=100.5, c=101.5, closed=False)
    assert period_open(d1 + [forming], now, "1M") == 101.0
    assert period_open(d1 + [forming], now, "1w") == 97.0         # the week began on Monday Jan 27


def test_period_open_when_the_first_is_a_monday():
    d1 = daily(SEP1 - 3 * D, 4, {3: 95.0})                        # Fri Aug 29 .. Mon Sep 1 (closed)
    assert period_open(d1, SEP1 + D + 5 * H, "1w") == 95.0
    assert period_open(d1, SEP1 + D + 5 * H, "1M") == 95.0


def test_period_open_never_substitutes_a_later_day():
    d1 = daily(WED - D, 1)                                        # only Tuesday Jan 14
    assert period_open(d1, NOW, "1w") is None
    assert period_open(d1, NOW, "1M") is None
    assert period_open(daily(MON, 2, {0: math.nan}), NOW, "1w") is None    # unusable open
    assert period_open(None, NOW, "1w") is None
    assert period_open(daily(MON, 2), math.nan, "1w") is None


@pytest.mark.parametrize("tf", ["1d", "1h", "4h", "month", "", None])
def test_period_open_takes_only_weeks_and_months(tf):
    with pytest.raises(ValueError):
        period_open(daily(MON, 2), NOW, tf)


# --- Asia range -----------------------------------------------------------------------------------

def asia_day(day0: int) -> list[Bar]:
    """Yesterday's last 4 quarters and today's 00:00-10:00 in 15m bars; Asia today is 108 / 92, the
    bars just outside it are higher and lower."""
    bars = flat(day0 - 4 * M15, 44, M15)
    edit(bars, 3, h=130.0, l=70.0)                                # 23:45 yesterday
    edit(bars, 4 + 10, h=108.0)                                   # 02:30
    edit(bars, 4 + 20, l=92.0)                                    # 05:00
    edit(bars, 4 + 31, h=107.0)                                   # 07:45, the last Asia bar
    edit(bars, 4 + 32, h=140.0, l=60.0)                           # 08:00, the first bar after Asia
    return bars


def test_asia_range_only_once_the_session_is_over():
    bars = asia_day(WED)
    assert asia_range(bars, WED + 8 * H - 1) is None
    assert asia_range(bars, WED + 8 * H) == (108.0, 92.0)
    assert asia_range(bars, NOW) == (108.0, 92.0)
    assert asia_range(bars, WED + D - 1) == (108.0, 92.0)
    assert asia_range(bars, WED + D + 9 * H) is None              # tomorrow: those bars are yesterday's


def test_asia_range_tolerates_two_missing_bars_but_not_three():
    bars = asia_day(WED)
    one = [b for b in bars if b.t != WED + 7 * M15]
    two = [b for b in one if b.t != WED + 3 * H]
    three = [b for b in two if b.t != WED + 6 * H]
    assert asia_range(one, NOW) == (108.0, 92.0)
    assert asia_range(two, NOW) == (108.0, 92.0)
    assert asia_range(three, NOW) is None                         # 29 of 32: a mostly-there session is no level


def test_asia_range_counts_each_closed_aligned_quarter_once():
    bars = asia_day(WED)
    asia = [b for b in bars if WED <= b.t < WED + 8 * H]
    short = asia[:29]
    assert asia_range(short + short[:3], NOW) is None             # duplicates do not fill holes
    forming = [dataclasses.replace(b, closed=False) if i < 3 else b for i, b in enumerate(asia)]
    assert asia_range(forming, NOW) is None
    skewed = [dataclasses.replace(b, t=b.t + 7) if i < 3 else b for i, b in enumerate(asia)]
    assert asia_range(skewed, NOW) is None
    broken = [dataclasses.replace(b, h=math.nan) if i < 3 else b for i, b in enumerate(asia)]
    assert asia_range(broken, NOW) is None
    assert asia_range(list(reversed(asia)), NOW) == (108.0, 92.0)  # order does not matter


@pytest.mark.parametrize("day0", [1741478400, 1762041600])        # 2025-03-09 and 2025-11-02: US DST days
def test_asia_range_is_utc_on_dst_days(day0):
    assert asia_range(asia_day(day0), day0 + 8 * H) == (108.0, 92.0)
    assert asia_range(asia_day(day0), day0 + 8 * H - 1) is None


def test_asia_range_with_nothing_usable():
    assert asia_range([], NOW) is None
    assert asia_range(None, NOW) is None
    assert asia_range(asia_day(WED), math.nan) is None


# --- breakout levels ------------------------------------------------------------------------------

def test_breakout_levels_long():
    levels = breakout_levels(store_of(), "BTC", NOW, "long", SCFG)
    assert all(isinstance(lv, Level) for lv in levels)
    assert kinds_px(levels) == [(103.0, "pivot_1h"), (108.0, "asia_high"), (109.5, "donchian"),
                                (110.0, "prior_day_high"), (111.0, "pivot_1h")]


def test_breakout_levels_short_mirror():
    levels = breakout_levels(store_of(), "BTC", NOW, "short", SCFG)
    assert kinds_px(levels) == [(97.0, "pivot_1h"), (92.0, "asia_low"), (90.5, "donchian"),
                                (90.0, "prior_day_low"), (89.0, "pivot_1h")]


def test_a_named_level_comes_before_the_donchian_at_the_same_price():
    # signals takes the first level in order, and only a named level earns the scoring bonus, so when
    # the donchian sits exactly on a named level the named one must win the tie
    data = scenario()
    edit(data["5m"], 58, h=110.0)                                  # p's high is now the prior day's high
    edit(data["5m"], 30, l=90.0)                                   # and the lookback low the prior day's low
    long = breakout_levels(FakeStore(data), "BTC", NOW, "long", SCFG)
    assert kinds_px(long) == [(103.0, "pivot_1h"), (108.0, "asia_high"), (110.0, "prior_day_high"),
                              (110.0, "donchian"), (111.0, "pivot_1h")]
    short = breakout_levels(FakeStore(data), "BTC", NOW, "short", SCFG)
    assert kinds_px(short) == [(97.0, "pivot_1h"), (92.0, "asia_low"), (90.0, "prior_day_low"),
                               (90.0, "donchian"), (89.0, "pivot_1h")]


def test_breakout_donchian_is_the_lookback_before_the_trigger_bar():
    data = scenario()
    edit(data["5m"], 40, h=111.5, l=88.5)                          # 08:20: inside 4 hours, outside 1 hour
    four = breakout_levels(FakeStore(data), "BTC", NOW, "long", SCFG)
    assert [lv.px for lv in four if lv.kind == "donchian"] == [111.5]
    one = breakout_levels(FakeStore(data), "BTC", NOW, "long", {**SCFG, "breakout_lookback_h": 1})
    assert [lv.px for lv in one if lv.kind == "donchian"] == [109.5]       # [08:55, 09:55): p, never b
    low = breakout_levels(FakeStore(data), "BTC", NOW, "short", {**SCFG, "breakout_lookback_h": 1})
    assert [lv.px for lv in low if lv.kind == "donchian"] == [99.5]


def test_breakout_lookback_can_be_a_fraction_of_an_hour():
    data = scenario()
    edit(data["5m"], 50, h=110.5)                                  # 09:10: inside 1 hour, outside 30 minutes
    hour = breakout_levels(FakeStore(data), "BTC", NOW, "long", {**SCFG, "breakout_lookback_h": 1})
    half = breakout_levels(FakeStore(data), "BTC", NOW, "long", {**SCFG, "breakout_lookback_h": 0.5})
    assert [lv.px for lv in hour if lv.kind == "donchian"] == [110.5]
    assert [lv.px for lv in half if lv.kind == "donchian"] == [109.5]


def test_breakout_levels_ignore_bars_after_the_trigger_bar():
    # a store one bar ahead of the decision (or a late call) must not leak later prices into levels
    data = scenario()
    data["5m"].append(mk(NOW, o=112.0, h=150.0, l=50.0, c=140.0))
    data["15m"].append(mk(NOW, o=112.0, h=150.0, l=50.0, c=140.0))
    data["1h"].append(mk(NOW, o=112.0, h=151.0, l=49.0, c=150.0))
    assert breakout_levels(FakeStore(data), "BTC", NOW, "long", SCFG) == breakout_levels(
        store_of(), "BTC", NOW, "long", SCFG)
    assert breakout_levels(FakeStore(data), "BTC", NOW, "short", SCFG) == breakout_levels(
        store_of(), "BTC", NOW, "short", SCFG)


def test_breakout_donchian_needs_the_whole_window():
    data = scenario()
    data["5m"] = [b for b in data["5m"] if b.t != WED + 7 * H + 30 * 60]   # 07:30 is missing
    levels = breakout_levels(FakeStore(data), "BTC", NOW, "long", SCFG)
    assert "donchian" not in {lv.kind for lv in levels}
    assert {lv.kind for lv in levels} == {"pivot_1h", "asia_high", "prior_day_high"}


def test_breakout_levels_on_15m_decisions():
    levels = breakout_levels(store_of(), "BTC", NOW, "long", SCFG, decision_tf="15m")
    assert kinds_px(levels) == [(103.0, "pivot_1h"), (108.0, "asia_high"), (109.0, "donchian"),
                                (110.0, "prior_day_high"), (111.0, "pivot_1h")]
    short = breakout_levels(store_of(), "BTC", NOW, "short", SCFG, decision_tf="15m")
    assert [lv.px for lv in short if lv.kind == "donchian"] == [99.5]


def test_a_1h_pivot_the_trigger_bar_broke_at_the_top_of_the_hour_stays_a_breakout_level():
    # the 1h bar that closes with b (at 10:00) closed at 112, above the pivots 111 and 103: they were
    # levels when b opened, so b can be their breakout; as targets they are gone
    store = store_of(scenario(last_1h_close=112.0))
    pivots = [lv.px for lv in breakout_levels(store, "BTC", NOW, "long", SCFG) if lv.kind == "pivot_1h"]
    assert pivots == [103.0, 111.0]
    targets = target_levels(store, "BTC", NOW, "long")
    assert [lv.px for lv in targets if lv.kind == "pivot_1h"] == []
    # that 1h bar holds b's own high (113): the recent highs stand as of b's open and leave it out
    assert sorted(lv.px for lv in targets if lv.kind == "recent_high") == [106.0, 109.5]


def test_breakout_asia_level_appears_after_the_session_closes():
    at_8 = breakout_levels(store_of(), "BTC", WED + 8 * H, "long", SCFG)      # b is 07:55-08:00, inside Asia
    assert "asia_high" not in {lv.kind for lv in at_8}
    at_805 = breakout_levels(store_of(), "BTC", WED + 8 * H + 5 * 60, "long", SCFG)
    assert (108.0, "asia_high") in kinds_px(at_805)
    early = breakout_levels(store_of(), "BTC", WED + 7 * H + 30 * 60, "short", SCFG)
    assert "asia_low" not in {lv.kind for lv in early}
    assert (90.0, "prior_day_low") in kinds_px(early)


def test_breakout_prior_day_absent_is_skipped_never_an_older_day():
    data = scenario()
    data["1d"] = data["1d"][:-1]                                   # no Tuesday bar; Monday's high is 104
    levels = breakout_levels(FakeStore(data), "BTC", NOW, "long", SCFG)
    assert "prior_day_high" not in {lv.kind for lv in levels}
    assert 104.0 not in [lv.px for lv in levels]


def test_breakout_levels_at_midnight_use_the_day_before_the_trigger_bar():
    # at 00:00 Thursday the trigger bar is the last bar of Wednesday, so "yesterday" is still Tuesday
    data = scenario()
    data["1d"].append(mk(WED, h=150.0, l=50.0))                    # Wednesday, closed at 00:00 Thursday
    levels = breakout_levels(FakeStore(data), "BTC", WED + D, "long", SCFG)
    assert (110.0, "prior_day_high") in kinds_px(levels)
    later = breakout_levels(FakeStore(data), "BTC", WED + D + 5 * 60, "long", SCFG)
    assert (150.0, "prior_day_high") in kinds_px(later)


def test_breakout_levels_skip_whatever_is_unknown():
    assert breakout_levels(FakeStore({}), "BTC", NOW, "long", SCFG) == []
    assert breakout_levels(store_of(), "BTC", math.nan, "long", SCFG) == []
    assert breakout_levels(store_of(), "BTC", None, "short", SCFG) == []


def test_breakout_levels_refuse_bad_arguments():
    with pytest.raises(ValueError):
        breakout_levels(store_of(), "BTC", NOW, "buy", SCFG)
    for tf in ("1M", "2m", "", None):
        with pytest.raises(ValueError):
            breakout_levels(store_of(), "BTC", NOW, "long", SCFG, decision_tf=tf)
    for lookback in (0, -1, math.nan, None, True, "4"):
        with pytest.raises(ValueError):
            breakout_levels(store_of(), "BTC", NOW, "long", {**SCFG, "breakout_lookback_h": lookback})
    with pytest.raises(ValueError):
        breakout_levels(store_of(), "BTC", NOW, "long", {})
    with pytest.raises(KeyError):
        breakout_levels(store_of(), "DOGE", NOW, "long", SCFG)


# --- target levels --------------------------------------------------------------------------------

def test_target_levels_long():
    # the intraday recent high is p's 109.5: the 15m bars closed by b's open (09:55) and the 5m bars
    # of the quarter still open then ([09:45, 09:55))
    levels = target_levels(store_of(), "BTC", NOW, "long")
    assert kinds_px(levels) == [(96.0, "month_open"), (98.0, "week_open"), (103.0, "pivot_1h"),
                                (106.0, "recent_high"), (109.5, "recent_high"), (110.0, "prior_day_high"),
                                (111.0, "pivot_1h"), (118.0, "prior_week_high"), (120.0, "pivot_4h")]


def test_target_levels_short_mirror():
    levels = target_levels(store_of(), "BTC", NOW, "short")
    assert kinds_px(levels) == [(98.0, "week_open"), (97.0, "pivot_1h"), (96.0, "month_open"),
                                (94.5, "recent_low"), (92.0, "recent_low"), (90.0, "prior_day_low"),
                                (89.0, "pivot_1h"), (86.0, "prior_week_low"), (80.0, "pivot_4h")]


def test_target_levels_need_200_closed_1h_and_100_closed_4h_bars():
    data = scenario()
    assert target_levels(FakeStore(data), "BTC", NOW, "long") is not None        # exactly 200 and 100
    short_1h = dict(data, **{"1h": data["1h"][1:]})
    short_4h = dict(data, **{"4h": data["4h"][1:]})
    assert target_levels(FakeStore(short_1h), "BTC", NOW, "long") is None
    assert target_levels(FakeStore(short_4h), "BTC", NOW, "short") is None
    assert target_levels(FakeStore({}), "BTC", NOW, "long") is None
    assert target_levels(store_of(), "BTC", math.nan, "long") is None


def test_target_levels_count_only_bars_closed_by_now():
    data = scenario()
    future = dict(data, **{"1h": data["1h"] + [mk(NOW, o=100.0, h=151.0, l=99.0, c=150.0)]})
    assert target_levels(FakeStore(future), "BTC", NOW, "long") == target_levels(FakeStore(data), "BTC", NOW, "long")
    # an hour earlier the last 1h bar has not closed, so only 199 are there
    assert target_levels(FakeStore(data), "BTC", NOW - H, "long") is None


def test_recent_high_from_the_last_24_closed_1h_bars():
    # as of b's open (09:55) the newest closed 1h bar is [08:00, 09:00) (index 198): the window is 175-198
    data = scenario()
    edit(data["1h"], 174, h=108.0)                                 # 25 bars back: outside
    levels = target_levels(FakeStore(data), "BTC", NOW, "long")
    assert sorted(lv.px for lv in levels if lv.kind == "recent_high") == [106.0, 109.5]
    edit(data["1h"], 175, h=107.5)                                 # 24 bars back: inside
    levels = target_levels(FakeStore(data), "BTC", NOW, "long")
    assert sorted(lv.px for lv in levels if lv.kind == "recent_high") == [107.5, 109.5]
    edit(data["1h"], 199, h=108.5)                                 # closed with b: not yet closed at its open
    levels = target_levels(FakeStore(data), "BTC", NOW, "long")
    assert sorted(lv.px for lv in levels if lv.kind == "recent_high") == [107.5, 109.5]


def quiet_store(now: int, today_15m: list[Bar] | None = None, forming_1d: Bar | None = None) -> FakeStore:
    """200 closed 1h and 100 closed 4h quiet bars ending by now, yesterday's 15m bars with a spike,
    and today's 15m bars as given."""
    h_end, h4_end = now // H * H, now // H4 * H4
    day0 = now // D * D
    yesterday = flat(day0 - D, 96, M15)
    edit(yesterday, 90, h=130.0, l=70.0)
    data = {"1h": flat(h_end - 200 * H, 200, H), "4h": flat(h4_end - 100 * H4, 100, H4),
            "15m": yesterday + list(today_15m or [])}
    return FakeStore(data, forming={"1d": forming_1d} if forming_1d else None)


def test_recent_extreme_from_todays_15m_bars_starts_after_the_first_quarter():
    early = target_levels(quiet_store(WED + 10 * 60), "BTC", WED + 10 * 60, "long")
    assert kinds_px(early) == [(100.5, "recent_high")]             # only the 1h one: no closed 15m bar today
    first = [mk(WED, h=104.0, l=96.0)]
    # at 00:15 the first quarter closed with b ([00:10, 00:15)), so it holds b's own wick: not yet
    at_15 = target_levels(quiet_store(WED + M15, first), "BTC", WED + M15, "long")
    assert kinds_px(at_15) == [(100.5, "recent_high")]
    at_20 = target_levels(quiet_store(WED + 20 * 60, first), "BTC", WED + 20 * 60, "long")
    assert kinds_px(at_20) == [(100.5, "recent_high"), (104.0, "recent_high")]
    lows = target_levels(quiet_store(WED + 20 * 60, first), "BTC", WED + 20 * 60, "short")
    assert kinds_px(lows) == [(99.5, "recent_low"), (96.0, "recent_low")]
    # the day's 5m bars before b fill the quarter that is still open: from 00:10 the 00:00 bar counts
    fives = quiet_store(WED + 10 * 60)
    fives.data["5m"] = [mk(WED, h=103.0, l=97.0), mk(WED + M5, h=150.0, l=50.0)]   # the second one is b
    assert kinds_px(target_levels(fives, "BTC", WED + 10 * 60, "long")) == [(100.5, "recent_high"),
                                                                           (103.0, "recent_high")]
    assert kinds_px(target_levels(fives, "BTC", WED + M5, "long")) == [(100.5, "recent_high")]   # b is the 00:00 bar


@pytest.mark.parametrize("minute", [0, 15, 30, 45])
def test_recent_extremes_leave_out_the_trigger_bars_own_wick(minute):
    # when b closes on a quarter (or the hour), the 15m (and 1h) bar that closed with it holds b's own
    # high and low; the recent extremes are taken as of b's open, so only bars that closed by then
    # count, plus the decision bars of the quarter that is still open
    now = WED + 10 * H + minute * 60
    today = flat(WED, (now - WED) // M15, M15)
    edit(today, -1, h=150.0, l=50.0)                               # [now - 15m, now): holds b
    store = quiet_store(now, today)
    if minute == 0:
        edit(store.data["1h"], -1, h=150.0, l=50.0)                # [now - 1h, now) holds b too
    store.data["5m"] = [mk(now - 15 * 60, h=101.0, l=99.0), mk(now - 10 * 60, h=102.0, l=97.0),
                        mk(now - 5 * 60, h=150.0, l=50.0)]           # the last one is b
    assert kinds_px(target_levels(store, "BTC", now, "long")) == [(100.5, "recent_high"), (102.0, "recent_high")]
    assert kinds_px(target_levels(store, "BTC", now, "short")) == [(99.5, "recent_low"), (97.0, "recent_low")]


def test_recent_extremes_follow_the_decision_timeframe():
    # on 15m decisions b is [09:45, 10:00): the closed 15m bars before it are the whole intraday part
    store = store_of()
    long = target_levels(store, "BTC", NOW, "long", decision_tf="15m")
    assert sorted(lv.px for lv in long if lv.kind == "recent_high") == [106.0, 109.0]
    short = target_levels(store, "BTC", NOW, "short", decision_tf="15m")
    assert sorted(lv.px for lv in short if lv.kind == "recent_low") == [92.0, 94.5]
    # 10m decisions at 10:30: b is [10:20, 10:30); the 10m bar [10:10, 10:20) reaches past the last
    # closed quarter (10:15), so its high counts although it opened inside that quarter
    now = WED + 10 * H + 30 * 60
    tens = quiet_store(now, flat(WED, (now - WED) // M15, M15))
    tens.data["10m"] = [mk(now - 30 * 60, h=101.0), mk(now - 20 * 60, h=103.0), mk(now - 10 * 60, h=150.0)]
    highs = target_levels(tens, "BTC", now, "long", decision_tf="10m")
    assert kinds_px(highs) == [(100.5, "recent_high"), (103.0, "recent_high")]
    for tf in ("1M", "2m", "", None):
        with pytest.raises(ValueError):
            target_levels(store, "BTC", NOW, "long", decision_tf=tf)


def test_target_week_open_uses_the_forming_monday_bar():
    now = MON + 10 * H
    without = target_levels(quiet_store(now), "BTC", now, "long")
    assert "week_open" not in {lv.kind for lv in without}
    monday = mk(MON, o=98.0, h=101.0, l=97.0, c=100.0, closed=False)
    with_it = target_levels(quiet_store(now, forming_1d=monday), "BTC", now, "long")
    assert (98.0, "week_open") in kinds_px(with_it)
    assert "month_open" not in {lv.kind for lv in with_it}        # Jan 1's bar is not in this store


def test_target_week_open_from_monday_still_forming_just_after_midnight():
    # Tuesday 00:00:30: Monday's 1d bar closes when Tuesday's first minute does, so for a moment it
    # is still the store's forming bar; its open is the week's open all the same
    now = MON + D + 30
    monday = mk(MON, o=98.0, h=101.0, l=97.0, c=100.0, closed=False)
    levels = target_levels(quiet_store(now, forming_1d=monday), "BTC", now, "long")
    assert (98.0, "week_open") in kinds_px(levels)


def test_target_levels_never_read_a_forming_bar_from_after_now():
    now = MON + 10 * H
    later = mk(MON + D, o=97.0, h=101.0, l=96.0, c=100.0, closed=False)   # a replayed store ahead of now
    levels = target_levels(quiet_store(now, forming_1d=later), "BTC", now, "long")
    assert "week_open" not in {lv.kind for lv in levels}


@pytest.mark.parametrize("day", [MON, SEP1], ids=["monday", "monday-the-1st"])
def test_target_levels_at_midnight_never_read_the_day_that_opens_then(day):
    # a decision at 00:00 computed once the day's first minute closed: the store's forming 1d bar
    # opened exactly at now, so its open is a trade from after now, as a forming 1m bar's would be
    forming = mk(day, o=98.0, h=99.0, l=97.0, c=98.5, closed=False)
    for side in ("long", "short"):
        on_time = target_levels(quiet_store(day), "BTC", day, side)
        late = target_levels(quiet_store(day, forming_1d=forming), "BTC", day, side)
        assert on_time is not None and late == on_time
        assert not {lv.kind for lv in late} & {"week_open", "month_open"}


@pytest.mark.parametrize("day", [MON, SEP1], ids=["monday", "monday-the-1st"])
def test_target_opens_of_nows_day_are_read_after_that_day_closed(day):
    # a decision at 23:55 computed after midnight: the day's bar closed after now and the next day's
    # is forming; the day's open was fixed at 00:00, before now, so it is read as it was on time
    now = day + D - 5 * 60
    today = mk(day, o=98.0, h=101.0, l=97.0, c=100.0)
    later = quiet_store(now, forming_1d=mk(day + D, o=97.0, h=99.0, l=96.0, c=98.0, closed=False))
    later.data["1d"] = [today]                      # it closed at 00:00, after now: no closed read sees it
    kinds = {"week_open", "month_open"} if day == SEP1 else {"week_open"}
    for side in ("long", "short"):
        on_time = target_levels(quiet_store(now, forming_1d=dataclasses.replace(today, closed=False)),
                                "BTC", now, side)
        assert {(98.0, kind) for kind in kinds} <= set(kinds_px(on_time))
        assert target_levels(later, "BTC", now, side) == on_time


def test_target_opens_are_the_same_when_a_decision_is_computed_late_across_midnight():
    """A decision is made as of the end of its bar whenever it is computed (6.7). Monday Sep 1 is a
    Monday and the 1st, in a real store fed minute by minute: at 00:00 neither open is known, also
    once the day's first minutes are in the store; at 23:55 both are the forming day's open, also
    once that bar closed at midnight and the next day's began."""
    store = BarStore(["BTC"], venue="binance")
    history = {"5m": flat(SEP1 - 4 * H, 48, M5), "15m": flat(SEP1 - D, 96, M15),
               "1h": flat(SEP1 - 300 * H, 300, H), "4h": flat(SEP1 - 120 * H4, 120, H4),
               "1d": flat(SEP1 - 60 * D, 60, D)}
    for tf, bars in history.items():
        assert store.seed("BTC", tf, bars, until=SEP1) == len(bars)

    def feed(start: int, end: int) -> None:
        for t in range(start, end, 60):
            o = 97.0 if t == SEP1 else 100.0
            store.on_bar_1m("BTC", Bar(t, o, 100.5, 96.5, 100.0, 1.0, None, None, True, "binance"))

    def levels(now: int) -> dict:
        return {side: target_levels(store, "BTC", now, side) for side in ("long", "short")}

    on_time = levels(SEP1)                          # nothing of Monday is in the store yet
    feed(SEP1, SEP1 + 2 * 60)
    assert store.series("BTC", "1d").current.t == SEP1
    assert levels(SEP1) == on_time
    assert all(lv.kind not in ("week_open", "month_open") for side in on_time.values() for lv in side)
    late = SEP1 + D - 5 * 60
    feed(SEP1 + 2 * 60, late)
    on_time = levels(late)
    for side in on_time.values():
        assert {(97.0, "week_open"), (97.0, "month_open")} <= set(kinds_px(side))
    feed(late, SEP1 + D + 2 * 60)
    assert store.series("BTC", "1d").current.t == SEP1 + D        # Monday closed at midnight
    assert levels(late) == on_time


def test_target_levels_skip_unknown_levels():
    data = scenario()
    for tf in ("1d", "1w", "15m"):
        data.pop(tf)
    levels = target_levels(FakeStore(data), "BTC", NOW, "long")
    assert {lv.kind for lv in levels} == {"pivot_1h", "pivot_4h", "recent_high"}
    assert [lv.px for lv in levels] == [103.0, 106.0, 109.5, 111.0, 120.0]   # 109.5: 5m bars of the open quarter


def test_target_levels_refuse_an_unknown_side():
    with pytest.raises(ValueError):
        target_levels(store_of(), "BTC", NOW, "up")


def test_levels_read_only_bounded_tails():
    store = store_of()
    for side in ("long", "short"):
        breakout_levels(store, "BTC", NOW, side, SCFG)
        target_levels(store, "BTC", NOW, side)
    assert store.reads and all(isinstance(n, int) and 0 < n <= 300 for _, n in store.reads)
    # every read is cut at a time no later than now: the tail is taken of the bars closed by then
    assert all(until is not None and until <= NOW for until in store.untils)


def later_bars(data: dict, k: int = 10) -> dict:
    """data plus k wild bars after the last one of every timeframe: bars that closed after NOW, as a
    replayed store, or one read by a decision computed late, holds them."""
    steps = {"5m": M5, "15m": M15, "1h": H, "4h": H4, "1d": D, "1w": 7 * D}
    out = {}
    for tf, bars in data.items():
        last = bars[-1].t
        out[tf] = list(bars) + [mk(last + (i + 1) * steps[tf], o=300.0, h=500.0, l=1.0, c=2.0) for i in range(k)]
        assert all(tf_end(b.t, tf) > NOW for b in out[tf][len(bars):])
    return out


def test_bars_stored_after_now_never_shorten_a_window():
    # the reads filter by close time first and take their tail after, so ten bars that closed after
    # NOW in every timeframe change no level (a fixed extra read would have lost the oldest bars)
    data = scenario()
    ahead = later_bars(data)
    for side in ("long", "short"):
        assert breakout_levels(FakeStore(ahead), "BTC", NOW, side, SCFG) == breakout_levels(
            FakeStore(data), "BTC", NOW, side, SCFG)
        for tf in ("5m", "15m"):
            expected = target_levels(FakeStore(data), "BTC", NOW, side, decision_tf=tf)
            assert expected is not None
            assert target_levels(FakeStore(ahead), "BTC", NOW, side, decision_tf=tf) == expected
    # the same with a real store that holds them
    real, later = BarStore(["BTC"], venue="binance"), BarStore(["BTC"], venue="binance")
    for tf in ("5m", "15m", "1h", "4h", "1d"):
        real.seed("BTC", tf, data[tf], until=NOW)
        later.seed("BTC", tf, ahead[tf], until=NOW + 70 * D)
    assert len(later.closed("BTC", "1h")) == len(real.closed("BTC", "1h")) + 10
    for side in ("long", "short"):
        assert breakout_levels(later, "BTC", NOW, side, SCFG) == breakout_levels(real, "BTC", NOW, side, SCFG)
        assert target_levels(later, "BTC", NOW, side) == target_levels(real, "BTC", NOW, side) is not None


def test_levels_only_use_the_spec_kinds():
    store = store_of()
    found = set()
    for side in ("long", "short"):
        found |= {lv.kind for lv in breakout_levels(store, "BTC", NOW, side, SCFG)}
        found |= {lv.kind for lv in target_levels(store, "BTC", NOW, side)}
    assert found <= set(SPEC_KINDS)


def test_a_real_bar_store_gives_the_same_levels():
    data = scenario()
    real = BarStore(["BTC"], venue="binance")
    for tf in ("5m", "15m", "1h", "4h", "1d"):
        assert real.seed("BTC", tf, data[tf], until=NOW) == len(data[tf])
    fake = FakeStore(dict(data, **{"1w": real.closed("BTC", "1w")}))      # the store builds weeks itself
    for side in ("long", "short"):
        assert breakout_levels(real, "BTC", NOW, side, SCFG) == breakout_levels(fake, "BTC", NOW, side, SCFG)
        assert target_levels(real, "BTC", NOW, side) == target_levels(fake, "BTC", NOW, side)
    assert kinds_px(breakout_levels(real, "BTC", NOW, "long", SCFG)) == kinds_px(
        breakout_levels(store_of(), "BTC", NOW, "long", SCFG))


# --- round_tick -----------------------------------------------------------------------------------

def test_round_tick_for_each_symbol():
    assert round_tick(98450.4, "BTC", SCFG) == 98450.0
    assert round_tick(98450.6, "BTC", SCFG) == 98451.0
    assert round_tick(3456.78, "ETH", SCFG) == 3456.8
    assert round_tick(3456.74, "ETH", SCFG) == 3456.7
    assert round_tick(145.678, "SOL", SCFG) == 145.68
    assert round_tick(145.673, "SOL", SCFG) == 145.67
    assert isinstance(round_tick(98450.4, "BTC", SCFG), float)


def test_round_tick_prints_stably():
    assert repr(round_tick(0.1 + 0.2, "ETH", SCFG)) == "0.3"
    assert repr(round_tick(3456.78, "ETH", SCFG)) == "3456.8"
    assert repr(round_tick(145.678, "SOL", SCFG)) == "145.68"
    assert f"{round_tick(98450.6, 'BTC', SCFG)}" == "98451.0"
    assert f"BTC:long:breakout:{round_tick(98450.6, 'BTC', SCFG)}" == "BTC:long:breakout:98451.0"
    decimals = {"BTC": 1, "ETH": 1, "SOL": 2}                       # BTC prints as "98451.0"
    for i in range(3000):
        x = 0.003 + i * 37.13
        for sym, places in decimals.items():
            text = repr(round_tick(x, sym, SCFG))
            assert "e" not in text and len(text.split(".")[1]) <= places, (sym, x, text)
            if sym == "BTC":
                assert text.endswith(".0")


def test_round_tick_is_the_nearest_tick_and_idempotent():
    for i in range(500):
        x = 1.0 + i * 0.0137
        for sym, tick in SCFG["tick"].items():
            r = round_tick(x, sym, SCFG)
            assert abs(r - x) <= tick / 2 + 1e-9
            assert round_tick(r, sym, SCFG) == r
    assert round_tick(-0.004, "SOL", SCFG) == 0.0 and repr(round_tick(-0.004, "SOL", SCFG)) == "0.0"


def test_round_tick_uses_the_configured_tick():
    custom = {"tick": {"BTC": 0.5, "ETH": 0.25, "SOL": 5}}
    assert round_tick(98450.3, "BTC", custom) == 98450.5
    assert round_tick(3456.6, "ETH", custom) == 3456.5
    assert round_tick(143.0, "SOL", custom) == 145.0


@pytest.mark.parametrize("px", [math.nan, math.inf, -math.inf, None, "1.0", True])
def test_round_tick_refuses_unusable_prices(px):
    with pytest.raises(ValueError):
        round_tick(px, "BTC", SCFG)


@pytest.mark.parametrize("symbol,scfg", [("DOGE", SCFG), ("BTC", {}), ("BTC", {"tick": {"BTC": 0.0}}),
                                         ("BTC", {"tick": {"BTC": -1.0}}), ("BTC", {"tick": {"BTC": math.nan}}),
                                         ("BTC", {"tick": None}), ("BTC", {"tick": {"BTC": True}})])
def test_round_tick_needs_a_tick_for_the_symbol(symbol, scfg):
    with pytest.raises(ValueError):
        round_tick(100.0, symbol, scfg)


# --- untrusted numbers ----------------------------------------------------------------------------

HUGE = 10 ** 400            # JSON can carry an int no float can hold: unusable, never a crash


def test_an_int_too_big_for_a_float_is_refused_like_any_unusable_number():
    with pytest.raises(ValueError):
        Level(HUGE, "donchian")
    with pytest.raises(ValueError):
        round_tick(HUGE, "BTC", SCFG)
    with pytest.raises(ValueError):
        round_tick(100.0, "BTC", {"tick": {"BTC": HUGE}})
    for lookback in (HUGE, 1e308):                                  # no count of decision bars can hold it
        with pytest.raises(ValueError):
            breakout_levels(store_of(), "BTC", NOW, "long", {**SCFG, "breakout_lookback_h": lookback})


def test_an_int_too_big_for_a_float_is_an_unknown_time_or_an_unusable_bar():
    d1 = [mk(WED - D, h=110.0, l=90.0)]
    assert prior_day(d1, HUGE) is None
    assert prior_week([mk(PREV_MON, h=118.0, l=86.0)], HUGE) is None
    assert period_open(daily(MON, 2), HUGE, "1w") is None
    assert asia_range(asia_day(WED), HUGE) is None
    assert breakout_levels(store_of(), "BTC", HUGE, "long", SCFG) == []
    assert target_levels(store_of(), "BTC", HUGE, "short") is None
    assert prior_day([dataclasses.replace(d1[0], h=HUGE)], NOW) is None
    assert prior_day([dataclasses.replace(d1[0], t=HUGE)], NOW) is None
    assert period_open([dataclasses.replace(daily(MON, 1)[0], o=HUGE)], NOW, "1w") is None
    asia = asia_day(WED)
    edit(asia, 4 + 10, h=HUGE)                                      # the 108 quarter: 31 usable remain
    assert asia_range(asia, NOW) == (107.0, 92.0)
    pairs = [(100, 99), (101, 99), (102, 99), (110, 99), (102, 99), (101, 99), (100, 99)]
    assert unmitigated_pivots(rows(pairs) + [mk(WED + 7 * H, o=100.0, h=101.0, l=99.0, c=HUGE)]) == [110.0]
    data = scenario()
    edit(data["1h"], 150, h=HUGE)                                   # the 111 pivot bar is not history
    assert target_levels(FakeStore(data), "BTC", NOW, "long") is None    # 199 usable 1h bars
    assert 111.0 not in [lv.px for lv in breakout_levels(FakeStore(data), "BTC", NOW, "long", SCFG)]
