"""Pure indicators over fixed windows, and the seasonal volume baseline (docs/PERPS_SPEC.md 6.2).

Each function takes the window it needs from the END of its input and returns None when there is too
little usable data, so live trading, a backtest and a restart compute the same value from the same
closed bars. None means unknown: it never stands in for zero and never counts as a confirmation.
Bars marked closed=False are not history yet and are left out.
"""
from __future__ import annotations

import math
import statistics
from collections import deque
from datetime import datetime
from itertools import accumulate, islice
from typing import Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ctmc.perps.models import INSUFFICIENT, TrendState

_MAD_SCALE = 1.4826                 # makes the MAD comparable to a standard deviation
_EARLIER_DAY_S = 12 * 3600          # a baseline sample from an earlier day ended at least this long ago


# --- helpers ------------------------------------------------------------------------------------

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


def _int_at_least(x, low: int, name: str) -> int:
    if isinstance(x, bool) or not isinstance(x, int) or x < low:
        raise ValueError(f"{name} must be an int >= {low}, got {x!r}")
    return x


def _seq(values) -> list | tuple | deque:
    return values if isinstance(values, (list, tuple, deque)) else list(values)


def _tail(bars, k: int | None = None) -> list:
    """The last k closed bars (all of them when k is None), oldest first."""
    seq = _seq(bars)
    if type(k) is int and k >= 1:
        # the usual case: the last k bars are all closed, so they are the answer
        if isinstance(seq, deque):
            cand = list(islice(reversed(seq), k))
            cand.reverse()
        else:
            cand = list(seq[-k:])
        if all(getattr(b, "closed", True) is not False for b in cand):
            return cand
    out = []
    for b in reversed(seq):
        if getattr(b, "closed", True) is False:
            continue
        out.append(b)
        if k is not None and len(out) >= k:
            break
    out.reverse()
    return out


def _true_range(prev, bar) -> float:
    """max(h - l, |h - previous close|, |l - previous close|); NaN when a number is unusable."""
    pc, h, l = getattr(prev, "c", None), getattr(bar, "h", None), getattr(bar, "l", None)
    if not (_num(pc) and _num(h) and _num(l)) or h < l:
        return math.nan
    return max(h - l, abs(h - pc), abs(l - pc))


def _rma(xs: list[float], n: int) -> list[float]:
    """Wilder's running average, seeded with the mean of the first n values."""
    s = sum(xs[:n]) / n
    out = [s]
    for x in xs[n:]:
        s = (s * (n - 1) + x) / n
        out.append(s)
    return out


def _flow(bars) -> list[tuple[float, float]] | None:
    """(volume, taker-buy volume) per bar; None when any taker-buy volume is unknown or impossible."""
    rows = []
    for b in bars:
        v, bv = getattr(b, "v", None), getattr(b, "buy_v", None)
        if not (_num(v) and v >= 0 and _num(bv) and 0 <= bv <= v * (1 + 1e-9)):
            return None
        rows.append((float(v), float(min(bv, v))))
    return rows


# --- moving averages and ranges -----------------------------------------------------------------

def _ema_window(values, period: int) -> tuple[int, list[float]] | None:
    """(start index, window) of exactly the last 5 * period values, or None when short or unusable."""
    vals = _seq(values)
    w = 5 * period
    if len(vals) < w:
        return None
    start = len(vals) - w
    win = list(vals)[start:] if isinstance(vals, deque) else list(vals[start:])
    if not all(_num(v) for v in win):
        return None
    return start, win


def ema(values: Sequence[float], period: int) -> list[float | None]:
    """EMA over exactly the last 5 * period values, seeded with the SMA of the first period of them
    (alpha 2 / (period + 1)); earlier positions are None, and all are None with fewer values or an
    unusable value inside the window."""
    period = _int_at_least(period, 1, "period")
    vals = _seq(values)                 # a one-pass iterator can be read only once
    out: list[float | None] = [None] * len(vals)
    found = _ema_window(vals, period)
    if found is None:
        return out
    start, win = found
    k = 2.0 / (period + 1)
    e = sum(win[:period]) / period
    out[start + period - 1] = e
    for i in range(period, len(win)):
        e += k * (win[i] - e)
        out[start + i] = e
    return out


