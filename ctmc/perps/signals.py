"""The owner's method made explicit (docs/PERPS_SPEC.md 6.7): the four triggers on the last closed
decision bar, the stops per basis, the room to the next level, six score components, the blockers, and
the per-book filter passes_variant.

Pure: everything comes from the Snapshot and the closed bars in the BarStore, so the live engine, a
backtest and a restart find the same setups at the same bars. A window with a missing bar is unknown and
is never filled with an invented bar. An unknown input never crashes and never scores: it earns nothing,
and a penalty that depends on it applies in full. Reasons and blockers are plain English for the owner,
who reads them in Telegram.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ctmc.perps.bars import BarSeries, BarStore, align, tf_end
from ctmc.perps.indicators import adx, buy_ratio, cvd_divergence, ema_last, swing_points, wick_profile
from ctmc.perps.levels import (Level, breakout_levels, prior_day, round_tick, shared_asia_range,
                               target_levels)
from ctmc.perps.models import (FILTER_BLOCKERS, SAFETY_BLOCKERS, SETUP_KINDS, SIDES, SWING_TFS, TF_SECONDS, Reject,
                               Setup, Snapshot, TrendState, sign)
from ctmc.perps.regime import recent_failed_breakout
from ctmc.perps.risk import stop_floor

# Blockers are listed (and checked by passes_variant) in the spec's order.
_SAFETY_ORDER = ("price_unknown", "stale", "not_ready", "coverage", "room_unknown", "event", "cascade",
                 "security", "no_stop")
_FILTER_ORDER = ("bias", "leader", "structure", "daily", "regime", "extension", "chase", "funding")
_COMPONENTS = ("trend", "setup", "flow", "participation", "positioning", "context")
_STALE_WORDS = {"trades": "trades", "bar_1m": "1m bars", "gap": "a hole in the 1m bars",
                "venue_switch": "the bar venue just switched"}
_BREAKOUT_KINDS = ("breakout", "donchian", "reentry")
_FLOW_KINDS = _BREAKOUT_KINDS + tuple(SWING_TFS)  # kinds whose flow is the 15m taker ratio and the CVD slope
_VOLUME_KINDS = ("breakout", "donchian", "reclaim")
_LEVEL_BONUS = frozenset({"prior_day_high", "prior_day_low", "pivot_1h"})
_DEFAULT_KINDS = ("breakout", "pullback", "reclaim")
_DEFAULT_ALLOWED = {"breakout": ["trend"], "pullback": ["trend"], "reclaim": ["trend", "range"],
                    "donchian": ["trend", "range"]}
_BASES = ("15m", "5m")          # the stop bases of every kind but the long-hold ones, the default first
_SWING_LOOKBACK = {"swing": 30, "swing1h": 120}     # a long-hold kind's window when its setting is absent: five days
_SWING_GRACE_S = 300            # a long-hold trigger is read on the decision bars this long after its bar's close
_ROOM_UNKNOWN = "room unknown: not enough history for the levels ahead"
_EVENT_UNKNOWN = "event calendar unknown: no new entries until it is known"
_EVENT_TAIL = "no new entries around high-impact releases"

_QUARTER = 900                  # one 15m bar
_FAILED_LOOKBACK, _FAILED_N = 24, 12     # regime.recent_failed_breakout defaults: 36 bars in all
_CVD_BARS = 12                  # indicators.cvd_divergence default window
_VOLUME_BARS = 20               # "the mean volume of the 20 bars before" b
_DIP_BARS, _PRE_DIP_BARS = 3, 12
_EMA_FAST, _EMA_SLOW = 20, 50
_EMA_BARS = 5 * _EMA_SLOW       # ema_last reads exactly 5 x period closes
_SWING_BARS, _SWING_SIDE = 192, 2        # the latest confirmed 15m swing, as exit_inputs finds it (6.6)
_ASIA_BARS = 96                 # a day of 15m bars holds today's Asia session (00:00-08:00 UTC)
_ADX_PERIOD = 14
_ADX_BARS = 11 * _ADX_PERIOD + 1
_WICK_VOLUME = 1.5              # a rejection wick confirms a reclaim only on this multiple of normal volume
_FLAT_OI = 0.003                # |oi_change_1h| under this is neutral
_FLAT_FUNDING = 0.0001          # |funding_8h| at or under this is not crowded at all
_WIDEN_STEPS = 64               # float steps a floored stop may take to land on or beyond the floor
_TITLE_LIMIT = 80
_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_PACIFIC = "America/Los_Angeles"         # named "PT", as the owner reads Pacific time


# --- small helpers --------------------------------------------------------------------------------

def _num(x) -> float | None:
    """x as a float when it is a finite real number, else None. bool is not a number here, and an int too
    large for a float (JSON keeps long digit runs as int) is unusable too."""
    if type(x) is float:                # the common case, decided exactly as below without the checks
        return x if math.isfinite(x) else None
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    try:
        return float(x) if math.isfinite(x) else None
    except OverflowError:
        return None


def _keep(x):
    """x unchanged when it is a finite number (a count stays an int in the journal), else None."""
    return x if _num(x) is not None else None


def _pos(x) -> float | None:
    v = _num(x)
    return v if v is not None and v > 0 else None


def _ratio(x) -> float | None:
    v = _num(x)
    return v if v is not None and 0.0 <= v <= 1.0 else None


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if x < lo else hi if x > hi else x


def _map(x) -> Mapping:
    return x if isinstance(x, Mapping) else {}


def _items(x) -> list:
    """A list from a list-like input; a lone string is one item, anything else is none."""
    if isinstance(x, str):
        return [x]
    return list(x) if isinstance(x, (list, tuple, set, frozenset)) else []


def _sgn(x: float) -> int:
    return (x > 0) - (x < 0)


def _direction(x) -> int | None:
    """A +1 / 0 / -1 direction from an int (structure_15m); anything else is unknown."""
    if isinstance(x, bool) or not isinstance(x, int):
        return None
    return _sgn(x)


def _trend_dir(t) -> int | None:
    """The direction of a known TrendState, else None (missing, malformed or too little history)."""
    if not isinstance(t, TrendState) or not t.known or isinstance(t.direction, bool) \
            or not isinstance(t.direction, int):
        return None
    return _sgn(t.direction)


def _trend_strength(t) -> float | None:
    return _num(t.strength) if _trend_dir(t) is not None else None


def _tf_len(tf) -> int:
    if tf == "1M":
        return 31 * 86400
    return TF_SECONDS.get(tf, 0) if isinstance(tf, str) else 0


def _floor1(x: float) -> float:
    """Room shown rounded down to 0.1 R, so a 1.97R setup never reads as the 2.0R it does not have."""
    return math.floor(x * 10) / 10 if math.isfinite(x) else x


def _pct(f: float) -> str:
    """A funding rate in percent per 8 h, as a trader writes it: +0.004, +0.12, -0.05."""
    text = f"{f * 100:+.3f}".rstrip("0")
    return text + "0" if text.endswith(".") else text


def _places(tick) -> int:
    exponent = Decimal(repr(float(tick))).normalize().as_tuple().exponent
    return max(0, -exponent) if isinstance(exponent, int) else 0


def _fmt_px(px, symbol, scfg) -> str:
    """A price at the symbol's tick with thousands separators (98,450 for BTC, 142.35 for SOL)."""
    try:
        rounded = round_tick(px, symbol, scfg)
        places = _places(scfg["tick"][symbol])
    except (ValueError, KeyError, TypeError, IndexError):
        value = _num(px)
        return "unknown" if value is None else f"{value:,.2f}"
    return f"{rounded:,.{places}f}"


def _cfg_num(cfg, key: str, default: float) -> float:
    value = _map(cfg).get(key, default)
    v = _num(value)
    if v is None:
        raise ValueError(f"strategy.{key} must be a finite number, got {value!r}")
    return v


def _zone(tz) -> ZoneInfo | None:
    """The volume baseline's zone, or None. A name the calendar cannot read is refused when the strategy
    is built, not at the first setup hours later."""
    if tz is None:
        return None
    if not isinstance(tz, str) or not tz:
        raise ValueError(f"tz must be an IANA time zone name, got {tz!r}")
    try:
        return ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise ValueError(f"unknown time zone {tz!r}") from exc


