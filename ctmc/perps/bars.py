"""Bars for the perps desk: timeframe alignment, the plain derivation and the one-venue BarStore.

Every timeframe is built from 1m bars (and 1w / 1M from 1d bars), so live trading, a backtest and a
restart build the same history (docs/PERPS_SPEC.md 6.1). Nothing here invents a bar: missing minutes
are recorded as gaps and never filled, and a partial first period never enters history.
"""
from __future__ import annotations

import bisect
import math
import statistics
from collections import deque
from dataclasses import replace
from datetime import datetime, timedelta
from itertools import islice
from typing import Sequence

from ctmc.perps.models import TF_SECONDS, TIMEFRAMES, Bar, Trade

DEFAULT_MAXLEN: dict[str, int] = {"1m": 1500, "5m": 2000, "10m": 1000, "15m": 3000, "30m": 1000,
                                  "1h": 1000, "4h": 600, "1d": 800, "1w": 300, "1M": 120}
_FROM_1M = ("5m", "10m", "15m", "30m", "1h", "4h", "1d")   # derived from closed 1m bars
_FROM_1D = ("1w", "1M")                                    # derived from closed 1d bars
_EPOCH = datetime(1970, 1, 1)
_WEEK_SHIFT = 4 * 86400            # 1970-01-05, the first Monday after the epoch, starts a week
_SHORTEST_MONTH = 28 * 86400
_GAP_MEMORY_S = 2 * 86400          # gaps (and confirmed-empty minutes) older than this are forgotten
_MAX_RANGES = 4096                 # hard cap on remembered ranges per symbol (bounded memory)
_SKEW_WINDOW_S = 60.0              # skew is the median over the last minute of trades
_SKEW_SAMPLES = 4096
_FUTURE_TRADE_S = 600.0            # a trade stamped this far after we received it is bad data
_TEXT_LIMIT = 64


# --- time ---------------------------------------------------------------------------------------

def _whole_seconds(ts) -> int:
    """Seconds as an int (floored); untrusted input must be a finite real number."""
    if not _num(ts):
        raise ValueError(f"time must be a finite number of seconds, got {ts!r}")
    return math.floor(ts)


def _check_tf(tf: str) -> None:
    if tf not in TIMEFRAMES:
        raise ValueError(f"unknown timeframe {tf!r}")


def _month_start(year: int, month: int) -> int:
    return (datetime(year, month, 1) - _EPOCH).days * 86400


def _calendar(s: int) -> datetime:
    try:
        return _EPOCH + timedelta(seconds=s)
    except OverflowError as exc:
        raise ValueError(f"time out of range: {s}") from exc


# Bar and trade times the store accepts: from the epoch to the last month whose end is still a date.
# Anything outside is corrupt input, and placing it in its week or month would raise mid-update.
_TS_MIN = 0
_TS_MAX = _month_start(9999, 12)


def align(ts: float, tf: str) -> int:
    """Open time of the `tf` bar that contains `ts`: fixed lengths from the epoch, weeks from Monday
    00:00 UTC, months from the 1st 00:00 UTC."""
    _check_tf(tf)
    s = _whole_seconds(ts)
    if tf == "1M":
        d = _calendar(s)
        return _month_start(d.year, d.month)
    size = TF_SECONDS[tf]
    if tf == "1w":
        return (s - _WEEK_SHIFT) // size * size + _WEEK_SHIFT
    return s // size * size


def tf_end(t: int, tf: str) -> int:
    """Open time of the next bar: the end of the period that contains `t` (a month ends on the 1st of
    the next month by the calendar, never after a fixed number of seconds)."""
    start = align(t, tf)
    if tf == "1M":
        d = _calendar(start)
        return _month_start(d.year + 1, 1) if d.month == 12 else _month_start(d.year, d.month + 1)
    return start + TF_SECONDS[tf]


def _period_floor(tf: str) -> int:
    return TF_SECONDS.get(tf, _SHORTEST_MONTH)


# --- untrusted input ----------------------------------------------------------------------------

