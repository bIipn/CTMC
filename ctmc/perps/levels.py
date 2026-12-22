"""Price levels for the perps desk: the levels a breakout can clear, the levels that cap a trade's room,
and tick rounding for trigger ids (docs/PERPS_SPEC.md 6.4).

Pure functions over closed bars. A level that cannot be known is left out, never guessed: an older day
never stands in for a missing one, and target_levels returns None when the history is too short for an
honest room check. Times are epoch seconds UTC; weeks start on Monday 00:00 UTC.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from decimal import Decimal

from ctmc.perps.bars import BarSeries, BarStore, align, tf_end
from ctmc.perps.indicators import donchian, swing_points
from ctmc.perps.models import SIDES, TF_SECONDS

_KINDS = ("donchian", "prior_day_high", "prior_day_low", "asia_high", "asia_low", "pivot_1h", "pivot_4h",
          "prior_week_high", "prior_week_low", "week_open", "month_open", "swing_15m_low", "swing_15m_high",
          "swing_5m_low", "swing_5m_high",
          "recent_high", "recent_low")
# Equal prices are listed in the spec's kind order, except that the donchian comes after every named
# level: signals takes the first level in order, and a breakout of a named level is the one it credits.
_TIE_ORDER = _KINDS[1:] + _KINDS[:1]
_RANK = {kind: i for i, kind in enumerate(_TIE_ORDER)}

_DAY = 86400
_WEEK = 7 * _DAY
_QUARTER = 900
_PIVOT_SIDE = 3             # level pivots need 3 lower highs (higher lows) on each side
_PIVOTS_1H = 200            # 1h pivots come from the last 200 closed 1h bars (the room check needs them)
_PIVOTS_4H = 100            # 4h pivots from the last 100 closed 4h bars (likewise)
_RECENT_1H = 24             # recent_high / recent_low: the last 24 closed 1h bars
_ASIA_END = 8 * 3600        # the Asia session is 00:00-08:00 UTC: 32 quarters
_ASIA_MIN_BARS = 30         # up to two missing quarters are a feed hiccup; more would make it a guess
_MONTH_DAYS = 31            # the 1st of the month is at most 30 closed days back


@dataclass(frozen=True, slots=True)
class Level:
    """A price level and where it came from. Frozen, so a level can key a dict or sit in a set."""

    px: float
    kind: str       # one of the spec's kinds, from donchian to recent_low

    def __post_init__(self) -> None:
        if not isinstance(self.kind, str) or self.kind not in _RANK:
            raise ValueError(f"unknown level kind {self.kind!r}")
        if not _price(self.px):
            raise ValueError(f"a level needs a finite price above 0, got {self.px!r}")
        object.__setattr__(self, "px", float(self.px))


# --- helpers --------------------------------------------------------------------------------------

def _num(x) -> bool:
    """A finite real number. JSON can hold an int too big for a float: that is not usable either."""
    if type(x) is float:                # the common case, decided exactly as below without the checks
        return math.isfinite(x)
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return False
    try:
        return math.isfinite(x)
    except OverflowError:
        return False


def _price(x) -> bool:
    return _num(x) and x > 0


def _seq(values) -> list | tuple | deque:
    return values if isinstance(values, (list, tuple, deque)) else list(values)


def _is_closed(b) -> bool:
    return getattr(b, "closed", True) is not False


def _start(b) -> int | None:
    """A bar's open time in whole seconds, or None when it has none."""
    t = getattr(b, "t", None)
    if not _num(t) or t != math.floor(t):
        return None
    return int(t)


def _hl(b) -> tuple[float, float] | None:
    """(high, low) of a closed bar whose high and low are usable."""
    if not _is_closed(b):
        return None
    h, l = getattr(b, "h", None), getattr(b, "l", None)
    if not (_price(h) and _price(l)) or h < l:
        return None
    return float(h), float(l)


def _usable(b) -> bool:
    """A closed bar with an open time and a usable high, low and close (a broken bar is not history)."""
    c = getattr(b, "c", None)
    hl = _hl(b)
    return hl is not None and _start(b) is not None and _price(c) and hl[1] <= c <= hl[0]


def _secs(now) -> int | None:
    """`now` in whole seconds, or None when it is not a usable time: an unknown time knows no levels."""
    return math.floor(now) if _num(now) else None