def _slot_name(end: int, zone: ZoneInfo, tz: str) -> str | None:
    """'a Tuesday 09:00 PT': the volume baseline's slot of the 15 minutes that end at `end`, named by the
    day of their last second (the baseline sorts weekdays from weekends by it) and the local time they
    end, which reads 24:00 at the end of that day. None when the calendar cannot place the time."""
    try:
        local = datetime.fromtimestamp(end, zone)
        day = datetime.fromtimestamp(end - 1, zone)
    except (OverflowError, OSError, ValueError):
        return None
    clock = "24:00" if local.date() != day.date() else f"{local.hour:02d}:{local.minute:02d}"
    abbr = "PT" if tz == _PACIFIC else (local.tzname() or tz)
    return f"a {_DAYS[day.weekday()]} {clock} {abbr}"


def _or(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " or " + names[-1]


def _bar_time(b) -> int | None:
    t = getattr(b, "t", None)
    v = _num(t)
    return int(v) if v is not None and v == math.floor(v) else None


def _bar_ok(b) -> bool:
    """A closed bar whose prices and volume are usable (the BarStore only keeps such bars; this guards
    against a store fed something else)."""
    if getattr(b, "closed", True) is False:
        return False
    o, h, l, c = (_pos(getattr(b, k, None)) for k in ("o", "h", "l", "c"))
    v = _num(getattr(b, "v", None))
    if None in (o, h, l, c) or v is None or v < 0:
        return False
    return l <= min(o, c) and h >= max(o, c)


def _mean_v(bars: list) -> float | None:
    """Mean volume of a complete window; None when it is empty or every bar traded nothing."""
    if not bars:
        return None
    mean = math.fsum(b.v for b in bars) / len(bars)
    return mean if mean > 0 else None


def _floored(s: int, entry: float, stop: float, floor: float) -> float:
    """`stop` moved out to `floor` from entry when it is closer, never in. The float steps make sure
    rounding never leaves it short of the floor (as risk.widen_stop does)."""
    if s * (entry - stop) >= floor:
        return stop
    out = entry - s * floor
    for _ in range(_WIDEN_STEPS):
        if s * (entry - out) >= floor:
            break
        out = math.nextafter(out, -s * math.inf)
    return out


def _bases(kind: str) -> tuple[str, ...]:
    """The stop bases a setup of this kind carries, the default first."""
    return (SWING_TFS[kind],) if kind in SWING_TFS else _BASES


def _whole_bars(scfg, key: str, default: int) -> int:
    value = _map(scfg).get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"strategy.{key} must be a whole number of bars >= 1, got {value!r}")
    return value


def _lookback_bars(scfg, step: int) -> int:
    """strategy.breakout_lookback_h as whole decision bars, counted as levels.breakout_levels counts them,
    so the base is judged on exactly the bars that made the Donchian level."""
    hours = _map(scfg).get("breakout_lookback_h", 4)
    count = hours * 3600 / step if _num(hours) is not None and hours > 0 else math.nan
    if not math.isfinite(count):
        raise ValueError(f"strategy.breakout_lookback_h must be a number of hours above 0, got {hours!r}")
    return math.floor(count + 1e-9)


# --- one evaluation ---------------------------------------------------------------------------------

@dataclass
class _Trigger:
    kind: str
    level: float                    # Setup.level: the level broken or reclaimed, or the pullback low / high
    level_kind: str
    sweep: float | None = None      # reclaim: the sweep's extreme; reentry: the shakeout's
    cvd: bool | None = None         # reclaim: CVD divergence (None = taker flow unknown)
    spike: bool | None = None       # reclaim: liquidation spike (None = no liquidation feed)
    spike_mult: float | None = None
    ref_name: str = ""              # pullback: the level the dip touched
    wick: str = ""                  # reclaim: the timeframe whose rejection wick on volume confirmed it