def _num(x) -> bool:
    """A finite real number. JSON can hold an int too big for a float: that is not usable either."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return False
    try:
        return math.isfinite(x)
    except OverflowError:
        return False


def _clean_text(s) -> str:
    """A short printable label; anything else from the network becomes ""."""
    if not isinstance(s, str):
        return ""
    return "".join(ch for ch in s if ch.isprintable())[:_TEXT_LIMIT]


def _clean_bar(bar, step: int | None = None) -> Bar | None:
    """Our own trusted copy of a closed bar, or None when its time, prices or volume are unusable.
    A taker-buy volume or trade count that cannot be right becomes unknown (None), never zero."""
    try:
        t, o, h, l, c, v = bar.t, bar.o, bar.h, bar.l, bar.c, bar.v
        buy_v, n, closed, src = bar.buy_v, bar.n, bar.closed, bar.src
    except AttributeError:
        return None
    if not closed or not _num(t) or t != math.floor(t):
        return None
    t = int(t)
    if not _TS_MIN <= t < _TS_MAX or (step is not None and t % step):
        return None
    if not all(_num(x) and x > 0 for x in (o, h, l, c)) or not (_num(v) and v >= 0):
        return None
    if h < max(o, c, l) or l > min(o, c, h):
        return None
    v = float(v)
    if buy_v is not None:
        buy_v = min(float(buy_v), v) if _num(buy_v) and 0 <= buy_v <= v * (1 + 1e-9) else None
    if n is not None:
        n = int(n) if _num(n) and n >= 0 and n == math.floor(n) else None
    return Bar(t, float(o), float(h), float(l), float(c), v, buy_v, n, True, _clean_text(src))


# --- one derived timeframe ----------------------------------------------------------------------

class _Acc:
    """Builds one derived timeframe from its children. A bar closes when the child that completes its
    period arrives, or when a child of a later period (or a later minute) shows the period is over.
    The first period it ever sees is dropped unless its first child opens it, or it starts at or after
    the anchor (the seam: everything from there on is fed whole)."""

    __slots__ = ("tf", "child_len", "cur", "cur_end", "started", "skip_t", "anchor")

    def __init__(self, tf: str, child_len: int | None) -> None:
        self.tf = tf
        self.child_len = child_len          # None: unknown, so no child can prove a period complete
        self.cur: Bar | None = None         # the bar still forming (closed=False)
        self.cur_end = 0
        self.started = False
        self.skip_t: int | None = None      # open time of a dropped partial first period still running
        self.anchor: int | None = None

    def push(self, child: Bar) -> list[Bar]:
        out: list[Bar] = []
        p = align(child.t, self.tf)
        if self.cur is not None:
            if p < self.cur.t:
                return out                  # older than the open bar: its period is gone
            if p > self.cur.t:
                out.append(self._close())
        if self.skip_t is not None:
            if p <= self.skip_t:
                return out
            self.skip_t = None
        if self.cur is None:
            if not self.started:
                self.started = True
                if child.t != p and (self.anchor is None or p < self.anchor):
                    self.skip_t = p         # we did not see this period from its start
                    return out
            self.cur = Bar(p, child.o, child.h, child.l, child.c, child.v, child.buy_v, child.n,
                           False, child.src)
            self.cur_end = tf_end(p, self.tf)
        else:
            cur = self.cur
            if child.h > cur.h:
                cur.h = child.h
            if child.l < cur.l:
                cur.l = child.l
            cur.c = child.c
            cur.v += child.v
            cur.buy_v = None if cur.buy_v is None or child.buy_v is None else cur.buy_v + child.buy_v
            cur.n = None if cur.n is None or child.n is None else cur.n + child.n
            if cur.src != child.src:
                cur.src = ""
        if self.child_len is not None and child.t + self.child_len >= self.cur_end:
            out.append(self._close())
        return out

    def advance(self, t: int) -> list[Bar]:
        """Time `t` has begun, so no child of a period that ended at or before it can arrive."""
        if self.cur is not None and self.cur_end <= t:
            return [self._close()]
        return []

    def _close(self) -> Bar:
        bar = replace(self.cur, closed=True)
        self.cur = None
        return bar


def resample(bars: Sequence[Bar], tf: str, until: float | None = None) -> list[Bar]:
    """The plain derivation of closed `tf` bars from children (for example 10m from 5m), with the live
    rules: forming, malformed and not-newer children are skipped, a partial first period is dropped,
    and a period that is not provably complete at the end is left out. The child length is read from
    the spacing of the children, so a single child never proves a period complete.

    `until` is a time known to have begun (the seam, for a seed): a period that ended at or before it
    is over, so it is closed even when its last child is missing. Without it nothing changes."""
    _check_tf(tf)
    end = None if until is None else _whole_seconds(until)
    kids: list[Bar] = []
    for b in bars:
        cb = _clean_bar(b)
        if cb is not None and (not kids or cb.t > kids[-1].t):
            kids.append(cb)
    step = 0
    for a, b in zip(kids, kids[1:]):
        step = math.gcd(step, b.t - a.t)
    if step > _period_floor(tf):
        return []                           # children longer than the target cannot build it
    acc = _Acc(tf, step or None)
    out: list[Bar] = []
    for kid in kids:
        out.extend(acc.push(kid))
    if end is not None:
        out.extend(acc.advance(end))
    return out


# --- ranges of minutes --------------------------------------------------------------------------

def _add_range(ranges: list[tuple[int, int]], a: int, b: int) -> list[tuple[int, int]]:
    """[a, b) merged into sorted, disjoint ranges."""
    out: list[tuple[int, int]] = []
    placed = False
    for s, e in ranges:
        if e < a:
            out.append((s, e))
        elif b < s:
            if not placed:
                out.append((a, b))
                placed = True
            out.append((s, e))
        else:
            a, b = min(a, s), max(b, e)
    if not placed:
        out.append((a, b))
    return out


def _subtract(ranges: list[tuple[int, int]], a: int, b: int) -> list[tuple[int, int]]:
    """Sorted, disjoint ranges with [a, b) removed."""
    out: list[tuple[int, int]] = []
    for s, e in ranges:
        if e <= a or b <= s:
            out.append((s, e))
            continue
        if s < a:
            out.append((s, a))
        if b < e:
            out.append((b, e))
    return out


# --- series and store ---------------------------------------------------------------------------

class BarSeries:
    """One symbol, one timeframe: closed bars oldest first with strictly increasing open times, in a
    bounded deque, plus the bar still forming."""

    def __init__(self, tf: str, maxlen: int) -> None:
        _check_tf(tf)
        if isinstance(maxlen, bool) or not isinstance(maxlen, int) or maxlen < 1:
            raise ValueError(f"maxlen must be a positive int, got {maxlen!r}")
        self.tf = tf
        self.closed: deque[Bar] = deque(maxlen=maxlen)
        self.current: Bar | None = None
        self.rejected = 0                   # closed bars refused because they were not newer
        self._memo: dict = {}               # name -> (first bar, last bar, length, extra, value): see memo()

    def memo(self, name, window: Sequence[Bar], compute, extra=None):
        """compute() for exactly this window of this series, shared by every caller that asks for the same
        name over the same window (rule 8: computed once per bar close, shared by every book).

        `window` must be a contiguous run of `closed`, as closed(), last() and a slice of either give it
        (or the bars of such a run that pass a fixed test of each bar alone, which the same ends and count
        pin just as well), and compute() must read nothing but that window, constants named in `name`
        and `extra` (any other plain value it reads, compared by equality). Closed bars only ever join at
        the newer end with a later open time (add() refuses the rest), so the first bar, the last bar
        (compared by identity, and kept alive by the entry) and the length pin the window exactly: a new
        bar, a late bar refused, a cleared gap that closes a bar or a new store (a venue switch, a
        restart: new series, empty memo) can never be served an older value. One entry per name, so the
        memo stays as small as the fixed set of names."""
        n = len(window)
        first = window[0] if n else None
        last = window[-1] if n else None
        hit = self._memo.get(name)
        if hit is not None and hit[0] is first and hit[1] is last and hit[2] == n and hit[3] == extra:
            return hit[4]
        value = compute()
        self._memo[name] = (first, last, n, extra, value)
        return value

    def memo_last(self, name, n: int, compute, extra=None):
        """memo(name, self.last(n), lambda: compute(window), extra), with the hit found from the ends of
        `closed` alone, so a call whose window has not changed builds no list."""
        rows = self.closed
        k = min(n, len(rows)) if n > 0 else 0
        first = rows[-k] if k else None
        last = rows[-1] if k else None
        hit = self._memo.get(name)
        if hit is not None and hit[0] is first and hit[1] is last and hit[2] == k and hit[3] == extra:
            return hit[4]
        window = self.last(n)
        value = compute(window)
        self._memo[name] = (first, last, k, extra, value)
        return value

    def add(self, bar: Bar) -> bool:
        """Append a closed bar; False (and counted) if it is still forming or not newer than the last."""
        if getattr(bar, "closed", False) is not True or (self.closed and bar.t <= self.closed[-1].t):
            self.rejected += 1
            return False
        self.closed.append(bar)
        return True

    def last(self, n: int) -> list[Bar]:
        if n <= 0:
            return []
        size = len(self.closed)
        if n >= size:
            return list(self.closed)
        out = list(islice(reversed(self.closed), n))    # from the newer end: no walk over older bars
        out.reverse()
        return out


class _SymbolState:
    __slots__ = ("series", "accs", "forming", "first_ts", "last_ts", "last_closed", "seam", "gaps",
                 "empties", "latest", "skew", "skew_newest")

    def __init__(self, sizes: dict[str, int]) -> None:
        self.series = {tf: BarSeries(tf, sizes[tf]) for tf in TIMEFRAMES}
        self.accs = {tf: _Acc(tf, 60) for tf in _FROM_1M}
        self.accs.update({tf: _Acc(tf, 86400) for tf in _FROM_1D})
        self.forming: Bar | None = None     # the 1m bar our trades are building
        self.first_ts = 0.0                 # venue times of its first and last trade, so o and c follow
        self.last_ts = 0.0                  # trade time even when trades arrive out of order
        self.last_closed: int | None = None
        self.seam: int | None = None
        self.gaps: list[tuple[int, int]] = []
        self.empties: list[tuple[int, int]] = []    # minutes the venue confirmed had no trades
        self.latest: int | None = None              # newest minute seen, for forgetting old ranges
        self.skew: deque[tuple[float, float]] = deque(maxlen=_SKEW_SAMPLES)
        self.skew_newest = -math.inf


class BarStore:
    """All symbols and timeframes of ONE venue. Every call that can close bars returns
    {timeframe: [bars closed in this call]} in timeframe order, each list oldest first."""

    def __init__(self, symbols, venue: str = "", maxlen: dict[str, int] | None = None) -> None:
        sizes = dict(DEFAULT_MAXLEN)
        if maxlen is not None:
            if not isinstance(maxlen, dict):
                raise ValueError("maxlen must map timeframes to positive ints")
            for tf, n in maxlen.items():
                _check_tf(tf)
                if isinstance(n, bool) or not isinstance(n, int) or n < 1:
                    raise ValueError(f"maxlen for {tf} must be a positive int, got {n!r}")
                sizes[tf] = n
        if isinstance(symbols, str):
            symbols = [symbols]
        self.venue = _clean_text(venue)
        self.late_trades = 0
        self.late_bars = 0
        self.foreign = 0
        self.invalid = 0                    # malformed trades and bars that were dropped
        self._state: dict[str, _SymbolState] = {sym: _SymbolState(sizes) for sym in symbols}

    # -- reading --

    def _sym(self, symbol: str) -> _SymbolState:
        try:
            return self._state[symbol]
        except (KeyError, TypeError):
            raise KeyError(f"unknown symbol {symbol!r}") from None

    def series(self, symbol: str, tf: str) -> BarSeries:
        st = self._sym(symbol)
        try:
            return st.series[tf]
        except (KeyError, TypeError):
            raise KeyError(f"unknown timeframe {tf!r}") from None

    def closed(self, symbol: str, tf: str, n: int | None = None, *, until: float | None = None) -> list[Bar]:
        """The last n closed bars (all when n is None), oldest first. With `until`, the last n of the bars
        that had closed by then: the close-time filter comes first and the tail after it, so bars stored
        after `until` (a replay, or a decision computed late) never shorten the window. A bisect on the
        bars' open times finds the cut, so a read stays cheap however much history is kept."""
        s = self.series(symbol, tf)
        if until is None:
            return list(s.closed) if n is None else s.last(n)
        if not _num(until):
            raise ValueError(f"until must be a finite time, got {until!r}")
        rows = s.closed
        if tf == "1M":
            hi = bisect.bisect_right(rows, until, key=lambda b: tf_end(b.t, tf))
        else:
            hi = bisect.bisect_right(rows, until - TF_SECONDS[tf], key=lambda b: b.t)
        k = hi if n is None else min(n, hi)
        if k <= 0:
            return []
        skip = len(rows) - hi                   # walk in from the newer end: the cut is usually near it
        out = list(islice(reversed(rows), skip, skip + k))
        out.reverse()
        return out

    def gaps(self, symbol: str, since: float) -> list[tuple[int, int]]:
        """Unfilled 1m ranges [start, end) that reach past `since` (an unreadable `since` lists all)."""
        st = self._sym(symbol)
        lo = float(since) if _num(since) else -math.inf
        return [(a, b) for a, b in st.gaps if b > lo]

    def skew(self, symbol: str) -> float | None:
        """Median of (receive time - venue time) over the last minute of trades: how far our clock runs
        ahead of the venue's (negative when behind). None without samples."""
        st = self._sym(symbol)
        if not st.skew:
            return None
        return float(statistics.median(d for _, d in st.skew))

    def last_price(self, symbol: str) -> float | None:
        st = self._sym(symbol)
        if st.forming is not None:
            return st.forming.c
        closed = st.series["1m"].closed
        return closed[-1].c if closed else None

    def last_1m(self, symbol: str) -> int | None:
        return self._sym(symbol).last_closed

    # -- feeding --

    def on_trade(self, symbol: str, trade: Trade, recv_ts: float | None = None) -> dict[str, list[Bar]]:
        """Build the forming 1m bar from one trade. A trade in a later minute closes the forming bar
        first; a trade older than the forming bar, the last closed minute or the seam is late."""
        st = self._sym(symbol)
        ts, px, sz = getattr(trade, "ts", None), getattr(trade, "px", None), getattr(trade, "sz", None)
        if not (_num(ts) and _TS_MIN <= ts < _TS_MAX and _num(px) and px > 0 and _num(sz) and sz > 0):
            self.invalid += 1
            return {}
        recv = float(recv_ts) if _num(recv_ts) else None
        if recv is not None and ts > recv + _FUTURE_TRADE_S:
            self.invalid += 1               # stamped far in our future: it would make every trade late
            return {}
        source = _clean_text(getattr(trade, "source", ""))
        if self.venue and source and source != self.venue:
            self.foreign += 1
            return {}
        if recv is not None:
            self._skew_sample(st, recv, recv - ts)
        m = math.floor(ts) // 60 * 60
        if self._late(st, m):
            self.late_trades += 1
            return {}
        px, sz = float(px), float(sz)
        side = getattr(trade, "side", None)
        buy = sz if side == "long" else 0.0 if side == "short" else None
        out: dict[str, list[Bar]] = {}
        if st.forming is not None and m > st.forming.t:
            self._close_forming(st, out)
        f = st.forming
        if f is None:
            self._new_minute(st, m, out)
            st.forming = Bar(m, px, px, px, px, sz, buy, 1, False, self.venue or source)
            st.first_ts = st.last_ts = ts
        else:
            if px > f.h:
                f.h = px
            if px < f.l:
                f.l = px
            if ts < st.first_ts:
                f.o, st.first_ts = px, ts
            if ts >= st.last_ts:
                f.c, st.last_ts = px, ts
            f.v += sz
            f.n = (f.n or 0) + 1
            f.buy_v = None if f.buy_v is None or buy is None else f.buy_v + buy
        self._sync(st)
        return self._result(out)

    def on_bar_1m(self, symbol: str, bar: Bar) -> dict[str, list[Bar]]:
        """A complete 1m bar from the venue. For the forming minute it replaces our partial bar; for a
        later minute the forming bar closes first; at or before the last closed minute, before the
        forming bar or before the seam it is late and ignored."""
        st = self._sym(symbol)
        cb = _clean_bar(bar, 60)
        if cb is None:
            self.invalid += 1
            return {}
        if self.venue and cb.src and cb.src != self.venue:
            self.foreign += 1
            return {}
        if self.venue:
            cb.src = self.venue
        if self._late(st, cb.t):
            self.late_bars += 1
            return {}
        out: dict[str, list[Bar]] = {}
        if st.forming is not None and cb.t == st.forming.t:
            st.forming = None               # the venue's complete bar wins over our partial one
        else:
            if st.forming is not None:
                self._close_forming(st, out)
            self._new_minute(st, cb.t, out)
        self._commit_1m(st, cb, out)
        self._sync(st)
        return self._result(out)

    def flush(self, symbol: str, now: float, grace_s: float = 2.0) -> dict[str, list[Bar]]:
        """Close the forming 1m bar once its minute is over on the venue's clock plus a grace period,
        so decisions happen on time even when no trade lands right at the boundary."""
        st = self._sym(symbol)
        if st.forming is None or not _num(now) or not _num(grace_s):
            return {}
        if now - (self.skew(symbol) or 0.0) < tf_end(st.forming.t, "1m") + grace_s:
            return {}
        out: dict[str, list[Bar]] = {}
        self._close_forming(st, out)
        self._sync(st)
        return self._result(out)

    def seed(self, symbol: str, tf: str, bars: Sequence[Bar], until: int) -> int:
        """Load closed history up to the seam `until`; returns how many bars were accepted. Bars that
        are not aligned, end after the seam, repeat or go back in time are skipped. Seeding 1d also
        builds and closes the whole weeks and months and primes the ones in progress."""
        st = self._sym(symbol)
        if tf in _FROM_1D:
            raise ValueError(f"{tf} bars are built from 1d bars; seed 1d instead")
        _check_tf(tf)
        if not _num(until):
            raise ValueError(f"until must be a finite time, got {until!r}")
        until = math.floor(until)
        series = st.series[tf]
        last = series.closed[-1].t if series.closed else None
        accepted: list[Bar] = []
        for b in bars:
            cb = _clean_bar(b)
            if cb is None:
                if getattr(b, "closed", True) is not False:
                    self.invalid += 1
                continue
            if self.venue and cb.src and cb.src != self.venue:
                self.foreign += 1
                continue
            if cb.t != align(cb.t, tf) or tf_end(cb.t, tf) > until or (last is not None and cb.t <= last):
                continue
            if self.venue:
                cb.src = self.venue
            series.add(cb)
            last = cb.t
            accepted.append(cb)
        sink: dict[str, list[Bar]] = {}
        if tf == "1m" and accepted and (st.last_closed is None or accepted[-1].t > st.last_closed):
            st.last_closed = accepted[-1].t
        if tf == "1d":
            for day in accepted:
                for up in _FROM_1D:
                    for done in st.accs[up].push(day):
                        self._commit(st, up, done, sink)
            for up in _FROM_1D:
                for done in st.accs[up].advance(until):
                    self._commit(st, up, done, sink)
        st.seam = until if st.seam is None else max(st.seam, until)
        for acc in st.accs.values():
            if not acc.started:
                acc.anchor = st.seam        # periods from the seam on are fed whole from 1m bars
        self._sync(st)
        return len(accepted)

    def clear_gap(self, symbol: str, start: int, end: int) -> dict[str, list[Bar]]:
        """The venue confirmed the whole minutes in [start, end) had no trades: they stop being a gap
        (now or when the next bar arrives) and no bar is created for them.

        A derived period (5m and up) whose last minute this confirms is complete once every minute
        after its newest bar is known to be empty, so it closes now instead of when a later minute
        begins: a decision bar whose last minute had no trades closes at its boundary, live and in a
        backtest. The bars closed here are returned like on_bar_1m's ({} when none). A period with a
        minute that is neither in a bar nor confirmed empty, or whose minute is still forming, waits
        for a later minute as before: closing it now would hide that minute, whose gap is recorded
        only when a later minute begins."""
        st = self._sym(symbol)
        if not (_num(start) and _num(end)):
            return {}
        a = -(-math.ceil(start) // 60) * 60
        b = math.floor(end) // 60 * 60
        if b <= a:
            return {}
        st.gaps = _subtract(st.gaps, a, b)
        st.empties = _add_range(st.empties, a, b)
        self._forget(st)
        out: dict[str, list[Bar]] = {}
        if st.forming is None:
            for tf in _FROM_1M + _FROM_1D:              # 1d first: a day it closes may complete a week
                acc = st.accs[tf]
                if acc.cur is None or not a < acc.cur_end <= b:
                    continue
                covered = self._covered_until(st, tf)
                if covered is None or (covered < acc.cur_end and self._minus_empties(st, covered, acc.cur_end)):
                    continue
                for done in acc.advance(acc.cur_end):
                    self._commit(st, tf, done, out)
        self._sync(st)
        return self._result(out)

    # -- internals --

    @staticmethod
    def _late(st: _SymbolState, t: int) -> bool:
        return ((st.seam is not None and t < st.seam)
                or (st.last_closed is not None and t <= st.last_closed)
                or (st.forming is not None and t < st.forming.t))

    def _skew_sample(self, st: _SymbolState, recv: float, delta: float) -> None:
        st.skew.append((recv, delta))
        if recv > st.skew_newest:
            st.skew_newest = recv
        cutoff = st.skew_newest - _SKEW_WINDOW_S
        while st.skew and st.skew[0][0] < cutoff:
            st.skew.popleft()

    def _close_forming(self, st: _SymbolState, out: dict[str, list[Bar]]) -> None:
        bar = replace(st.forming, closed=True)
        st.forming = None
        self._commit_1m(st, bar, out)

    def _new_minute(self, st: _SymbolState, m: int, out: dict[str, list[Bar]]) -> None:
        """Minute `m` has begun: record the whole minutes missing before it, then close every derived
        period that ended by `m`."""
        ref = None if st.last_closed is None else st.last_closed + 60
        if st.seam is not None:
            seam = -(-st.seam // 60) * 60
            ref = seam if ref is None else max(ref, seam)
        if ref is not None and m > ref:
            for a, b in self._minus_empties(st, ref, m):
                st.gaps = _add_range(st.gaps, a, b)
        if st.latest is None or m > st.latest:
            st.latest = m
        self._forget(st)
        for tf in _FROM_1M + _FROM_1D:
            for done in st.accs[tf].advance(m):
                self._commit(st, tf, done, out)

    @staticmethod
    def _covered_until(st: _SymbolState, tf: str) -> int | None:
        """Where the newest child of `tf`'s open period ends (the newest 1m bar, or the newest day for
        weeks and months): no bar covers the minutes from there to the end of the period."""
        if tf in _FROM_1D:
            days = st.series["1d"].closed
            return days[-1].t + 86400 if days else None
        return None if st.last_closed is None else st.last_closed + 60

    @staticmethod
    def _minus_empties(st: _SymbolState, a: int, b: int) -> list[tuple[int, int]]:
        pieces = [(a, b)]
        for s, e in st.empties:
            if e <= a or b <= s:
                continue
            pieces = [r for p in pieces for r in _subtract([p], s, e)]
        return pieces

    @staticmethod
    def _forget(st: _SymbolState) -> None:
        if st.latest is not None:
            cutoff = st.latest - _GAP_MEMORY_S
            st.gaps = [r for r in st.gaps if r[1] > cutoff]
            st.empties = [r for r in st.empties if r[1] > cutoff]
        del st.gaps[:-_MAX_RANGES]
        del st.empties[:-_MAX_RANGES]

    def _commit_1m(self, st: _SymbolState, bar: Bar, out: dict[str, list[Bar]]) -> None:
        if not st.series["1m"].add(bar):
            self.late_bars += 1
            return
        st.last_closed = bar.t
        out.setdefault("1m", []).append(bar)
        for tf in _FROM_1M:
            for done in st.accs[tf].push(bar):
                self._commit(st, tf, done, out)

    def _commit(self, st: _SymbolState, tf: str, bar: Bar, out: dict[str, list[Bar]]) -> None:
        if not st.series[tf].add(bar):
            self.late_bars += 1             # a derived bar not newer than seeded history: dropped
            return
        out.setdefault(tf, []).append(bar)
        if tf == "1d":
            for up in _FROM_1D:
                for done in st.accs[up].push(bar):
                    self._commit(st, up, done, out)

    @staticmethod
    def _sync(st: _SymbolState) -> None:
        st.series["1m"].current = st.forming
        for tf, acc in st.accs.items():
            st.series[tf].current = acc.cur

    @staticmethod
    def _result(out: dict[str, list[Bar]]) -> dict[str, list[Bar]]:
        return {tf: out[tf] for tf in TIMEFRAMES if out.get(tf)}