def ema_last(values: Sequence[float], period: int) -> float | None:
    """The last value of ema(values, period), without building the whole list."""
    period = _int_at_least(period, 1, "period")
    found = _ema_window(values, period)
    if found is None:
        return None
    _, win = found
    k = 2.0 / (period + 1)
    e = sum(win[:period]) / period
    for v in win[period:]:
        e += k * (v - e)
    return e


def _ema_last_of(closes: list[float], period: int) -> float | None:
    """ema_last(closes, period) for a list of floats already checked usable: the same steps, without
    checking every value again."""
    w = 5 * period
    if len(closes) < w:
        return None
    win = closes[len(closes) - w:]
    k = 2.0 / (period + 1)
    e = sum(win[:period]) / period
    for v in win[period:]:
        e += k * (v - e)
    return e


def true_ranges(bars) -> list[float]:
    """len(bars) - 1 true ranges, each using the previous close; NaN where a number is unusable."""
    bs = list(_seq(bars))
    return [_true_range(a, b) for a, b in zip(bs, bs[1:])]


def atr(bars, period: int = 14) -> float | None:
    """Wilder's ATR over exactly the last 10 * period true ranges (10 * period + 1 closed bars),
    seeded with the mean of the first period of them."""
    n = _int_at_least(period, 1, "period")
    w = _tail(bars, 10 * n + 1)
    if len(w) < 10 * n + 1:
        return None
    # the true ranges of _true_range, read in one pass; any unusable one makes the ATR unknown
    hs = [getattr(b, "h", None) for b in w]
    ls = [getattr(b, "l", None) for b in w]
    cs = [getattr(b, "c", None) for b in w]
    trs = []
    for i in range(1, len(w)):
        pc, h, l = cs[i - 1], hs[i], ls[i]
        if not (_num(pc) and _num(h) and _num(l)) or h < l:
            return None
        tr = max(h - l, abs(h - pc), abs(l - pc))
        if not math.isfinite(tr):
            return None
        trs.append(tr)
    s = sum(trs[:n]) / n                # _rma(trs, n)[-1] without the list of every step
    for x in trs[n:]:
        s = (s * (n - 1) + x) / n
    return s


def adx(bars, period: int = 14) -> float | None:
    """Wilder's ADX over exactly the last 11 * period + 1 closed bars. DX is 0 when neither side moved."""
    n = _int_at_least(period, 1, "period")
    need = 11 * n + 1
    w = _tail(bars, need)
    if len(w) < need:
        return None
    trs, plus, minus = [], [], []
    for a, b in zip(w, w[1:]):
        tr = _true_range(a, b)
        if not (math.isfinite(tr) and _num(a.h) and _num(a.l)):
            return None
        up, down = b.h - a.h, a.l - b.l
        plus.append(up if up > down and up > 0 else 0.0)
        minus.append(down if down > up and down > 0 else 0.0)
        trs.append(tr)
    dx = []
    for t, p, m in zip(_rma(trs, n), _rma(plus, n), _rma(minus, n)):
        pdi, mdi = (100.0 * p / t, 100.0 * m / t) if t > 0 else (0.0, 0.0)
        dx.append(0.0 if pdi + mdi <= 0 else 100.0 * abs(pdi - mdi) / (pdi + mdi))
    return _rma(dx, n)[-1]


# --- trend --------------------------------------------------------------------------------------

def _trend_closes(bars, fast: int, slow: int) -> tuple[list, list[float]] | None:
    fast = _int_at_least(fast, 1, "fast")
    slow = _int_at_least(slow, 1, "slow")
    if fast >= slow:
        raise ValueError(f"fast ({fast}) must be shorter than slow ({slow})")
    need = 5 * slow + 5
    w = _tail(bars, need)
    if len(w) < need:
        return None
    closes = [getattr(b, "c", None) for b in w]
    if not all(_num(c) for c in closes):
        return None
    return w, [float(c) for c in closes]