class _Ctx:
    """What one evaluate() call reads. Each piece is computed at most once, and only when a trigger or a
    setup needs it, so a decision bar where nothing fires stays cheap."""

    def __init__(self, strat: Strategy, snap: Snapshot, bars: BarStore, ts: int) -> None:
        self.strat = strat
        self.snap = snap
        self.bars = bars
        self.symbol = snap.symbol
        self.D = strat.decision_tf
        self.step = strat.step
        self.ts = ts                                # the decision time, aligned to the decision timeframe
        self.bt = ts - strat.step                   # open of b, the last decision bar closed by ts
        self.ts_setup = tf_end(self.bt, self.D)
        self.dmap: dict[int, object] = {}
        # every read takes the bars closed by ts first and its tail after, so bars the store holds
        # from after ts (a replay, or a decision computed late) never shorten a window
        for b in bars.closed(self.symbol, self.D, strat.need, until=ts):
            t = _bar_time(b)
            if t is not None and t <= self.bt and align(t, self.D) == t and _bar_ok(b):
                self.dmap[t] = b
        self.b = self.dmap.get(self.bt)
        self.p = self.dmap.get(self.bt - self.step)
        atr = _map(snap.atr)
        self.atr15 = _pos(atr.get("15m"))
        self.atr1h = _pos(atr.get("1h"))
        self.atrs = atr                             # every timeframe's, as the snapshot gave them
        self.atrD = _pos(atr.get(self.D))
        self.price = _pos(snap.price)
        self.vwap = _pos(snap.vwap_24h)
        self.trends = _map(snap.trends)
        self.flow = _map(snap.flow)
        self.liq = _map(snap.liq)
        self._memo: dict = {}

    def _cached(self, key, make):
        if key not in self._memo:
            self._memo[key] = make()
        return self._memo[key]

    def _shared(self, tf: str, name, raw: list, make, extra=None):
        """make() once per store tail `raw` of `tf`, shared by later decisions over the same tail
        (BarSeries.memo); make() may read only that tail, constants named in `name` and `extra`. A store
        that is not a real BarStore gets make() every time."""
        try:
            series = self.bars.series(self.symbol, tf)
        except (AttributeError, KeyError, TypeError):
            series = None
        if not isinstance(series, BarSeries):
            return make()
        return series.memo(name, raw, make, extra)

    @property
    def _m15_raw(self) -> list:
        """The store's last _EMA_BARS 15m bars closed by the decision time, as it gives them."""
        return self._cached("m15_raw", lambda: self.bars.closed(self.symbol, "15m", _EMA_BARS, until=self.ts))

    def window(self, end: int, n: int) -> list | None:
        """The n decision bars that end with the one opening at `end`, oldest first; None when any of
        them is missing (a hole is never bridged)."""
        rows = [self.dmap.get(end - i * self.step) for i in range(n - 1, -1, -1)]
        return None if n < 1 or any(b is None for b in rows) else rows

    def swing_window(self, kind: str) -> list | None:
        """A long-hold kind's bar (4h for swing, 1h for swing1h) that closed at its last boundary and the
        kind's lookback of bars before it, oldest first. None when that boundary is more than the grace
        behind the decision, when the bar has not closed, or when any bar of the window is missing (a hole
        is never bridged)."""
        def make():
            tf = SWING_TFS[kind]
            end = align(self.ts, tf)
            if self.ts - end > _SWING_GRACE_S:
                return None
            n, step = self.strat.swing_lookbacks[kind] + 1, TF_SECONDS[tf]
            rows = self.bars.closed(self.symbol, tf, n, until=end)
            if len(rows) != n:
                return None
            for i, b in enumerate(rows):
                if _bar_time(b) != end - (n - i) * step or not _bar_ok(b):
                    return None
            return rows
        return self._cached(("swing_window", kind), make)

    @property
    def m15(self) -> list:
        """The 15m bars closed by the decision time, as stored (the EMAs read their tail like
        indicators.structure does)."""
        def make():
            rows = []
            for b in self._m15_raw:     # each closed by the decision time: the store cut the tail there
                t = _bar_time(b)
                if t is not None and t % _QUARTER == 0 and t + _QUARTER <= self.ts and _bar_ok(b):
                    rows.append(b)
            return rows
        return self._cached("m15", lambda: list(self._shared("15m", ("signals_m15", _EMA_BARS),
                                                             self._m15_raw, make)))

    @property
    def m15_map(self) -> dict:
        return self._cached("m15_map", lambda: {b.t: b for b in self.m15})

    def ema(self, period: int) -> float | None:
        return self._cached(("ema", period), lambda: self._shared(
            "15m", ("signals_ema", period), self._m15_raw, lambda: ema_last([b.c for b in self.m15], period)))

    def swing(self, side: str, until: int) -> float | None:
        """The latest confirmed 15m swing low (long) or high (short) among the 15m bars closed by `until`."""
        def shared():
            rows = [b for b in self.m15 if b.t + _QUARTER <= until][-_SWING_BARS:]

            def make():
                highs, lows = swing_points(rows, _SWING_SIDE, _SWING_SIDE)
                found = lows if side == "long" else highs
                return found[-1][1] if found else None
            # rows are the bars of one stretch of the store that pass a test of each bar alone (_bar_ok and
            # the alignment), so their first and last bar and their count pin them as exactly as a tail
            return self._shared("15m", ("signals_swing", side), rows, make)
        return self._cached(("swing", side, until), shared)

    @property
    def m5(self) -> list:
        """The last 192 usable 5m bars closed by the decision time."""
        return self._cached("m5", lambda: [b for b in self.bars.closed(self.symbol, "5m", _SWING_BARS, until=self.ts)
                                           if _bar_time(b) is not None and _bar_ok(b)])

    def swing_5m(self, side: str, until: int) -> float | None:
        """The latest confirmed 5m swing low (long) or high (short) among the 5m bars closed by `until`."""
        highs, lows = swing_points([b for b in self.m5 if b.t + 300 <= until], _SWING_SIDE, _SWING_SIDE)
        found = lows if side == "long" else highs
        return found[-1][1] if found else None

    def last_bar(self, tf: str):
        """The 5m or 15m bar that closed at the newest boundary by the decision time, or None."""
        step = TF_SECONDS[tf]
        t = align(self.ts, tf) - step
        if tf == "15m":
            return self.m15_map.get(t)
        return next((b for b in reversed(self.m5) if b.t == t), None)

    def rejection_wick(self, side: str, share: float, sweep: float) -> str:
        """The timeframe (the decision bar's, else 5m) of a bar that made the sweep's extreme and was thrown
        back: a wick of at least `share` of its range, on 1.5x the mean volume of its 20 bars before. ""
        when neither did, or when that volume is not known."""
        end, k = ("lower", "l") if side == "long" else ("upper", "h")
        if getattr(self.b, k) == sweep and wick_profile(self.b)[end] >= share \
                and self.mean20 is not None and self.b.v >= _WICK_VOLUME * self.mean20:
            return self.D
        bar = self.last_bar("5m")
        if self.D != "1m" or bar is None or getattr(bar, k) != sweep or wick_profile(bar)[end] < share:
            return ""
        before = [b for b in self.m5 if bar.t - _VOLUME_BARS * 300 <= b.t < bar.t]
        mean = _mean_v(before) if len(before) == _VOLUME_BARS else None
        return "5m" if mean is not None and bar.v >= _WICK_VOLUME * mean else ""

    @property
    def adx_1h(self) -> float | None:
        def make_shared():
            raw = self.bars.closed(self.symbol, "1h", _ADX_BARS, until=self.ts)

            def make():
                rows = [b for b in raw      # each closed by the decision time: the store cut the tail there
                        if _bar_time(b) is not None and tf_end(_bar_time(b), "1h") <= self.ts and _bar_ok(b)]
                return adx(rows, _ADX_PERIOD)
            return self._shared("1h", ("signals_adx", _ADX_BARS), raw, make)
        return self._cached("adx", make_shared)

    def blevels(self, side: str) -> list[Level]:
        return self._cached(("blevels", side), lambda: breakout_levels(
            self.bars, self.symbol, self.ts_setup, side, self.strat.strategy_cfg, self.D))

    @property
    def mean20(self) -> float | None:
        return self._cached("mean20", lambda: _mean_v(self.window(self.bt - self.step, _VOLUME_BARS) or []))

    def reclaim_levels(self, side: str) -> list[Level]:
        """The spec's three, as they stood when b opened (and, with reclaim_swing_tf 5m, the latest confirmed
        5m swing): the prior UTC day's low
        (levels.prior_day), today's Asia low once the session is over (levels.asia_range) and the latest
        confirmed 15m swing low (2/2) closed by b's open; the highs for a short. Never a Donchian or
        pivot level. The order is the levels tie order, so equal prices keep the named level."""
        def make():
            long = side == "long"
            k = 1 if long else 0
            out: list[Level] = []
            day = prior_day(self.bars.closed(self.symbol, "1d", 1, until=self.bt), self.bt)
            if day is not None and day[k] > 0:
                out.append(Level(day[k], "prior_day_low" if long else "prior_day_high"))
            asia = shared_asia_range(self.bars, self.symbol, _ASIA_BARS, self.bt)
            if asia is not None and asia[k] > 0:
                out.append(Level(asia[k], "asia_low" if long else "asia_high"))
            swing = self.swing(side, self.bt)
            if swing is not None and swing > 0:
                out.append(Level(swing, "swing_15m_low" if long else "swing_15m_high"))
            if self.strat.strategy_cfg.get("reclaim_swing_tf", "15m") == "5m":
                swing = self.swing_5m(side, self.bt)
                if swing is not None and swing > 0:
                    out.append(Level(swing, "swing_5m_low" if long else "swing_5m_high"))
            return out
        return self._cached(("reclaim_levels", side), make)

    def pullback_extreme(self, side: str) -> float | None:
        """The pullback low (high for a short): the last 4 closed 15m bars and the decision bars since,
        every one of them present."""
        q = align(self.ts, "15m")
        rows = [self.m15_map.get(q - k * _QUARTER) for k in (4, 3, 2, 1)]
        t = self.bt
        while t + self.step > q:
            rows.append(self.dmap.get(t))
            t -= self.step
        if any(b is None for b in rows):
            return None
        return min(b.l for b in rows) if side == "long" else max(b.h for b in rows)

    def cvd_div(self, side: str) -> bool | None:
        win = self.window(self.bt, _CVD_BARS)
        return None if win is None else cvd_divergence(win, side, _CVD_BARS)

    def liq_spike(self, side: str) -> tuple[bool | None, float | None]:
        """(spike, multiple): this side's liquidations of the last 15 minutes against their 6-hour
        15-minute average. (None, None) when the liquidation feed is not counted (6.6)."""
        cur = _num(self.liq.get(f"{side}_usd_15m"))
        avg = _num(self.liq.get(f"avg_15m_6h_{side}"))
        if cur is None or avg is None or cur < 0 or avg < 0:
            return None, None
        return cur > 0 and cur >= 2.0 * avg, (cur / avg if avg > 0 else None)

    def failed_breakout(self, side: str) -> bool | None:
        win = self.window(self.bt, _FAILED_LOOKBACK + _FAILED_N)
        return None if win is None else recent_failed_breakout(win, side, _FAILED_LOOKBACK, _FAILED_N)

    def ext(self, side: str) -> float | None:
        """The signed extension: how far price already ran in the trade's direction from the 24h VWAP,
        in hourly ATRs (a long below the VWAP is negative, not extended)."""
        if self.price is None or self.vwap is None or self.atr1h is None:
            return None
        return sign(side) * (self.price - self.vwap) / self.atr1h

    def ext_unknown(self) -> str:
        if self.vwap is None:
            return "extension unknown: 24h VWAP not ready"
        if self.atr1h is None:
            return "extension unknown: 1h ATR not ready"
        return "extension unknown: price unknown"


# --- the strategy -----------------------------------------------------------------------------------