def _align(s: int, tf: str) -> int | None:
    try:
        return align(s, tf)
    except (ValueError, OverflowError):     # outside the calendar
        return None


def _is_long(side) -> bool:
    if side not in SIDES:
        raise ValueError(f"side must be one of {SIDES}, got {side!r}")
    return side == "long"


def _closed_by(rows, tf: str, s: int) -> list:
    """The usable bars that had closed by `s`, in stored order (no look-ahead)."""
    return [b for b in _seq(rows) if _usable(b) and tf_end(_start(b), tf) <= s]


def _tail(bars, symbol: str, tf: str, n: int, s: int) -> list:
    """The usable bars among the last n that had closed by `s`. The store cuts at `s` before it takes
    the tail, so bars it holds from after `s` (a replay, or a decision computed late) never shorten a
    window."""
    return list(_shared_tail(bars, symbol, tf, n, s)[2])


def _store_series(bars, symbol: str, tf: str) -> BarSeries | None:
    """The real BarSeries behind `bars` (whose closed bars only ever join at the newer end), else None."""
    try:
        series = bars.series(symbol, tf)
    except (AttributeError, KeyError, TypeError):
        return None
    return series if isinstance(series, BarSeries) else None


def _shared_tail(bars, symbol: str, tf: str, n: int, s: int) -> tuple:
    """(series or None, the store's tail, its usable bars), the usable bars computed once per tail and
    shared by every decision that reads the same tail (BarSeries.memo). Every bar of a tail the real
    store cut at `s` ends by `s`, so its usable bars depend on that tail alone."""
    raw = bars.closed(symbol, tf, n, until=s)
    series = _store_series(bars, symbol, tf)
    if series is None:
        return None, raw, _closed_by(raw, tf, s)
    return series, raw, series.memo(("levels_tail", n), raw, lambda: _closed_by(raw, tf, s))


def _shared_pivots(bars, symbol: str, tf: str, n: int, s: int, side: str) -> tuple[list, list[float]]:
    """(the usable bars of the last n closed by `s`, their unmitigated pivots (3/3) on `side`)."""
    series, raw, rows = _shared_tail(bars, symbol, tf, n, s)
    if series is None:
        return rows, unmitigated_pivots(rows, _PIVOT_SIDE, _PIVOT_SIDE, side)
    found = series.memo(("levels_pivots", n, side), raw,
                        lambda: unmitigated_pivots(rows, _PIVOT_SIDE, _PIVOT_SIDE, side))
    return list(rows), list(found)


def _closed_hl(bars, t: int) -> tuple[float, float] | None:
    """(high, low) of the newest closed bar that opened at t, or None."""
    if bars is None:
        return None
    for b in reversed(_seq(bars)):
        if _is_closed(b) and _start(b) == t:
            return _hl(b)
    return None


def _add(out: list[Level], px, kind: str) -> None:
    if _price(px):
        out.append(Level(px, kind))


def _ordered(levels: list[Level], long: bool) -> list[Level]:
    """Nearest-first from below for a long (ascending), from above for a short (descending)."""
    return sorted(levels, key=lambda lv: (lv.px if long else -lv.px, _RANK[lv.kind]))


# --- single levels --------------------------------------------------------------------------------

def unmitigated_pivots(bars, left: int = 3, right: int = 3, side: str = "high") -> list[float]:
    """Pivot prices (indicators.swing_points rule), oldest first, that no later close went beyond: a
    high a later close went above is no longer resistance, a low a later close went below no longer
    support. A close exactly at the pivot does not count, and a forming bar neither confirms a pivot
    nor takes one out."""
    if side not in ("high", "low"):
        raise ValueError(f"side must be 'high' or 'low', got {side!r}")
    bs = [] if bars is None else list(bars)
    highs, lows = swing_points(bs, left, right)
    pivots = highs if side == "high" else lows
    out: list[float] = []
    beyond = -math.inf if side == "high" else math.inf     # the most extreme close after the pivot
    j = len(bs) - 1
    for i, px in reversed(pivots):
        while j > i:
            c = getattr(bs[j], "c", None)
            if _is_closed(bs[j]) and _num(c):
                beyond = max(beyond, c) if side == "high" else min(beyond, c)
            j -= 1
        if px > 0 and (beyond <= px if side == "high" else beyond >= px):
            out.append(px)
    out.reverse()
    return out