def trend_state(bars, tf: str, fast: int = 20, slow: int = 50) -> TrendState:
    """+1 when close > EMA fast > EMA slow and EMA fast rose over the last 5 bars, -1 for the mirror,
    else 0. Strength is |EMA fast - EMA slow| / (2 * ATR(min(14, slow // 2))) clamped to 0..1 (0 when
    flat). Needs 5 * slow + 5 closed bars; with fewer (or an unusable close) the state is unknown."""
    return _trend_state(bars, tf, fast, slow, atr)


def _trend_state(bars, tf: str, fast, slow, atr_of) -> TrendState:
    """trend_state, with the strength's ATR taken from atr_of(window, period): `atr`, or a caller's
    shared copy of the very same value (features keeps one per bar close)."""
    found = _trend_closes(bars, fast, slow)
    if found is None:
        return TrendState(tf, 0, 0.0, INSUFFICIENT)
    w, closes = found
    ef, ef5, es = _ema_last_of(closes, fast), _ema_last_of(closes[:-5], fast), _ema_last_of(closes, slow)
    if ef is None or ef5 is None or es is None:
        return TrendState(tf, 0, 0.0, INSUFFICIENT)
    close = closes[-1]
    direction = 1 if close > ef > es and ef > ef5 else -1 if close < ef < es and ef < ef5 else 0
    strength = 0.0
    if direction:
        a = atr_of(w, min(14, slow // 2))
        if a is not None and a > 0:
            strength = min(1.0, max(0.0, abs(ef - es) / (2.0 * a)))
    return TrendState(tf, direction, strength, "")


def structure(bars, fast: int = 20, slow: int = 50) -> int | None:
    """+1 when EMA fast > EMA slow and EMA slow rose over the last 5 bars, -1 for the mirror, else 0.
    Where the last close sits does not matter, so a pullback below EMA fast keeps its structure."""
    found = _trend_closes(bars, fast, slow)
    if found is None:
        return None
    _, closes = found
    ef, es, es5 = _ema_last_of(closes, fast), _ema_last_of(closes, slow), _ema_last_of(closes[:-5], slow)
    if ef is None or es is None or es5 is None:
        return None
    if ef > es and es > es5:
        return 1
    if ef < es and es < es5:
        return -1
    return 0


# --- volume-weighted prices ---------------------------------------------------------------------

def _priced(b) -> bool:
    """t, h, l, c and v are finite numbers and v >= 0 (a missing field is not usable)."""
    return (_num(getattr(b, "t", None)) and _num(getattr(b, "h", None)) and _num(getattr(b, "l", None))
            and _num(getattr(b, "c", None)) and _num(getattr(b, "v", None)) and b.v >= 0)


def vwap(bars) -> float | None:
    """Typical price (h + l + c) / 3 weighted by volume; None without volume."""
    num, den = [], []
    for b in _tail(bars):
        if _priced(b):
            num.append((b.h + b.l + b.c) / 3.0 * b.v)
            den.append(float(b.v))
    total = math.fsum(den)
    if total <= 0:
        return None
    return math.fsum(num) / total


def rolling_vwap(bars_1m, n: int = 1440, tolerance: int = 10) -> float | None:
    """VWAP of the closed 1m bars that opened in the n minutes ending with the last bar's close; None
    with fewer than n - tolerance such bars (a few venue-empty minutes never make it unknown)."""
    n = _int_at_least(n, 1, "n")
    tolerance = _int_at_least(tolerance, 0, "tolerance")
    bs = [b for b in _tail(bars_1m) if _priced(b)]
    if not bs:
        return None
    end = bs[-1].t + 60
    start = end - 60 * n
    window, newer = [], math.inf
    for b in reversed(bs):
        if b.t < start:
            break
        if b.t < newer:                     # one bar per open time
            window.append(b)
            newer = b.t
    if len(window) < n - tolerance:
        return None
    return vwap(window)


def session_vwap(bars_1m, now: float, min_minutes: int = 240) -> float | None:
    """VWAP of the 1m bars closed since 00:00 UTC of now's day; None until min_minutes have passed.
    Display only."""
    min_minutes = _int_at_least(min_minutes, 0, "min_minutes")
    if not _num(now):
        return None
    day0 = math.floor(now) // 86400 * 86400
    if now - day0 < 60 * min_minutes:
        return None
    return vwap([b for b in _tail(bars_1m) if _priced(b) and day0 <= b.t and b.t + 60 <= now])


# --- swings, flow and shape ---------------------------------------------------------------------

def swing_points(bars, left: int = 2, right: int = 2) -> tuple[list[tuple[int, float]], list[tuple[int, float]]]:
    """Pivot highs and lows as (index in the input list, price). A pivot high is strictly above the
    `left` bars before it and the `right` bars after it; the last `right` closed bars are never pivots
    (not confirmed yet), and a forming bar at the end confirms nothing."""
    left = _int_at_least(left, 1, "left")
    right = _int_at_least(right, 1, "right")
    bs = list(_seq(bars))
    end = len(bs)
    while end and getattr(bs[end - 1], "closed", True) is False:
        end -= 1
    highs: list[tuple[int, float]] = []
    lows: list[tuple[int, float]] = []
    # each bar's high and low read once; an unusable one is None, and it is never a pivot nor beaten
    hs = [getattr(b, "h", None) for b in bs[:end]]
    ls = [getattr(b, "l", None) for b in bs[:end]]
    hs = [h if _num(h) else None for h in hs]
    ls = [x if _num(x) else None for x in ls]
    for i in range(left, end - right):
        h, l = hs[i], ls[i]
        if h is not None:
            for j in (*range(i - left, i), *range(i + 1, i + right + 1)):
                o = hs[j]
                if o is None or not o < h:
                    break
            else:
                highs.append((i, float(h)))
        if l is not None:
            for j in (*range(i - left, i), *range(i + 1, i + right + 1)):
                o = ls[j]
                if o is None or not o > l:
                    break
            else:
                lows.append((i, float(l)))
    return highs, lows


def buy_ratio(bars) -> float | None:
    """sum(buy_v) / sum(v); None if any taker-buy volume is unknown or there is no volume."""
    rows = _flow(_tail(bars))
    if not rows:
        return None
    total = math.fsum(v for v, _ in rows)
    if total <= 0:
        return None
    return math.fsum(bv for _, bv in rows) / total


def cvd_slope(bars) -> float | None:
    """Least-squares slope per bar of cumulative taker delta (2 * buy_v - v), divided by the mean
    volume so symbols compare; None with fewer than 2 bars, unknown flow or no volume."""
    rows = _flow(_tail(bars))
    if rows is None or len(rows) < 2:
        return None
    mean_v = math.fsum(v for v, _ in rows) / len(rows)
    if mean_v <= 0:
        return None
    cum = list(accumulate(2.0 * bv - v for v, bv in rows))
    k = len(cum)
    xbar, ybar = (k - 1) / 2.0, math.fsum(cum) / k
    sxx = math.fsum((i - xbar) ** 2 for i in range(k))
    sxy = math.fsum((i - xbar) * (y - ybar) for i, y in enumerate(cum))
    return sxy / sxx / mean_v


def cvd_divergence(bars, side: str, n: int = 12) -> bool | None:
    """Over the last n bars, split into an earlier half (n // 2 bars) and the rest: for a long, price
    made a lower low than the earlier low while cumulative delta made a higher low; the mirror for a
    short. None with fewer than n bars or any unknown taker flow."""
    if side not in ("long", "short"):
        raise ValueError(f"unknown side {side!r}")
    n = _int_at_least(n, 2, "n")
    w = _tail(bars, n)
    if len(w) < n:
        return None
    rows = _flow(w)
    if rows is None:
        return None
    key = "l" if side == "long" else "h"
    prices = [getattr(b, key, None) for b in w]
    if not all(_num(p) for p in prices):
        return None
    cum = list(accumulate(2.0 * bv - v for v, bv in rows))
    half = n // 2
    if side == "long":
        return min(prices[half:]) < min(prices[:half]) and min(cum[half:]) > min(cum[:half])
    return max(prices[half:]) > max(prices[:half]) and max(cum[half:]) < max(cum[:half])


def wick_profile(bar) -> dict:
    """Upper wick, lower wick and body as fractions of the bar's range (all 0 when the range is 0)."""
    zero = {"upper": 0.0, "lower": 0.0, "body": 0.0}
    o, h, l, c = (getattr(bar, k, None) for k in ("o", "h", "l", "c"))
    if not all(_num(x) for x in (o, h, l, c)) or h <= l:
        return zero
    rng, top, bottom = h - l, max(o, c), min(o, c)

    def part(x: float) -> float:
        return min(1.0, max(0.0, x / rng))

    return {"upper": part(h - top), "lower": part(bottom - l), "body": part(top - bottom)}


def book_imbalance(book, within: float = 0.005) -> float | None:
    """(B - A) / (B + A) of the bid and ask sizes priced within +-`within` of the mid."""
    if not _num(within) or within < 0:
        raise ValueError(f"within must be a fraction >= 0, got {within!r}")
    if book is None:
        return None
    try:
        mid = book.mid
        bids, asks = list(book.bids or ()), list(book.asks or ())
    except (AttributeError, IndexError, TypeError, ValueError, ArithmeticError):
        return None                     # ArithmeticError: a top price no float can hold
    if not _num(mid) or mid <= 0:
        return None
    lo, hi = mid * (1 - within), mid * (1 + within)

    def sizes(rows, near) -> list[float]:
        out = []
        for row in rows:
            try:
                px, sz = row[0], row[1]
            except (IndexError, TypeError, KeyError):
                continue
            if _num(px) and px > 0 and _num(sz) and sz >= 0 and near(px):
                out.append(float(sz))
        return out

    b = math.fsum(sizes(bids, lambda px: px >= lo))
    a = math.fsum(sizes(asks, lambda px: px <= hi))
    if b + a <= 0:
        return None
    return (b - a) / (b + a)


def efficiency_ratio(closes, n: int) -> float | None:
    """|c[-1] - c[-n-1]| / sum of |diff| over the last n moves; 0.0 when the price did not move."""
    n = _int_at_least(n, 1, "n")
    cs = list(_seq(closes))[-(n + 1):]
    if len(cs) < n + 1 or not all(_num(c) for c in cs):
        return None
    path = math.fsum(abs(b - a) for a, b in zip(cs, cs[1:]))
    if path == 0:
        return 0.0
    return abs(cs[-1] - cs[0]) / path


def donchian(bars, n: int) -> tuple[float, float] | None:
    """(highest high, lowest low) of the last n closed bars."""
    n = _int_at_least(n, 1, "n")
    w = _tail(bars, n)
    if len(w) < n:
        return None
    highs, lows = [getattr(b, "h", None) for b in w], [getattr(b, "l", None) for b in w]
    if not all(_num(x) for x in highs + lows):
        return None
    return float(max(highs)), float(min(lows))


def rolling_volume(bars_5m) -> tuple[int, float] | None:
    """(end, summed volume) of the last three closed 5m bars, end = t + 300 of the last; None unless
    they are consecutive and their volumes are known: the 15 minutes that end at the decision."""
    w = _tail(bars_5m, 3)
    if len(w) < 3 or not all(_num(getattr(b, "t", None)) for b in w):
        return None
    last = w[-1].t
    if w[1].t != last - 300 or w[0].t != last - 600:
        return None
    vols = [getattr(b, "v", None) for b in w]
    if not all(_num(v) and v >= 0 for v in vols):
        return None
    return int(last) + 300, math.fsum(vols)


# --- seasonal volume baseline -------------------------------------------------------------------

class VolumeBaseline:
    """Rolling 15-minute volumes per local 5-minute slot of the day (288 slots) and day type, so a
    volume is compared with the same 15 minutes on up to weekday_samples (weekend_samples) earlier
    days. A slot keeps one sample more than that, so today's own sample, stored before the decision
    reads the baseline, never pushes out an earlier day. A sample's day is a weekend day when the local
    date one second before its end is a Saturday or Sunday. On the fall-back DST day the repeated hour
    keeps only its first pass (fold 0); a slot missing on the spring-forward day is simply missing."""

    def __init__(self, tz: str, weekday_samples: int = 10, weekend_samples: int = 8,
                 min_samples: int = 5) -> None:
        if not isinstance(tz, str) or not tz:
            raise ValueError(f"tz must be an IANA time zone name, got {tz!r}")
        try:
            self._zone = ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
            raise ValueError(f"unknown time zone {tz!r}") from exc
        self.tz = tz
        self.weekday_samples = _int_at_least(weekday_samples, 1, "weekday_samples")
        self.weekend_samples = _int_at_least(weekend_samples, 1, "weekend_samples")
        self.min_samples = _int_at_least(min_samples, 1, "min_samples")
        if self.min_samples > min(self.weekday_samples, self.weekend_samples):
            raise ValueError("min_samples must not exceed weekday_samples or weekend_samples")
        self._slots: dict[tuple[bool, int], deque[tuple[float, float]]] = {}

    def _key(self, end_ts: float) -> tuple[bool, int, int] | None:
        """(weekend, slot minute, fold) of a sample ending at end_ts, or None for an unusable time."""
        try:
            local = datetime.fromtimestamp(end_ts, self._zone)
            before = datetime.fromtimestamp(end_ts - 1, self._zone)
        except (OverflowError, OSError, ValueError):
            return None
        return before.weekday() >= 5, (local.hour * 60 + local.minute) // 5 * 5, local.fold

    def add(self, end_ts: float, volume: float) -> None:
        """Store one closed 15-minute volume, once per closed 5m bar, in time order. Volumes that are
        not finite or are negative, and samples not newer than their slot's last, are ignored."""
        if not (_num(end_ts) and _num(volume)) or volume < 0:
            return
        key = self._key(end_ts)
        if key is None or key[2]:
            return
        weekend, slot, _ = key
        dq = self._slots.get((weekend, slot))
        if dq is None:
            dq = deque(maxlen=self._want(weekend) + 1)     # + today's own sample
            self._slots[(weekend, slot)] = dq
        if dq and end_ts <= dq[-1][0]:
            return
        dq.append((float(end_ts), float(volume)))

    def _want(self, weekend: bool) -> int:
        return self.weekend_samples if weekend else self.weekday_samples

    def _earlier(self, end_ts: float) -> list[float]:
        """Volumes of the same slot and day type from up to weekday_samples (weekend_samples) earlier
        days, the newest ones: never the sample at end_ts itself, nothing from later, and not the first
        pass of a repeated fall-back hour on the same day."""
        if not _num(end_ts):
            return []
        key = self._key(end_ts)
        if key is None:
            return []
        dq = self._slots.get(key[:2])
        if not dq:
            return []
        cutoff = end_ts - _EARLIER_DAY_S
        return [v for t, v in dq if t <= cutoff][-self._want(key[0]):]

    def samples(self, end_ts: float) -> int:
        """How many earlier days z(end_ts, ...) would use (min_samples counts these only)."""
        return len(self._earlier(end_ts))

    def z(self, end_ts: float, volume: float) -> float | None:
        """Robust z = (v - median) / (1.4826 * MAD) against the earlier samples. When the MAD is 0 it
        uses the mean and the sample standard deviation (n - 1: the more cautious of the two); None
        when that is 0 too, or with fewer than min_samples samples."""
        if not _num(volume) or volume < 0:
            return None
        xs = self._earlier(end_ts)
        if len(xs) < self.min_samples:
            return None
        med = statistics.median(xs)
        mad = statistics.median([abs(x - med) for x in xs])
        if mad > 0:
            return (volume - med) / (_MAD_SCALE * mad)
        if len(xs) < 2:
            return None
        sd = statistics.stdev(xs)
        if not sd > 0:
            return None
        return (volume - statistics.fmean(xs)) / sd