class Strategy:
    """Finds setups on the last closed decision bar (spec 6.7). It holds the base strategy and risk
    sections and the costs, and keeps no state between calls.

    `tz` is the zone of the volume baseline's slots (volume_baseline.tz, else the top-level timezone):
    with it, the volume reason names the slot the volume was compared in ("Volume +1.8σ for a Tuesday
    09:00 PT"); without it, the reason says "vs the same 15 minutes on earlier days"."""

    def __init__(self, strategy_cfg: dict, risk_cfg: dict, costs: dict, decision_tf: str = "5m", *,
                 tz: str | None = None) -> None:
        if not isinstance(decision_tf, str) or decision_tf not in TF_SECONDS:
            raise ValueError(f"decision_tf must be a fixed-length timeframe {tuple(TF_SECONDS)}, "
                             f"got {decision_tf!r}")
        self._zone = _zone(tz)
        self.tz = tz
        self.strategy_cfg = strategy_cfg
        self.risk_cfg = risk_cfg
        self.costs = costs
        self.decision_tf = decision_tf
        self.step = TF_SECONDS[decision_tf]
        self.lookback = _whole_bars(strategy_cfg, "breakout_lookback", 12)
        self.swing_lookbacks = {kind: _whole_bars(strategy_cfg, f"{kind}_lookback", _SWING_LOOKBACK[kind])
                                for kind in SWING_TFS}
        self.pullback_tf = _map(strategy_cfg).get("pullback_trend_tf", "1h")
        self.wick_tf = _map(strategy_cfg).get("wick_tf", "15m")
        self.reclaim_wick = _num(_map(strategy_cfg).get("reclaim_wick"))
        self.base_bars = _lookback_bars(strategy_cfg, self.step)
        # decision bars one call may read: the longest window, counted back from b
        self.need = max(_FAILED_LOOKBACK + _FAILED_N, _VOLUME_BARS + 1, _PRE_DIP_BARS + _DIP_BARS + 1,
                        _CVD_BARS, self.lookback + 1, self.base_bars + 1)

    def evaluate(self, snap: Snapshot, bars: BarStore) -> list[Setup]:
        """A Setup for every trigger that fired on the last decision bar closed by snap.ts, blocked or
        not: long before short, kinds in SETUP_KINDS order. Nothing without that bar and the one before."""
        now = _num(getattr(snap, "ts", None))
        if now is None:
            return []
        c = _Ctx(self, snap, bars, align(now, self.decision_tf))
        if c.b is None or c.p is None:
            return []
        out: list[Setup] = []
        for side in SIDES:
            fired = [t for t in (self._breakout(c, side), self._pullback(c, side), self._reclaim(c, side),
                                 self._donchian(c, side), *(self._swing(c, side, kind) for kind in SWING_TFS))
                     if t is not None]
            if fired:
                targets = target_levels(bars, c.symbol, c.ts_setup, side, decision_tf=self.decision_tf)
                out.extend(self._setup(c, side, trig, targets) for trig in fired)
        return out

    def reentry(self, snap: Snapshot, bars: BarStore, side: str, level: float, stopped_px: float,
                stopped_at: float) -> Setup | None:
        """The setup for going back into a trade that was stopped out: the last decision bar closed back past
        `level` (the stopped trade's entry) after the stop, from a close on the other side of it. Scored and
        blocked like any setup (the trend must still agree); its stop goes behind the shakeout's extreme."""
        now = _num(getattr(snap, "ts", None))
        level, stopped_px, stopped_at = _pos(level), _pos(stopped_px), _num(stopped_at)
        if now is None or level is None or stopped_px is None or stopped_at is None:
            return None
        c = _Ctx(self, snap, bars, align(now, self.decision_tf))
        if c.b is None or c.p is None or c.ts <= stopped_at:
            return None
        s = sign(side)
        if not (s * (level - c.p.c) >= 0 and s * (c.b.c - level) > 0):
            return None
        since = [b for t, b in c.dmap.items() if t + self.step > stopped_at]
        sweep = min([stopped_px, *(b.l for b in since)]) if side == "long" else max([stopped_px, *(b.h for b in since)])
        targets = target_levels(bars, c.symbol, c.ts_setup, side, decision_tf=self.decision_tf)
        return self._setup(c, side, _Trigger("reentry", level, "stopped_entry", sweep=sweep), targets)

    # --- triggers -----------------------------------------------------------------------------------

    def _breakout(self, c: _Ctx, side: str) -> _Trigger | None:
        """The nearest level with p.c <= L < b.c (mirror for a short), on a bar that closed its way."""
        s, b, p = sign(side), c.b, c.p
        if not s * (b.c - b.o) > 0:
            return None
        for lv in c.blevels(side):
            if s * (lv.px - p.c) >= 0 and s * (b.c - lv.px) > 0:
                if lv.kind == "donchian" and not self._has_base(c, side, lv.px):
                    continue        # a Donchian high without a base is no level; a farther one may be
                return _Trigger("breakout", lv.px, lv.kind)
        return None

    def _has_base(self, c: _Ctx, side: str, level: float) -> bool:
        """At least 2 touches (a high within 0.25 x ATR(15m) of the level, at least 3 bars apart) in the
        lookback, and a lookback range of at most base_max_atr x ATR(1h). Unknown ATRs: no base."""
        if c.atr15 is None or c.atr1h is None:
            return False
        win = c.window(c.bt - c.step, self.base_bars)
        if not win:
            return False
        long = side == "long"
        tol = 0.25 * c.atr15
        touches = [i for i, b in enumerate(win) if abs((b.h if long else b.l) - level) <= tol]
        if len(touches) < 2 or touches[-1] - touches[0] < 3:
            return False
        width = max(b.h for b in win) - min(b.l for b in win)
        return width <= _cfg_num(self.strategy_cfg, "base_max_atr", 2.5) * c.atr1h

    def _pullback(self, c: _Ctx, side: str) -> _Trigger | None:
        """A dip to EMA20(15m) or the 24h VWAP inside an up structure, then b closing back over p's high."""
        s, b, p = sign(side), c.b, c.p
        long = side == "long"
        if _direction(c.snap.structure_15m) != s or _trend_dir(c.trends.get(self.pullback_tf)) != s:
            return None
        ema20, atr = c.ema(_EMA_FAST), c.atr15
        if ema20 is None or atr is None:
            return None
        refs = [(ema20, "EMA20 (15m)")] + ([(c.vwap, "24h VWAP")] if c.vwap is not None else [])
        below = [r for r in refs if s * (b.c - r[0]) > 0]
        if not below:
            return None
        ref_px, ref_name = max(below, key=lambda r: s * r[0])      # the closer one; a tie keeps EMA20
        last3 = c.window(c.bt, 3)
        if last3 is None or not any(abs((x.l if long else x.h) - ref_px) <= 0.3 * atr for x in last3):
            return None
        if not (s * (b.c - (p.h if long else p.l)) > 0 and s * (b.c - ema20) > 0):
            return None
        extreme = c.pullback_extreme(side)
        if extreme is None:
            return None
        return _Trigger("pullback", extreme, "pullback", ref_name=ref_name)

    def _reclaim(self, c: _Ctx, side: str) -> _Trigger | None:
        """A level swept by at least 0.2 x ATR(15m) in the last 3 bars and closed back over, confirmed by
        a CVD divergence, a liquidation spike or (reclaim_wick) a rejection wick on volume. No confirmation
        known: no reclaim (fail closed)."""
        s, long = sign(side), side == "long"
        if c.atr15 is None:
            return None
        last3 = c.window(c.bt, 3)
        if last3 is None:
            return None
        sweep = min(b.l for b in last3) if long else max(b.h for b in last3)
        best = None
        for lv in c.reclaim_levels(side):
            if s * (lv.px - sweep) >= 0.2 * c.atr15 and s * (c.b.c - lv.px) > 0 \
                    and (best is None or s * lv.px > s * best.px):
                best = lv
        if best is None:
            return None
        cvd = c.cvd_div(side)
        spike, mult = c.liq_spike(side)
        wick = c.rejection_wick(side, self.reclaim_wick, sweep) if self.reclaim_wick is not None else ""
        if cvd is not True and spike is not True and not wick:
            return None
        return _Trigger("reclaim", best.px, best.kind, sweep=sweep, cvd=cvd, spike=spike, spike_mult=mult, wick=wick)

    def _donchian(self, c: _Ctx, side: str) -> _Trigger | None:
        """b closing beyond the extreme of the breakout_lookback decision bars before it (all present)."""
        s, b = sign(side), c.b
        if not s * (b.c - b.o) > 0:
            return None
        win = c.window(c.bt - c.step, self.lookback)
        if not win:
            return None
        edge = max(x.h for x in win) if side == "long" else min(x.l for x in win)
        if not s * (b.c - edge) > 0:
            return None
        return _Trigger("donchian", edge, "donchian")

    def _swing(self, c: _Ctx, side: str, kind: str) -> _Trigger | None:
        """The kind's bar that just closed (4h for swing, 1h for swing1h) ended beyond the extreme of the
        kind's lookback of bars before it (all present): the entry of a long-hold book. It is read on every
        decision bar of the five minutes after that close, so one late or missing minute does not lose a
        signal that comes once in a bar; the trigger id is the same on each of them, so a book still acts
        on it once."""
        win = c.swing_window(kind)
        if win is None:
            return None
        s, last = sign(side), win[-1]
        edge = max(x.h for x in win[:-1]) if side == "long" else min(x.l for x in win[:-1])
        if not s * (last.c - edge) > 0:
            return None
        return _Trigger(kind, edge, f"donchian_{SWING_TFS[kind]}")

    # --- one setup ----------------------------------------------------------------------------------

    def _setup(self, c: _Ctx, side: str, trig: _Trigger, targets: list[Level] | None) -> Setup:
        scfg = self.strategy_cfg
        stops, why_no_stop = self._stops(c, side, trig)
        target, room = self._room(c, side, stops, targets)
        ext = c.ext(side)
        parts = {"trend": self._trend(c, side), "setup": self._setup_part(c, side, trig, ext),
                 "flow": self._flow(c, side, trig), "participation": self._participation(c, side, trig),
                 "positioning": self._positioning(c, side, trig), "context": self._context(c, side)}
        components = {k: parts[k][0] for k in _COMPONENTS}
        weights = _map(scfg.get("weights"))
        score = round(math.fsum((_num(weights.get(k)) or 0.0) * components[k] for k in _COMPONENTS), 1)
        oi_reason, funding_reason = parts["positioning"][1]
        reasons = [parts["trend"][1], parts["setup"][1], parts["flow"][1], parts["participation"][1],
                   oi_reason, funding_reason, parts["context"][1], self._room_reason(c, target, room, targets)]
        entry = c.price
        news, poly = _map(c.snap.news), _map(c.snap.polymarket)
        features = {
            "bias": _num(c.snap.bias), "coverage": _num(c.snap.coverage), "room_r": dict(room), "ext_atr": ext,
            "buy_ratio_15m": _num(c.flow.get("buy_ratio_15m")), "cvd_slope_30m": _num(c.flow.get("cvd_slope_30m")),
            "volume_z": _num(c.snap.volume_z), "oi_change_1h": _num(c.snap.oi_change_1h),
            "funding_8h": _num(c.snap.funding_8h),
            "regime": c.snap.regime if isinstance(c.snap.regime, str) else None,
            "spread_frac": _num(c.snap.spread_frac),
            "stop_pct": {basis: (abs(entry - stop) / entry if entry is not None and stop is not None else None)
                         for basis, stop in stops.items()},
            "level": trig.level, "level_kind": trig.level_kind,
            "leader": dict(c.snap.leader) if _map(c.snap.leader) else None, "wick": trig.wick or None,
            "cascade": c.snap.cascade if isinstance(c.snap.cascade, bool) else None,
            "news_count_1h": _keep(news.get("count_1h")), "news_sentiment_1h": _keep(news.get("sentiment_1h")),
            "fed_cut_next": _keep(poly.get("fed_cut_next")), "fed_cut_d24h": _keep(poly.get("fed_cut_d24h")),
            "target_kind": target.kind if target is not None else None,
        }
        return Setup(
            symbol=c.symbol, side=side, ts=float(c.ts_setup), kind=trig.kind,
            trigger_id=f"{c.symbol}:{side}:{trig.kind}:{round_tick(trig.level, c.symbol, scfg)}",
            score=score, entry=entry, stop=stops[_bases(trig.kind)[0]], stops=stops,
            target=target.px if target is not None else None, room_r=room, level=trig.level,
            level_kind=trig.level_kind, atr=c.atr15, coverage=_num(c.snap.coverage), components=components,
            reasons=reasons, blockers=self._blockers(c, side, trig, targets, why_no_stop, ext),
            features=features)

    # --- stops and room -----------------------------------------------------------------------------

    def _stops(self, c: _Ctx, side: str, trig: _Trigger) -> tuple[dict[str, float | None], str | None]:
        """A stop for each basis the kind has, and why its default basis has no stop, when it has none."""
        s = sign(side)
        stops: dict[str, float | None] = {basis: None for basis in _bases(trig.kind)}
        entry = c.price
        if entry is None:
            return stops, "no stop: price unknown"
        if trig.kind in SWING_TFS:
            stops[SWING_TFS[trig.kind]], why = self._stop_swing(c, s, entry, trig.kind)
            return stops, why
        why = None
        atr = c.atr15
        if atr is None:
            why = "not enough history yet"
        else:
            if trig.kind != "reentry" and trig.kind in _BREAKOUT_KINDS:
                candidates = [trig.level - s * 0.5 * atr]
                swing = c.swing(side, c.ts)
                if swing is not None and s * (entry - swing) > 0:
                    candidates.append(swing - s * 0.1 * atr)
            elif trig.kind == "pullback":
                candidates = [trig.level - s * 0.25 * atr]
            else:
                candidates = [trig.sweep - s * 0.2 * atr]
            valid = [x for x in candidates if s * (entry - x) > 0]
            floor = stop_floor(entry, atr, "15m", self.strategy_cfg, self.risk_cfg, self.costs,
                               c.snap.spread_frac)
            if not valid:
                why = "no stop: the price is already through the level the stop would sit behind"
            elif floor is None:
                why = "not enough history yet"
            else:
                stop = _floored(s, entry, max(valid, key=lambda x: s * x), floor)   # the tighter, then the floor
                if stop > 0:
                    stops["15m"] = stop
                else:
                    why = "no stop: the floor puts the stop at or below zero"
        stops["5m"] = self._stop_5m(c, side, trig, entry)
        return stops, why

    def _stop_swing(self, c: _Ctx, s: int, entry: float, kind: str) -> tuple[float | None, str | None]:
        """A long-hold kind's stop: <kind>_stop_atr x the ATR of the kind's bars from the price, never
        closer than that basis's floor (the noise and cost floors). With the stop, or why there is none."""
        tf = SWING_TFS[kind]
        atr = _pos(c.atrs.get(tf))
        if atr is None:
            return None, "not enough history yet"
        floor = stop_floor(entry, None, tf, self.strategy_cfg, self.risk_cfg, self.costs, c.snap.spread_frac)
        if floor is None:
            return None, "not enough history yet"
        away = _cfg_num(self.strategy_cfg, f"{kind}_stop_atr", 3.0) * atr
        stop = _floored(s, entry, entry - s * away, floor)
        if not stop > 0:
            return None, "no stop: the stop would sit at or below zero"
        return stop, None

    def _stop_5m(self, c: _Ctx, side: str, trig: _Trigger, entry: float) -> float | None:
        """The stop5m basis: decision-bar extremes and ATR(D), floored at min_stop_pct x entry only
        (settings validation keeps min_stop_pct at or above every 5m-basis book's cost floor)."""
        s, long = sign(side), side == "long"
        atr = c.atrD
        if atr is None:
            return None
        if trig.kind in ("reclaim", "reentry"):
            base = trig.sweep - s * 0.2 * atr
        else:
            n, mult = (4, 0.25) if trig.kind == "pullback" else (3, 0.2)
            win = c.window(c.bt, n)
            if win is None:
                return None
            base = (min(b.l for b in win) if long else max(b.h for b in win)) - s * mult * atr
        if not s * (entry - base) > 0:
            return None
        min_pct = _num(_map(self.risk_cfg).get("min_stop_pct", 0.0025)) or 0.0
        stop = _floored(s, entry, base, min_pct * entry)
        return stop if stop > 0 else None

    def _room(self, c: _Ctx, side: str, stops: dict, targets: list[Level] | None
              ) -> tuple[Level | None, dict[str, float | None]]:
        """The nearest target beyond entry + 0.1 x ATR(1h) and the room in R per basis: inf for open sky,
        None without enough history, without a price or for a basis without a stop."""
        s = sign(side)
        entry = c.price
        room: dict[str, float | None] = {basis: None for basis in stops}
        if targets is None or entry is None:
            return None, room
        # Without ATR(1h) there is no buffer: a level next to entry then caps the room (never widens it).
        edge = entry + s * 0.1 * c.atr1h if c.atr1h is not None else entry
        target = next((lv for lv in targets if s * (lv.px - edge) > 0), None)
        for basis, stop in stops.items():
            if stop is not None:
                room[basis] = math.inf if target is None else abs(target.px - entry) / abs(entry - stop)
        return target, room

    # --- components ---------------------------------------------------------------------------------

    def _trend(self, c: _Ctx, side: str) -> tuple[float, str]:
        bias = _num(c.snap.bias)
        value = _clamp(sign(side) * bias) if bias is not None else 0.0
        bias_min = _cfg_num(self.strategy_cfg, "bias_min", 0.40)
        marks = []
        weights = _map(self.strategy_cfg.get("trend_weights"))
        for tf in sorted((tf for tf, w in weights.items() if (_num(w) or 0.0) > 0), key=lambda x: -_tf_len(x)):
            d = _trend_dir(c.trends.get(tf))
            marks.append(f"{tf} {'?' if d is None else '▲' if d > 0 else '▼' if d < 0 else '–'}")
        if bias is None:
            word, tail = "unknown", "(bias unknown)"
        else:
            word = "up" if bias >= bias_min else "down" if bias <= -bias_min else "mixed"
            tail = f"(bias {bias:+.2f})"
        text = f"Higher timeframes {word}: " + " ".join(marks + [tail])
        lead = _map(c.snap.leader)
        lead_bias, push = _num(lead.get("bias")), _num(lead.get("push"))
        if lead_bias is not None and push is not None:
            text += f"; {lead.get('symbol')} leads (trend {lead_bias:+.2f}, last 5 min {push:+.1f} ATR)"
        return value, text

    def _level_name(self, kind: str, side: str) -> str:
        high = side == "long"
        names = {"prior_day_high": "yesterday's high", "prior_day_low": "yesterday's low",
                 "asia_high": "the Asia high", "asia_low": "the Asia low",
                 "pivot_1h": f"the 1h pivot {'high' if high else 'low'}",
                 "swing_15m_low": "the 15m swing low", "swing_15m_high": "the 15m swing high",
                 "swing_5m_low": "the 5m swing low", "swing_5m_high": "the 5m swing high",
                 "stopped_entry": "the entry that was stopped out"}
        if kind == "donchian":
            hours = _num(_map(self.strategy_cfg).get("breakout_lookback_h"))
            return f"the {hours:g}h {'high' if high else 'low'}" if hours else "the Donchian level"
        return names.get(kind, kind.replace("_", " "))

    def _setup_part(self, c: _Ctx, side: str, trig: _Trigger, ext: float | None) -> tuple[float, str]:
        """The shape of the trigger itself, counted in tenths so 0.4 + 0.2 + 0.2 is exactly 0.8."""
        s, b, long = sign(side), c.b, side == "long"
        sym, D = c.symbol, self.decision_tf
        tenths = 4
        if trig.kind in _BREAKOUT_KINDS:
            rng = b.h - b.l
            if rng > 0 and s * (b.c - (b.l if long else b.h)) >= 0.75 * rng:
                tenths += 2                         # closed in its top (bottom) quarter
            mean = c.mean20
            if mean is not None and b.v >= 1.5 * mean:
                tenths += 2
            if trig.level_kind in _LEVEL_BONUS:
                tenths += 2
            if trig.kind == "donchian":
                name = f"the {self.lookback}-bar {'high' if long else 'low'}"
            else:
                name = self._level_name(trig.level_kind, side)
            text = f"{D} closed {'above' if long else 'below'} {name} {_fmt_px(trig.level, sym, self.strategy_cfg)}"
            if mean is not None:
                text += f" on {b.v / mean:.1f}x volume"
        elif trig.kind in SWING_TFS:
            text = (f"{SWING_TFS[trig.kind]} closed {'above' if long else 'below'} the "
                    f"{self.swing_lookbacks[trig.kind]}-bar {'high' if long else 'low'} "
                    f"{_fmt_px(trig.level, sym, self.strategy_cfg)}")
        elif trig.kind == "pullback":
            if wick_profile(b)["lower" if long else "upper"] >= 0.4:
                tenths += 2                         # a rejection wick on b
            ema50 = c.ema(_EMA_SLOW)
            if ema50 is not None and s * (trig.level - ema50) >= 0:
                tenths += 2                         # the pullback held EMA50(15m)
            strength = _trend_strength(c.trends.get(self.pullback_tf))
            if strength is not None and strength >= 0.5:
                tenths += 2
            text = (f"Pullback to {trig.ref_name}, {'low' if long else 'high'} "
                    f"{_fmt_px(trig.level, sym, self.strategy_cfg)}; {D} closed back "
                    f"{'above' if long else 'below'} the last bar's {'high' if long else 'low'}")
        else:
            confirms = []
            if trig.cvd is True:
                tenths += 3
                confirms.append("CVD divergence")
            if trig.spike is True:
                tenths += 3
                who = "long" if long else "short"
                confirms.append(f"{who} liquidations {trig.spike_mult:.1f}x their 6h average"
                                if trig.spike_mult is not None else f"{who} liquidations spiking")
            if trig.wick:
                tenths += 3
                confirms.append(f"{trig.wick} rejection wick on volume")
            text = (f"Swept {self._level_name(trig.level_kind, side)} "
                    f"{_fmt_px(trig.level, sym, self.strategy_cfg)} and closed back "
                    f"{'above' if long else 'below'} it ({', '.join(confirms)})")
        if ext is None:
            tenths -= 3
            text += "; extension unknown"
        elif ext > 1.5:
            tenths -= 3
            text += f"; already {ext:.1f} hourly ATRs {'above' if long else 'below'} the 24h VWAP"
        return max(0, min(10, tenths)) / 10, text

    def _flow(self, c: _Ctx, side: str, trig: _Trigger) -> tuple[float, str]:
        s, long = sign(side), side == "long"

        def seen(ratio: float) -> float:            # the buy ratio seen from the trade's side
            return ratio if long else 1.0 - ratio

        if trig.kind in _FLOW_KINDS:
            br = _ratio(c.flow.get("buy_ratio_15m"))
            if br is None:                          # unknown taker flow scores 0; a CVD slope alone earns nothing
                return 0.0, "taker flow unavailable"
            slope = _num(c.flow.get("cvd_slope_30m"))
            agrees = slope is not None and _sgn(slope) == s
            value = 0.7 * _clamp((seen(br) - 0.5) / 0.05) + (0.3 if agrees else 0.0)
            text = f"{'Buyers' if long else 'Sellers'} took {seen(br) * 100:.0f}% of taker volume over 15m"
            if slope is not None:
                text += ", CVD agrees" if agrees else ", CVD flat" if slope == 0 else ", CVD against"
            return value, text
        if trig.kind == "pullback":
            dip = c.window(c.bt - c.step, _DIP_BARS)
            dip_br = buy_ratio(dip) if dip else None
            b_br = buy_ratio([c.b])
            value = (0.4 * _clamp((seen(dip_br) - 0.40) / 0.10) if dip_br is not None else 0.0) \
                + (0.6 * _clamp((seen(b_br) - 0.50) / 0.05) if b_br is not None else 0.0)
            if dip_br is None and b_br is None:
                return value, "taker flow unavailable"

            def share(ratio: float | None) -> str:
                return "unknown" if ratio is None else f"{seen(ratio) * 100:.0f}%"

            return value, (f"Taker {'buys' if long else 'sells'} {share(dip_br)} in the "
                           f"{'dip' if long else 'bounce'}, {share(b_br)} on the {self.decision_tf} bar")
        if trig.cvd is True:
            return 1.0, f"CVD divergence: {'buyers' if long else 'sellers'} absorbed the sweep"
        lead = "taker flow unavailable" if trig.cvd is None else "no CVD divergence"
        if trig.spike is True:
            return 0.5, f"{lead[0].upper()}{lead[1:]}; the liquidation spike confirms"
        if trig.wick:
            return 0.5, f"{lead[0].upper()}{lead[1:]}; the {trig.wick} rejection wick on volume confirms"
        return 0.0, lead

    def _volume_slot(self, c: _Ctx) -> str | None:
        """The baseline slot volume_z was read in: the 15 minutes that end at the snapshot's 5-minute
        boundary (features.build_snapshot), named in the baseline's zone. None without a zone."""
        now = _num(getattr(c.snap, "ts", None))
        if self._zone is None or now is None:
            return None
        return _slot_name(align(now, "5m"), self._zone, self.tz)

    def _participation(self, c: _Ctx, side: str, trig: _Trigger) -> tuple[float, str]:
        b, D = c.b, self.decision_tf
        vz = _num(c.snap.volume_z)
        vz_part = _clamp((vz + 0.5) / 2.5) if vz is not None else 0.0
        if vz is None:
            vz_text = "Volume vs earlier days unknown"
        else:
            slot = self._volume_slot(c)
            vz_text = f"Volume {vz:+.1f}σ " + (f"for {slot}" if slot else "vs the same 15 minutes on earlier days")
        mean = c.mean20
        if trig.kind in _BREAKOUT_KINDS:
            loud = mean is not None and b.v >= 1.5 * mean
            text = vz_text + (f"; {D} bar {b.v / mean:.1f}x the 20-bar average" if mean is not None
                              else "; 20-bar average unknown")
            return 0.5 * vz_part + (0.5 if loud else 0.0), text
        if trig.kind == "pullback":
            dip = c.window(c.bt - c.step, _DIP_BARS)
            before = c.window(c.bt - (_DIP_BARS + 1) * c.step, _PRE_DIP_BARS)
            dip_mean, before_mean = _mean_v(dip or []), _mean_v(before or [])
            quiet = None
            if dip is not None and before_mean is not None:
                quiet = math.fsum(x.v for x in dip) / len(dip) <= 0.8 * before_mean
            held = mean is not None and b.v >= mean
            if quiet is None:
                text = "Dip volume unknown"
            else:
                share = (dip_mean or 0.0) / before_mean
                text = f"{'Quiet' if quiet else 'Busy'} dip: {share:.1f}x the volume of the 12 bars before"
            text += (f"; {D} bar {b.v / mean:.1f}x the 20-bar average" if mean is not None
                     else "; 20-bar average unknown")
            return (0.6 if quiet else 0.0) + (0.4 if held else 0.0), text
        return vz_part, vz_text

    def _positioning(self, c: _Ctx, side: str, trig: _Trigger) -> tuple[float, tuple[str, str]]:
        s, long = sign(side), side == "long"
        oi, pc, f = _num(c.snap.oi_change_1h), _num(c.snap.price_change_1h), _num(c.snap.funding_8h)
        crowded = _cfg_num(self.strategy_cfg, "funding_crowded_8h", 0.0005)
        if oi is None:
            oi_part = 0.0
        elif abs(oi) < _FLAT_OI:
            oi_part = 0.5                           # flat OI is neutral whichever way price went
        elif pc is None or c.atr1h is None or c.price is None:
            oi_part = 0.0                           # cannot tell whether price moved: unknown scores 0
        elif abs(pc) < 0.25 * c.atr1h / c.price:
            oi_part = 0.5
        elif s * pc > 0:
            oi_part = 1.0 if oi > 0 else 0.4
        elif trig.kind == "reclaim" and s * pc < 0 and oi > 0 and f is not None and s * f <= 0:
            oi_part = 1.0                           # the other side added into the sweep and is trapped
        else:
            oi_part = 0.0
        if f is None:
            funding_part = 0.0
        elif abs(f) <= _FLAT_FUNDING or s * f < 0:
            funding_part = 1.0
        elif s * f > crowded:
            funding_part = 0.0
        else:
            funding_part = 1.0 - (s * f - _FLAT_FUNDING) / (crowded - _FLAT_FUNDING)
        if oi is None:
            oi_text = "Open interest change unknown"
        elif pc is None:
            oi_text = f"OI {oi * 100:+.1f}% in 1h, price change unknown"
        else:
            moved = "up" if pc > 0 else "down" if pc < 0 else "flat"
            if abs(oi) < _FLAT_OI:
                meaning = "little change"
            elif pc > 0:
                meaning = "new longs" if oi > 0 else "short covering"
            elif pc < 0:
                meaning = "new shorts" if oi > 0 else "longs closing"
            else:
                meaning = "no clear side"
            oi_text = f"OI {oi * 100:+.1f}% in 1h with price {moved}: {meaning}"
        if f is None:
            funding_text = "Funding unknown"
        else:
            if abs(f) <= _FLAT_FUNDING:
                state = "not crowded"
            elif s * f < 0:
                state = "shorts pay" if long else "longs pay"
            elif s * f > crowded:
                state = "crowded"
            else:
                state = "getting crowded"
            funding_text = f"Funding {_pct(f)}%/8h: {state}"
        return 0.6 * oi_part + 0.4 * funding_part, (oi_text, funding_text)

    def _context(self, c: _Ctx, side: str) -> tuple[float, str]:
        """Counted in tenths; an unknown input takes its penalty in full."""
        long = side == "long"
        regime = c.snap.regime
        tenths = 10
        if regime not in ("trend", "chop"):
            tenths -= 4                             # range, unknown, or a value that is no regime
        last = c.last_bar(self.wick_tf)
        wick = None if last is None else wick_profile(last)["upper" if long else "lower"]
        if wick is None or wick >= 0.5:
            tenths -= 4
        failed = c.failed_breakout(side)
        if failed is None or failed:
            tenths -= 3
        words = self._regime_words(c, regime)
        text = words[0].upper() + words[1:]
        if wick is None:
            text += f"; last {self.wick_tf} bar unknown"
        elif wick >= 0.5:
            text += f"; {'upper' if long else 'lower'} wick on the last {self.wick_tf} bar"
        if failed is None:
            text += "; failed-breakout check unknown"
        elif failed:
            text += "; a breakout failed here recently"
        return max(0, min(10, tenths)) / 10, text

    def _regime_words(self, c: _Ctx, regime) -> str:
        desc = {"trend": "trending", "range": "ranging", "chop": "choppy"}.get(
            regime if isinstance(regime, str) else "", "regime unclear")
        value = c.adx_1h
        return desc if value is None else f"{desc} (ADX {value:.0f})"

    def _room_reason(self, c: _Ctx, target: Level | None, room: dict, targets) -> str:
        basis = self.strategy_cfg.get("stop_basis", "15m")
        basis = basis if basis in room else next(iter(room), "15m")       # a long-hold setup has its own basis only
        r = room.get(basis)
        if targets is None:
            return "Room unknown: not enough history for the levels ahead"
        if c.price is None:
            return "Room unknown: price unknown"
        if r is None:
            return f"Room unknown: no stop on the {basis} basis"
        if target is None:
            return "Open sky: no level ahead"
        return f"{_floor1(r):.1f}R of room to {_fmt_px(target.px, c.symbol, self.strategy_cfg)}"

    # --- blockers -----------------------------------------------------------------------------------

    def _blockers(self, c: _Ctx, side: str, trig: _Trigger, targets, why_no_stop: str | None,
                  ext: float | None) -> dict[str, str]:
        """code -> plain sentence, safety blockers first, each group in the spec's order."""
        s, long, snap, scfg = sign(side), side == "long", c.snap, self.strategy_cfg
        out: dict[str, str] = {}
        if c.price is None:
            out["price_unknown"] = "price unknown: no recent trade price"
        stale = {x for x in _items(snap.stale) if isinstance(x, str)}
        words = [word for name, word in _STALE_WORDS.items() if name in stale]
        if words:
            out["stale"] = "data stale: " + ", ".join(words)
        ready = [str(x) for x in _items(snap.readiness)]
        if ready:
            more = f" and {len(ready) - 3} more" if len(ready) > 3 else ""
            out["not_ready"] = "not ready: " + "; ".join(ready[:3]) + more
        coverage = _num(snap.coverage)
        if coverage is None:
            out["coverage"] = "higher timeframes unknown (coverage unknown)"
        elif coverage < _cfg_num(scfg, "min_htf_coverage", 0.8):
            out["coverage"] = f"higher timeframes unknown (coverage {coverage:.2f})"
        if targets is None:
            out["room_unknown"] = _ROOM_UNKNOWN
        event = _event_blocker(snap.events)
        if event is not None:
            out["event"] = event
        if snap.cascade is True:
            out["cascade"] = "liquidation cascade in progress: wait for it to settle"
        elif snap.cascade is not False:
            out["cascade"] = "cascade guard blind: no liquidation feed and no price-shock data"
        if scfg.get("news_guard") == "enforce" and _map(snap.news).get("security_alert") is True:
            out["security"] = f"security alert: a hack, exploit or depeg headline about {c.symbol} in the last hour"
        if why_no_stop is not None:
            out["no_stop"] = why_no_stop

        bias = _num(snap.bias)
        if bias is None:
            out["bias"] = "higher-timeframe trend unknown"
        elif s * bias < _cfg_num(scfg, "bias_min", 0.40):
            out["bias"] = f"against the higher-timeframe trend (bias {bias:+.2f})"
        push = _num(_map(snap.leader).get("push"))
        if push is not None and s * push <= -_cfg_num(scfg, "leader_push_atr", 0.5):
            out["leader"] = (f"{snap.leader.get('symbol')} just moved {abs(push):.1f} ATR "
                             f"{'down' if push < 0 else 'up'} in 5 minutes, and {c.symbol} follows it")
        structure = _direction(snap.structure_15m)
        if structure is None:
            out["structure"] = "15m structure is unknown"
        elif structure != s:
            out["structure"] = f"15m structure is not {'up' if long else 'down'}"
        if _trend_dir(c.trends.get("1d")) == -s:
            out["daily"] = f"the daily trend is {'down' if long else 'up'}"
        allowed = _items(_map(scfg.get("allowed_regimes", _DEFAULT_ALLOWED)).get(trig.kind))
        if snap.regime not in allowed:
            out["regime"] = self._regime_sentence(c, trig.kind, allowed)
        if ext is None:
            out["extension"] = c.ext_unknown()
        elif ext > _cfg_num(scfg, "max_extension_atr", 2.5):
            out["extension"] = f"too extended: {ext:.1f} hourly ATRs {'above' if long else 'below'} the 24h VWAP"
        if trig.kind in _BREAKOUT_KINDS and c.price is not None and c.atr15 is not None:
            past = s * (c.price - trig.level) / c.atr15
            if past > _cfg_num(scfg, "chase_atr", 0.75):
                out["chase"] = f"chasing: {past:.1f} ATR past the level"
        funding = _num(snap.funding_8h)
        if funding is not None and s * funding > 2 * _cfg_num(scfg, "funding_crowded_8h", 0.0005):
            out["funding"] = f"funding crowded: {_pct(funding)}%/8h"
        return out

    def _regime_sentence(self, c: _Ctx, kind: str, allowed: list) -> str:
        plural = {"breakout": "breakouts", "pullback": "pullbacks", "reclaim": "reclaims",
                  "donchian": "Donchian breakouts", "reentry": "re-entries",
                  **{k: f"{tf} breakouts" for k, tf in SWING_TFS.items()}}.get(kind, f"{kind} setups")
        names = [{"trend": "a trend", "range": "a range", "chop": "chop",
                  "unknown": "an unknown regime"}.get(r, str(r)) for r in allowed]
        head = self._regime_words(c, c.snap.regime)
        if not names:
            return f"{head}: {plural} are allowed in no regime"
        return f"{head}: {plural} need {_or(names)}"


