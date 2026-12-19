"""Market regime and two guards for the perps desk: trend / range / chop, recent failed breakouts, and
the price shock that stands in for the liquidation-cascade guard (docs/PERPS_SPEC.md 6.3).

Pure functions over closed bars; a bar marked closed=False is still forming and is left out. Too little
or unusable data gives "unknown" or None, never a regime or an all-clear the bars cannot back up.
"""
from __future__ import annotations

import math
from collections import deque

from ctmc.perps.indicators import adx, donchian, efficiency_ratio, wick_profile
from ctmc.perps.models import SIDES

_ADX_PERIOD = 14                    # ADX(14) on 1h: 11 * 14 + 1 = 155 closed bars
_ER_MOVES = 20                      # efficiency ratio of the last 20 15m closes: 21 closed bars
_WICK_BARS = 12                     # mean wick fraction of the last 12 15m bars
_THRESHOLDS = ("trend_adx", "trend_er", "range_adx", "chop_er", "chop_wick")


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


def _int_at_least(x, low: int, name: str) -> int:
    if isinstance(x, bool) or not isinstance(x, int) or x < low:
        raise ValueError(f"{name} must be an int >= {low}, got {x!r}")
    return x


def _closed_tail(bars, k: int) -> list:
    """The last k closed bars, oldest first (fewer when there are not that many)."""
    if bars is None:
        return []
    seq = bars if isinstance(bars, (list, tuple, deque)) else list(bars)
    out = []
    for b in reversed(seq):
        if getattr(b, "closed", True) is False:
            continue
        out.append(b)
        if len(out) >= k:
            break
    out.reverse()
    return out


def _thresholds(rcfg) -> dict[str, float]:
    """The five regime thresholds as floats; a missing or unusable one is a configuration error."""
    out = {}
    for key in _THRESHOLDS:
        try:
            value = rcfg[key]
        except (KeyError, TypeError, IndexError):
            raise ValueError(f"regime setting {key} is missing") from None
        if not _num(value):
            raise ValueError(f"regime setting {key} must be a finite number, got {value!r}")
        out[key] = float(value)
    return out


def _wick_mean(bars) -> float | None:
    """Mean of upper + lower wick fractions; None when any bar's prices are unusable (a broken bar
    must not pass for a bar without wicks)."""
    parts = []
    for b in bars:
        o, h, l, c = (getattr(b, k, None) for k in ("o", "h", "l", "c"))
        if not all(_price(x) for x in (o, h, l, c)) or h < max(o, c) or l > min(o, c):
            return None
        w = wick_profile(b)
        parts.append(w["upper"] + w["lower"])
    if not parts:
        return None
    return math.fsum(parts) / len(parts)


def classify(bars_15m, bars_1h, rcfg: dict) -> str:
    """"trend", "range", "chop" or "unknown". Chop is checked before trend and range.

    Every input must be known (ER of the last 20 15m closes, the wick mean of the last 12 15m bars
    and ADX(14) on 1h); otherwise the regime is "unknown", even when the 15m bars alone look like
    chop, because the context score penalises "unknown" and not "chop" and a regime we know less
    about must never score better."""
    th = _thresholds(rcfg)
    m15 = _closed_tail(bars_15m, _ER_MOVES + 1)
    er = efficiency_ratio([getattr(b, "c", None) for b in m15], _ER_MOVES) if len(m15) > _ER_MOVES else None
    wick = _wick_mean(m15[-_WICK_BARS:]) if len(m15) >= _WICK_BARS else None
    strength = adx(bars_1h, _ADX_PERIOD) if bars_1h is not None else None
    if er is None or wick is None or strength is None:
        return "unknown"
    if er < th["chop_er"] and wick > th["chop_wick"]:
        return "chop"
    if strength >= th["trend_adx"] and er >= th["trend_er"]:
        return "trend"
    if strength < th["range_adx"]:
        return "range"
    return "unknown"


def recent_failed_breakout(bars, side: str, lookback: int = 24, n: int = 12, within: int = 2) -> bool | None:
    """True when, within the last `lookback` closed bars, a bar i closed beyond the extreme of the `n`
    bars before it (above their high for a long, below their low for a short) and one of the next
    `within` bars closed back inside (strictly). Only bars with i + within <= the last index count,
    so a breakout whose follow-through is still open is not judged yet.

    None unless there are lookback + n closed bars: every bar of the lookback window needs its full
    n-bar history, and a shorter history cannot rule a failed breakout out. None also when a bar in
    that window has unusable prices."""
    if side not in SIDES:
        raise ValueError(f"side must be one of {SIDES}, got {side!r}")
    lookback = _int_at_least(lookback, 1, "lookback")
    n = _int_at_least(n, 1, "n")
    within = _int_at_least(within, 1, "within")
    if lookback <= within:
        raise ValueError(f"lookback ({lookback}) must be greater than within ({within})")
    w = _closed_tail(bars, lookback + n)
    if len(w) < lookback + n:
        return None
    cs = []
    for b in w:
        h, l, c = getattr(b, "h", None), getattr(b, "l", None), getattr(b, "c", None)
        if not (_price(h) and _price(l) and _price(c)) or h < l:
            return None
        cs.append(float(c))
    last = len(w) - 1
    for i in range(len(w) - lookback, last - within + 1):
        found = donchian(w[i - n:i], n)
        if found is None:
            return None
        high, low = found
        after = cs[i + 1:i + within + 1]
        if side == "long" and cs[i] > high and any(c < high for c in after):
            return True
        if side == "short" and cs[i] < low and any(c > low for c in after):
            return True
    return False


def price_shock(bars_1m, atr_15m: float | None, mult: float = 2.0, n: int = 5) -> bool | None:
    """|close[-1] - close[-1-n]| >= mult * atr_15m over the last n + 1 closed 1m bars. None when the
    ATR is unknown (or not positive), fewer than n + 1 closed bars exist, or the first or last bar of
    that window has no usable close.

    The window is counted in bars, as the spec words it, not in minutes: missing minutes are not
    filled in, so a gap stretches the window back in time and can hide a shock as well as show one.
    An unfilled gap in the last hour blocks entries by itself (spec 6.6 rule 5, the `gap` flag), so
    for an entry only minutes the venue confirmed empty can stretch it."""
    if not _num(mult) or mult <= 0:
        raise ValueError(f"mult must be a finite number > 0, got {mult!r}")
    n = _int_at_least(n, 1, "n")
    if not _num(atr_15m) or atr_15m <= 0:
        return None
    w = _closed_tail(bars_1m, n + 1)
    if len(w) < n + 1:
        return None
    first, last = getattr(w[0], "c", None), getattr(w[-1], "c", None)
    if not (_price(first) and _price(last)):
        return None
    return abs(last - first) >= mult * atr_15m