def prior_day(bars_1d, now: float) -> tuple[float, float] | None:
    """(high, low) of the closed 1d bar of the UTC day before now's day. None when that bar is
    missing, still forming or unusable: an older day never stands in for it."""
    s = _secs(now)
    if s is None:
        return None
    return _closed_hl(bars_1d, align(s, "1d") - _DAY)


def prior_week(bars_1w, now: float) -> tuple[float, float] | None:
    """(high, low) of the closed 1w bar of the week (from Monday 00:00 UTC) before now's week; None
    when it is missing, forming or unusable."""
    s = _secs(now)
    if s is None:
        return None
    return _closed_hl(bars_1w, align(s, "1w") - _WEEK)


def period_open(bars_1d, now: float, tf: str) -> float | None:
    """Open of the first 1d bar of now's week ("1w", Monday) or month ("1M"). That bar may still be
    forming: its open is fixed from 00:00, so on a Monday or the 1st the open is known before the day
    closes. None when that day's bar is absent; a later day's open never stands in for it."""
    if tf not in ("1w", "1M"):
        raise ValueError(f"tf must be '1w' or '1M', got {tf!r}")
    s = _secs(now)
    start = None if s is None else _align(s, tf)
    if start is None or bars_1d is None:
        return None
    for b in reversed(_seq(bars_1d)):
        if _start(b) == start:
            o = getattr(b, "o", None)
            return float(o) if _price(o) else None
    return None


def asia_range(bars_15m, now: float) -> tuple[float, float] | None:
    """(high, low) of today's 00:00-08:00 UTC 15m bars, known only once the session is over (now at or
    after 08:00 UTC). It needs at least 30 of the 32 quarters, each closed, aligned and usable and
    counted once: up to two missing bars are a feed hiccup, more would make the range a guess. UTC
    has no daylight saving, so the session is the same hours all year."""
    s = _secs(now)
    if s is None or bars_15m is None:
        return None
    day0 = align(s, "1d")
    end = day0 + _ASIA_END
    if s < end:
        return None
    quarters: dict[int, tuple[float, float]] = {}
    for b in _seq(bars_15m):
        t = _start(b)
        if t is None or not day0 <= t < end or t % _QUARTER:
            continue
        hl = _hl(b)
        if hl is not None:
            quarters[t] = hl
    if len(quarters) < _ASIA_MIN_BARS:
        return None
    return max(h for h, _ in quarters.values()), min(l for _, l in quarters.values())


def shared_asia_range(bars, symbol: str, n: int, now: float) -> tuple[float, float] | None:
    """asia_range(bars.closed(symbol, "15m", n, until=now), now), computed once per tail and day and
    shared by every decision of that day that reads the same tail (BarSeries.memo): once the session is
    over, the range depends on that tail and on now's UTC day alone."""
    raw = bars.closed(symbol, "15m", n, until=now)
    s = _secs(now)
    series = _store_series(bars, symbol, "15m")
    if series is None or s is None or s < align(s, "1d") + _ASIA_END:
        return asia_range(raw, now)
    return series.memo(("levels_asia", n), raw, lambda: asia_range(raw, now), align(s, "1d"))


# --- level lists ----------------------------------------------------------------------------------

def _decision_step(tf) -> int:
    if not isinstance(tf, str) or tf not in TF_SECONDS:
        raise ValueError(f"decision_tf must be a fixed-length timeframe {tuple(TF_SECONDS)}, got {tf!r}")
    return TF_SECONDS[tf]


def _lookback_bars(scfg, step: int) -> int:
    """breakout_lookback_h as whole decision bars. A lookback too long to count in bars (it overflows
    a float) is a configuration error like any other bad value, never a crash mid-cycle."""
    try:
        hours = scfg["breakout_lookback_h"]
    except (KeyError, TypeError, IndexError):
        raise ValueError("strategy.breakout_lookback_h is missing") from None
    count = hours * 3600 / step if _num(hours) and hours > 0 else math.nan
    if not math.isfinite(count):
        raise ValueError(f"strategy.breakout_lookback_h must be a number of hours above 0 that can be "
                         f"counted in bars, got {hours!r}")
    return math.floor(count + 1e-9)