def _event_blocker(events) -> str | None:
    """The event sentence, or None outside a blackout. An unknown calendar blocks (fail closed)."""
    if not isinstance(events, Mapping) or not isinstance(events.get("blackout"), bool):
        return _EVENT_UNKNOWN
    if not events["blackout"]:
        return None
    if events.get("source") == "none":
        return _EVENT_UNKNOWN
    kind, title = events.get("kind"), events.get("next_title")
    minutes = _num(events.get("minutes_to_next"))
    soon = minutes is not None and minutes > 0
    if isinstance(kind, str) and kind and kind != "other":
        return f"{kind} in {math.ceil(minutes)} min: {_EVENT_TAIL}" if soon else f"{kind} window now: {_EVENT_TAIL}"
    name = " ".join(title.split())[:_TITLE_LIMIT] if isinstance(title, str) and title.strip() \
        else "high-impact release window"
    if kind == "other":
        return f"{name} in {math.ceil(minutes)} min: {_EVENT_TAIL}" if soon else f"{name} now: {_EVENT_TAIL}"
    return f"{name}: {_EVENT_TAIL}"                 # a fixed window (no calendar): its title says when


# --- the per-book filter ----------------------------------------------------------------------------

_TARGET_WORDS = {"pivot_1h": "the 1h level", "pivot_4h": "the 4h level", "prior_day_high": "yesterday's high",
                 "prior_day_low": "yesterday's low", "prior_week_high": "last week's high",
                 "prior_week_low": "last week's low", "week_open": "the week open", "month_open": "the month open",
                 "recent_high": "the recent high", "recent_low": "the recent low"}


def _hhmm(hours: float) -> str:
    minutes = round(hours * 60)
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def passes_variant(setup: Setup, snap: Snapshot, strategy_cfg: dict, tz: str) -> Reject | None:
    """One book's filter for a setup (spec 6.7): the eight steps in order, the first failure wins; None
    means the setup passes this book. No book can ignore a safety blocker."""
    blockers = _map(setup.blockers)
    for code in _SAFETY_ORDER:
        if code in blockers:
            return Reject(code, str(blockers[code]))
    strange = sorted(k for k in blockers if isinstance(k, str) and k not in SAFETY_BLOCKERS
                     and k not in FILTER_BLOCKERS)
    if strange:                                     # a code no book knows how to waive: refuse, never guess
        return Reject(strange[0], str(blockers[strange[0]]))
    ignore = {x for x in _items(strategy_cfg.get("ignore_blockers")) if isinstance(x, str)}
    for code in _FILTER_ORDER:
        if code in blockers and code not in ignore:
            return Reject(code, str(blockers[code]))

    if setup.kind != "reentry" and setup.kind not in _items(strategy_cfg.get("kinds", list(_DEFAULT_KINDS))):
        return Reject("kind", f"{setup.kind} setups are not traded by this book")

    basis = strategy_cfg.get("stop_basis", "15m")
    if _num(_map(setup.stops).get(basis)) is None:
        return Reject("stop", "no stop for this basis")
    room = _map(setup.room_r).get(basis)
    if isinstance(room, bool) or not isinstance(room, (int, float)) or math.isnan(room):
        return Reject("room_unknown", _ROOM_UNKNOWN)
    if not room >= _cfg_num(strategy_cfg, "min_rr", 2.0):
        kind = _map(setup.features).get("target_kind")
        where = _TARGET_WORDS.get(kind, "the next level") if isinstance(kind, str) else "the next level"
        at = f" at {_fmt_px(setup.target, setup.symbol, strategy_cfg)}" if _num(setup.target) is not None else ""
        return Reject("room", f"only {_floor1(float(room)):.1f}R of room to {where}{at}")

    min_score = _cfg_num(strategy_cfg, "min_score", 60)
    score = _num(setup.score)
    if score is None or score < min_score:
        shown = "unknown" if score is None else f"{score:.1f}"
        return Reject("score", f"score {shown} is below {min_score:g}")

    if strategy_cfg.get("require_confirm") is True:
        parts = _map(setup.components)
        weak = []
        for key, word in (("flow", "taker flow"), ("participation", "participation")):
            value = _num(parts.get(key))
            if value is None or value < 0.5:
                weak.append(f"{word} {'unknown' if value is None else f'{value:.2f}'}")
        if weak:
            verb = "is" if len(weak) == 1 else "are"
            return Reject("confirm", f"not confirmed: {' and '.join(weak)} {verb} below 0.50")

    need = strategy_cfg.get("min_volume_z")
    if need is not None and setup.kind in _VOLUME_KINDS:
        need = _cfg_num(strategy_cfg, "min_volume_z", 0.0)
        vz = _num(getattr(snap, "volume_z", None))
        if vz is None:
            return Reject("volume", f"volume unknown: this book needs {need:+.1f}σ")
        if vz < need:
            return Reject("volume", f"volume {vz:+.1f}σ is below this book's {need:+.1f}σ")

    hours = strategy_cfg.get("hours_pt")
    if hours is not None:
        pair = _items(hours)
        start, end = (_num(pair[0]), _num(pair[1])) if len(pair) == 2 else (None, None)
        if start is None or end is None:
            raise ValueError(f"strategy.hours_pt must be [start, end) local hours, got {hours!r}")
        try:
            zone = ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError, TypeError, OSError) as exc:
            raise ValueError(f"unknown time zone {tz!r}") from exc
        window = f"{_hhmm(start)}-{_hhmm(end)}"
        ts = _num(setup.ts)
        try:
            local = datetime.fromtimestamp(ts, zone) if ts is not None else None
        except (OverflowError, OSError, ValueError):
            local = None
        if local is None:
            return Reject("hours", f"outside this book's hours ({window}): setup time unknown")
        hour = local.hour + local.minute / 60 + (local.second + local.microsecond / 1e6) / 3600
        inside = start <= hour < end if start <= end else (hour >= start or hour < end)
        if not inside:
            return Reject("hours", f"outside this book's hours ({window} {local.tzname()})")
    return None