def _donchian_before(rows, ref: int, step: int, n: int) -> tuple[float, float] | None:
    """donchian() of the n decision bars that end at `ref`, or None unless every one of them is there:
    a window with a hole could miss the real high or low."""
    lo = ref - n * step
    window = {}
    for b in _seq(rows):
        t = _start(b)
        if t is not None and lo <= t < ref and t % step == 0 and _usable(b):
            window[t] = b
    if len(window) != n:
        return None
    return donchian([window[t] for t in sorted(window)], n)


def breakout_levels(bars: BarStore, symbol: str, now: float, side: str, scfg: dict,
                    decision_tf: str = "5m") -> list[Level]:
    """The levels a breakout on the trigger bar can clear, as they stood when that bar opened, so the
    bar's own prices never move the level it is tested against.

    The trigger bar b is the last decision bar closed by `now` (it opened at align(now) - one bar).
    Long: the highest high of the breakout_lookback_h hours of decision bars before b ("donchian",
    only with every one of those bars present), the prior UTC day's high, today's Asia high once the
    session is over, and the unmitigated 1h pivot highs (3/3) of the last 200 1h bars closed by b's
    open. Short: the mirror lows. Unknown levels are skipped.

    Sorted nearest-first in the breakout direction: ascending for a long, descending for a short;
    equal prices keep the spec's kind order, except that the donchian comes after a named level at
    the same price. signals picks the nearest L with p.c <= L < b.c."""
    long = _is_long(side)
    step = _decision_step(decision_tf)
    n = _lookback_bars(scfg, step)
    s = _secs(now)
    if s is None:
        return []
    ref = align(s, decision_tf) - step
    out: list[Level] = []
    if n >= 1:
        box = _donchian_before(bars.closed(symbol, decision_tf, n, until=ref), ref, step, n)
        if box is not None:
            _add(out, box[0] if long else box[1], "donchian")
    day = prior_day(bars.closed(symbol, "1d", 1, until=ref), ref)
    if day is not None:
        _add(out, day[0] if long else day[1], "prior_day_high" if long else "prior_day_low")
    asia = shared_asia_range(bars, symbol, _DAY // _QUARTER, ref)
    if asia is not None:
        _add(out, asia[0] if long else asia[1], "asia_high" if long else "asia_low")
    for px in _shared_pivots(bars, symbol, "1h", _PIVOTS_1H, ref, "high" if long else "low")[1]:
        _add(out, px, "pivot_1h")
    return _ordered(out, long)


def _forming_at(bars, symbol: str, s: int) -> list:
    """The 1d bars that were forming at `s`: opened before `s` and not closed by then. That is the
    store's forming bar or, for a decision computed after midnight, the day's bar that has closed
    since. Only their opens are read (week_open, month_open), and an open is fixed when its bar begins,
    so a late computation reads what an on-time one did. A bar that opens at `s` is the future even
    once it is in the store: at 00:00 the day's first trade has not happened yet."""
    try:
        series = bars.series(symbol, "1d")
    except (AttributeError, KeyError, TypeError):
        return []
    out = []
    for b in reversed(_seq(getattr(series, "closed", ()))):    # newest first: days from after s come first
        t = _start(b)
        if t is None or t >= s:
            continue
        if tf_end(t, "1d") > s:
            out.append(b)                   # s's own day, closed after s
        break
    cur = getattr(series, "current", None)
    t = None if cur is None else _start(cur)
    if t is not None and t < s:
        out.append(cur)
    return out


def _add_extreme(out: list[Level], hls, long: bool) -> None:
    known = [hl for hl in hls if hl is not None]
    if known:
        if long:
            _add(out, max(h for h, _ in known), "recent_high")
        else:
            _add(out, min(l for _, l in known), "recent_low")


def _intraday(bars, symbol: str, ref: int, decision_tf: str, step: int) -> list:
    """(high, low) of the day's bars before the trigger bar, which opened at `ref`: the 15m bars closed
    by then since 00:00 UTC of ref's day, and the decision bars closed by then that end after the last
    of those quarters (the quarter still open when b opened). On consistent bars that is every decision
    bar of the day before b, read from a bounded tail."""
    day0 = align(ref, "1d")
    m15 = _tail(bars, symbol, "15m", _DAY // _QUARTER, ref)
    hls = [_hl(b) for b in m15 if _start(b) >= day0 and _start(b) % _QUARTER == 0]
    if step < _QUARTER:
        quarter = align(ref, "15m")
        rows = _tail(bars, symbol, decision_tf, _QUARTER // step + 1, ref)
        hls += [_hl(b) for b in rows
                if _start(b) >= day0 and _start(b) % step == 0 and tf_end(_start(b), decision_tf) > quarter]
    return hls


def target_levels(bars: BarStore, symbol: str, now: float, side: str, *,
                  decision_tf: str = "5m") -> list[Level] | None:
    """The levels that can cap a trade's room, from the bars closed by `now` (and the open of the 1d bar
    forming at `now`, even when it has closed since). Long: unmitigated pivot highs (3/3) of the last
    200 closed 1h and the last 100 closed 4h bars, the prior day's and week's highs, the week and month
    opens (listed for both sides), and two recent highs as they stood when the trigger bar b opened
    (the last `decision_tf` bar closed by `now`, so b's own wick never caps its room): the highest high
    of the last 24 1h bars closed by b's open, and of the day's bars before b (the 15m bars closed by
    b's open since 00:00 UTC of b's day, plus the decision bars of the quarter still open; none until a
    decision bar of the day closed before b). Short: the mirror lows and recent_low.

    None when fewer than 200 closed 1h or 100 closed 4h bars exist (room unknown); any other unknown
    level is skipped. Sorted like breakout_levels: ascending for a long, descending for a short."""
    long = _is_long(side)
    step = _decision_step(decision_tf)
    s = _secs(now)
    if s is None:
        return None
    ref = align(s, decision_tf) - step
    pivot = "high" if long else "low"
    h1, pivots_1h = _shared_pivots(bars, symbol, "1h", _PIVOTS_1H, s, pivot)
    h4, pivots_4h = _shared_pivots(bars, symbol, "4h", _PIVOTS_4H, s, pivot)
    if len(h1) < _PIVOTS_1H or len(h4) < _PIVOTS_4H:
        return None
    out: list[Level] = []
    for px in pivots_1h:
        _add(out, px, "pivot_1h")
    for px in pivots_4h:
        _add(out, px, "pivot_4h")
    days = _tail(bars, symbol, "1d", _MONTH_DAYS, s)
    day = prior_day(days, s)
    if day is not None:
        _add(out, day[0] if long else day[1], "prior_day_high" if long else "prior_day_low")
    week = prior_week(bars.closed(symbol, "1w", 1, until=s), s)
    if week is not None:
        _add(out, week[0] if long else week[1], "prior_week_high" if long else "prior_week_low")
    opens = days + _forming_at(bars, symbol, s)
    for tf, kind in (("1w", "week_open"), ("1M", "month_open")):
        _add(out, period_open(opens, s, tf), kind)
    recent = [b for b in h1 if tf_end(_start(b), "1h") <= ref][-_RECENT_1H:]
    _add_extreme(out, [_hl(b) for b in recent], long)
    _add_extreme(out, _intraday(bars, symbol, ref, decision_tf, step), long)
    return _ordered(out, long)


# --- ticks ----------------------------------------------------------------------------------------

def _tick(symbol, scfg) -> float:
    try:
        tick = scfg["tick"][symbol]
    except (KeyError, TypeError, IndexError):
        raise ValueError(f"no tick configured for {symbol!r}") from None
    if not _num(tick) or tick <= 0:
        raise ValueError(f"tick for {symbol!r} must be a number above 0, got {tick!r}")
    return tick


def _places(tick) -> int:
    """Decimal places of a tick as written: 0.01 -> 2, 0.5 -> 1, 1.0 -> 0, 5 -> 0."""
    exponent = Decimal(repr(float(tick))).normalize().as_tuple().exponent
    return max(0, -exponent) if isinstance(exponent, int) else 0


def round_tick(px: float, symbol: str, scfg: dict) -> float:
    """px rounded to the symbol's tick (strategy.tick), then to the tick's decimal places, so it prints
    the way a trader writes it (3456.8, never 3456.8000000000002) and trigger ids stay stable. An exact
    half goes to the even tick (Python's round)."""
    if not _num(px):
        raise ValueError(f"price must be a finite number, got {px!r}")
    tick = _tick(symbol, scfg)
    try:
        units = round(px / tick)
    except OverflowError:
        raise ValueError(f"price {px!r} is out of range for tick {tick!r}") from None
    return float(round(units * tick, _places(tick)))
