"""Features for the perps desk: the input state, the Snapshot, the exit inputs, htf_bias and readiness
(docs/PERPS_SPEC.md 6.6 and section 5).

The engine and the backtester call these same functions, so a decision sees the same numbers live and in
a replay. Every value comes from closed bars (only the price may use the forming 1m close), and a value
computed at `now` never reads a bar that closes after `now`: later bars, later gaps and a forming bar can
sit in the store without changing an earlier snapshot. Nothing here reads the clock or the network.
"""
from __future__ import annotations

import bisect
import math
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from itertools import islice
from typing import Sequence

from ctmc.perps.bars import BarStore, align, tf_end
from ctmc.perps.config import PERPS_DEFAULTS
from ctmc.perps.indicators import (VolumeBaseline, _trend_state, atr, book_imbalance, buy_ratio, cvd_slope,
                                   rolling_volume, structure, swing_points, trend_state)
from ctmc.perps.models import (TF_SECONDS, TIMEFRAMES, Bar, BookSnapshot, ExitInputs, MarketCtx, Snapshot,
                               TrendState)
from ctmc.perps.regime import classify, price_shock

__all__ = ["InputState", "build_snapshot", "exit_inputs", "htf_bias", "readiness", "snapshot_inputs"]

# Names Snapshot.stale may carry, in the order the spec lists them (6.6); any other name follows, sorted.
_STALE_ORDER = ("trades", "bar_1m", "ctx", "book", "liquidations", "calendar", "headlines", "polymarket",
                "gap", "venue_switch")
# The event state used when none is known: it blocks entries instead of allowing them (6.6).
_FAIL_CLOSED_EVENTS = {"blackout": True, "next_title": None, "next_ts": None, "minutes_to_next": None,
                       "kind": None, "source": "none"}
# Event sources that are real calendars; only they may move a position (events.REAL_SOURCES, copied so
# this module needs nothing from the calendar code; a test keeps the two equal).
_REAL_SOURCES = frozenset({"forexfactory", "file"})
_MAX_FUTURE_S = 300.0       # a venue clock this far ahead of ours is a bad row (feeds.base.MAX_FUTURE_S)

_ATR_PERIOD = 14
_ATR_BARS = 10 * _ATR_PERIOD + 1         # 141: atr() reads exactly this many closed bars
_ADX_BARS = 11 * _ATR_PERIOD + 1         # 155: ADX(14) on 1h, which regime.classify needs
_REGIME_15M = 21                         # regime.classify: ER of 20 moves and the wick mean of the last 12
_ROOM_1H, _ROOM_4H = 200, 100            # the room check (levels.target_levels)
_VWAP_MIN, _VWAP_TOLERANCE = 1440, 10    # rolling_vwap(bars_1m, 1440, 10)
_VWAP_READY = _VWAP_MIN - _VWAP_TOLERANCE
_SESSION_MIN = 240                       # session_vwap stays None for the first 240 minutes of the UTC day
_FLOW_BARS = 60                          # taker flow: the last 60 closed 1m bars with buy_v known
_CHANGE_SLACK_S = 600                    # a close up to 10 minutes older still stands for "an hour ago"
_M1_BARS = _VWAP_MIN + _CHANGE_SLACK_S // 60 + 1   # every 1m bar a snapshot reads: a day plus that slack
_GAP_WINDOW_S = 3600                     # rule 5: an unfilled 1m gap in the last 60 minutes is stale
_OI_LO_S, _OI_HI_S = 3540.0, 3660.0      # rule 2: the hour-ago open interest lies this long before now
_LIQ_BUCKET_S = 300
_LIQ_WARMUP_S = 6 * 3600                 # rule 4: a liquidation source counts after 6 hours connected
_LIQ_WINDOWS = ((300, "5m"), (900, "15m"), (3600, "1h"), (21600, "6h"))
_SHOCK_MULT, _SHOCK_BARS = 2.0, 5        # regime.price_shock: a 2 x ATR(15m) move over 5 closed 1m bars
_SWING_SIDE = 2                          # swings: left = right = 2
_SWING_BARS = 192                        # 15m bars searched for the latest swing: the last two days
_EXIT_ATR_TFS = ("5m", "15m", "1h", "4h")    # every timeframe an exits.trail_tf may name
_TREND_READY = ("5m", "15m", "1h", "4h", "1d", "1w")   # the trend rows of the readiness table
_LIQ_TOTALS = ("long_usd_5m", "short_usd_5m", "long_usd_15m", "short_usd_15m", "long_usd_1h",
               "short_usd_1h", "avg_15m_6h_long", "avg_15m_6h_short")


@dataclass
class InputState:
    """Everything a snapshot reads besides the bars. Live, the engine feeds it from the venues; in a
    backtest, the replay feeds it from history (6.6 rules 6 and 7). Only the venue is needed to build
    one, so a venue switch can start from InputState(venue=new) (6.21)."""
    venue: str
    last_trade_ts: dict[str, float] = field(default_factory=dict)
    ctx: dict[str, deque] = field(default_factory=dict)       # symbol -> deque[MarketCtx], last 2 h, one per poll
    settled: dict[str, tuple[float, float, float]] = field(default_factory=dict)   # (ts, rate, interval_h)
    book: dict[str, BookSnapshot] = field(default_factory=dict)
    liq: dict = field(default_factory=dict)           # (source, symbol, side) -> deque of (bucket_t, usd)
    liq_since: dict[str, float] = field(default_factory=dict)   # source -> connected since
    events: dict | None = None
    news: dict[str, dict] | None = None               # symbol -> NewsMonitor.features()
    polymarket: dict | None = None
    stale_extra: set[str] = field(default_factory=set)          # e.g. "venue_switch"


@dataclass(frozen=True)
class _Plan:
    """The settings a snapshot reads, with the spec defaults for anything a partial dict leaves out."""
    pairs: dict            # timeframe -> (fast, slow) EMA periods
    atr_tfs: tuple         # decision_tf, 15m, 1h, 4h, 1d (each once)
    need: dict             # timeframe -> how many closed bars a snapshot reads
    weights: dict
    regime: dict
    floors: dict
    limits: dict
    min_samples: int
    leaders: dict
    leader_weight: float


# --- small helpers --------------------------------------------------------------------------------

def _num(x) -> bool:
    """A finite real number (a bool is not one, and neither is an int too big for a float)."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return False
    try:
        return math.isfinite(x)
    except OverflowError:
        return False


def _time(now) -> float:
    if not _num(now):
        raise ValueError(f"now must be a finite epoch time in seconds, got {now!r}")
    return float(now)


def _get(mapping, key):
    return mapping.get(key) if isinstance(mapping, Mapping) else None


def _merged(cfg: Mapping, name: str) -> dict:
    """pcfg[name] laid over the defaults as config.merge does it: a nested map (trend_ema, trend_weights,
    the climax floors) is merged key by key, so a partial settings dict keeps every other default (one
    custom trend pair must not drop the weekly EMA 10/20). No copies: this runs at every snapshot."""
    out = dict(PERPS_DEFAULTS[name])
    got = cfg.get(name)
    if isinstance(got, Mapping):
        for key, value in got.items():
            base = out.get(key)
            if isinstance(base, Mapping) and isinstance(value, Mapping):
                out[key] = {**base, **value}
            elif not (isinstance(base, Mapping) and value is None):
                out[key] = value
    return out


_PLAN_STRATEGY = ("leaders", "leader_weight", "trend_ema", "ema_fast", "ema_slow", "trend_weights", "liq_climax_floor_usd")


def _merged_some(cfg: Mapping, name: str, keys: tuple) -> dict:
    """The entries of _merged(cfg, name) for `keys` (those it has), worked out key by key the same way,
    without laying the whole section over its defaults."""
    defaults = PERPS_DEFAULTS[name]
    got = cfg.get(name)
    got = got if isinstance(got, Mapping) else {}
    out = {}
    for key in keys:
        if key in defaults:
            out[key] = defaults[key]
        if key in got:
            value, base = got[key], defaults.get(key)
            if isinstance(base, Mapping) and isinstance(value, Mapping):
                out[key] = {**base, **value}
            elif not (isinstance(base, Mapping) and value is None):
                out[key] = value
    return out


def _plan(pcfg) -> _Plan:
    cfg = pcfg if isinstance(pcfg, Mapping) else {}
    strategy = _merged_some(cfg, "strategy", _PLAN_STRATEGY)
    decision_tf = cfg.get("decision_tf", PERPS_DEFAULTS["decision_tf"])
    if decision_tf not in ("1m", "5m", "15m"):
        raise ValueError(f"perps setting decision_tf must be 1m, 5m or 15m, got {decision_tf!r}")
    custom = strategy.get("trend_ema")
    custom = custom if isinstance(custom, Mapping) else {}
    pairs = {}
    for tf in TIMEFRAMES:
        fast, slow = custom.get(tf) or (strategy["ema_fast"], strategy["ema_slow"])
        pairs[tf] = (fast, slow)
    atr_tfs = tuple(dict.fromkeys((decision_tf, "15m", "1h", "4h", "1d")))
    need = {tf: 5 * pairs[tf][1] + 5 for tf in TIMEFRAMES}      # trend_state and structure
    for tf in atr_tfs:
        need[tf] = max(need[tf], _ATR_BARS)
    need["1m"] = max(need["1m"], _M1_BARS)
    need["5m"] = max(need["5m"], 3)                             # rolling_volume
    need["15m"] = max(need["15m"], _REGIME_15M)
    need["1h"] = max(need["1h"], _ADX_BARS, _ROOM_1H)
    need["4h"] = max(need["4h"], _ROOM_4H)
    weights = strategy.get("trend_weights")
    floors = strategy.get("liq_climax_floor_usd")
    limits = _merged(cfg, "stale_after_s")
    return _Plan(pairs=pairs, atr_tfs=atr_tfs, need=need,
                 weights=dict(weights) if isinstance(weights, Mapping) else {},
                 regime=_merged(cfg, "regime"),
                 floors=dict(floors) if isinstance(floors, Mapping) else {},
                 limits=limits,
                 min_samples=int(_merged_some(cfg, "volume_baseline", ("min_samples",))["min_samples"]),
                 leaders=dict(strategy.get("leaders") or {}),
                 leader_weight=float(strategy["leader_weight"]))


def _limit(plan: _Plan, kind: str) -> float:
    value = plan.limits.get(kind)
    return float(value) if _num(value) and value > 0 else float(PERPS_DEFAULTS["stale_after_s"][kind])


def _floor(plan: _Plan, symbol: str) -> float:
    value = plan.floors.get(symbol)
    return float(value) if _num(value) and value >= 0 else 0.0


def _fresh(ts, now: float, limit: float) -> bool:
    """Rule 1: seen, not stamped implausibly far in our future, and at most `limit` seconds old."""
    return _num(ts) and ts <= now + _MAX_FUTURE_S and now - ts <= limit


def _for_symbol(obj, symbol: str) -> bool:
    """False for a row that names another symbol: its numbers must never stand in for this one's."""
    sym = getattr(obj, "symbol", None)
    return not (isinstance(sym, str) and sym and sym != symbol)


def _names(stale) -> list[str]:
    if isinstance(stale, str):
        return [stale] if stale else []
    try:
        return [s for s in stale if isinstance(s, str) and s]
    except TypeError:
        return []


def _stale_list(names) -> list[str]:
    """Each name once: the spec's names in the spec's order, then any other name, sorted."""
    seen = set(names)
    return [n for n in _STALE_ORDER if n in seen] + sorted(seen.difference(_STALE_ORDER))


# --- bars -------------------------------------------------------------------------------------------

def _closes_at(bar: Bar, tf: str) -> int:
    step = TF_SECONDS.get(tf)
    return bar.t + step if step else tf_end(bar.t, tf)


def _closed_by(bars: BarStore, symbol: str, tf: str, now: float, n: int) -> list[Bar]:
    """The last n closed `tf` bars that had closed by `now`, oldest first. A bar that closes after `now`
    did not exist yet at `now`, so it is skipped: later bars never change an earlier snapshot."""
    if n <= 0:
        return []
    rows = bars.series(symbol, tf).closed
    skip = 0
    for b in reversed(rows):
        if _closes_at(b, tf) <= now:
            break                           # open times increase, so every older bar closed in time
        skip += 1
    out = list(islice(reversed(rows), skip, skip + n))
    out.reverse()
    return out


def _tails(bars: BarStore, symbol: str, now: float | None, plan: _Plan) -> dict[str, list[Bar]]:
    if now is None:
        bars.series(symbol, "1m")           # an unknown symbol is still an error
        return {tf: [] for tf in TIMEFRAMES}
    return {tf: _closed_by(bars, symbol, tf, now, plan.need[tf]) for tf in TIMEFRAMES}


def _newest_close(bars: BarStore, symbol: str) -> int | None:
    """When the newest closed bar of any timeframe closed: readiness's moment when no `now` is given."""
    ends = []
    for tf in TIMEFRAMES:
        closed = bars.series(symbol, tf).closed
        if closed:
            ends.append(_closes_at(closed[-1], tf))
    return max(ends) if ends else None


def _price(bars: BarStore, symbol: str, now: float, m1: list[Bar]) -> float | None:
    """The last trade: the forming 1m close when that minute began before `now`, else the last closed
    close. A forming minute that opens at or after `now` is the future."""
    forming = bars.series(symbol, "1m").current
    if forming is not None and forming.t < now and _num(forming.c) and forming.c > 0:
        return float(forming.c)
    return m1[-1].c if m1 else None


def _change(m1: list[Bar], seconds: int) -> float | None:
    """The last close against the close as of `seconds` before the last bar: the newest bar that opened
    by then, and not more than _CHANGE_SLACK_S before (an older close is not that moment's price)."""
    if not m1:
        return None
    last = m1[-1]
    target = last.t - seconds
    i = bisect.bisect_right(m1, target, key=_open_time) - 1
    if i < 0 or m1[i].t < target - _CHANGE_SLACK_S:
        return None
    return last.c / m1[i].c - 1.0


def _open_time(bar: Bar) -> int:
    return bar.t


def _flow(m1: list[Bar]) -> dict:
    """Taker flow of the last 5, 15 and 60 closed 1m bars (and CVD slope of the last 30); a window with
    fewer bars than it spans is unknown, never a shorter window in disguise."""
    def last(k: int) -> list[Bar] | None:
        return m1[-k:] if len(m1) >= k else None

    def ratio(k: int) -> float | None:
        w = last(k)
        return buy_ratio(w) if w else None

    w30 = last(30)
    return {"buy_ratio_5m": ratio(5), "buy_ratio_15m": ratio(15), "buy_ratio_1h": ratio(60),
            "cvd_slope_30m": cvd_slope(w30) if w30 else None}


def _volume_z(m5: list[Bar], baseline, now: float) -> float | None:
    """The 15 minutes that end at the decision against the same 15 minutes on earlier days. Three bars
    that end before the decision's 5-minute boundary are an older volume, so they give None."""
    if baseline is None:
        return None
    found = rolling_volume(m5)
    if found is None:
        return None
    end, volume = found
    if end != align(now, "5m"):
        return None
    return baseline.z(end, volume)


def _leader(bars: BarStore, symbol: str, now: float, plan: _Plan) -> dict:
    """What the coin `symbol` follows is doing: its own trend over the same weighted timeframes and its
    move over the last 5 closed minutes in its ATR(15m). {} without a leader, or while the leader's bars
    are missing, late or too short: a follower is then judged on its own trend alone."""
    lead = plan.leaders.get(symbol)
    if lead is None or lead == symbol:
        return {}
    try:
        m1 = _closed_by(bars, lead, "1m", now, _SHOCK_BARS + 1)
    except (KeyError, ValueError):
        return {}                           # the leader is not one of this run's symbols
    if len(m1) <= _SHOCK_BARS or now - (m1[-1].t + 60) > _limit(plan, "bar_1m") or _gap_stale(bars, lead, now):
        return {}
    trends = {tf: _shared_trend(bars, lead, tf, _closed_by(bars, lead, tf, now, plan.need[tf]), *plan.pairs[tf])
              for tf, w in plan.weights.items() if _num(w) and w > 0}
    bias, coverage = htf_bias(trends, plan.weights)
    unit = _shared_atr(bars, lead, "15m", _closed_by(bars, lead, "15m", now, plan.need["15m"]))
    if bias is None or coverage < 1.0 or not _num(unit) or unit <= 0:
        return {}
    return {"symbol": lead, "bias": bias, "push": (m1[-1].c - m1[0].c) / unit}


def _gap_stale(bars: BarStore, symbol: str, now: float) -> bool:
    """Rule 5: an unfilled 1m gap that ends inside the last 60 minutes. A gap is recorded when the
    minute after it begins, so one ending at or after `now` was not known at `now`."""
    return any(b < now for _, b in bars.gaps(symbol, now - _GAP_WINDOW_S))


# --- inputs -----------------------------------------------------------------------------------------

def _latest_ctx(rows, symbol: str, now: float):
    """The newest usable sample (a venue clock a little ahead of ours still counts); on a tie, the one
    appended last."""
    best = None
    try:
        for c in rows or ():
            ts = getattr(c, "ts", None)
            if not (_num(ts) and ts <= now + _MAX_FUTURE_S and _for_symbol(c, symbol)):
                continue
            if best is None or ts >= best.ts:
                best = c
    except TypeError:
        return None
    return best


def _oi_hour_ago(rows, current, symbol: str, now: float) -> float | None:
    """Rule 2: the open interest from the same source in [now - 3660, now - 3540]; the sample nearest an
    hour ago wins, the older one on a tie."""
    source = getattr(current, "source", None)
    target = now - 3600.0
    best, best_key = None, None
    try:
        for c in rows or ():
            ts, oi = getattr(c, "ts", None), getattr(c, "open_interest", None)
            if not (_num(ts) and now - _OI_HI_S <= ts <= now - _OI_LO_S and _num(oi) and oi > 0):
                continue
            if getattr(c, "source", None) != source or not _for_symbol(c, symbol):
                continue
            key = (abs(ts - target), ts)
            if best_key is None or key < best_key:
                best, best_key = float(oi), key
    except TypeError:
        return None
    return best


def _climax(liq: dict, floor: float) -> bool:
    """The last 5 minutes' total >= 3 x the average 5-minute total of the last 6 hours (= the average
    15-minute total) and >= the symbol's floor. Long and short liquidations count together."""
    total = liq["long_usd_5m"] + liq["short_usd_5m"]
    average_15m = liq["avg_15m_6h_long"] + liq["avg_15m_6h_short"]
    return total > 0 and total >= average_15m and total >= floor


def _liq_totals(state: InputState, symbol: str, now: float, floor: float) -> dict | None:
    """Rule 4: liquidation totals from the sources connected for the last 6 hours; None without one.
    Only whole 5-minute buckets count: the one that holds `now` is still filling."""
    since = state.liq_since if isinstance(state.liq_since, Mapping) else {}
    counted = {src for src, t in since.items() if _num(t) and t <= now - _LIQ_WARMUP_S}
    if not counted:
        return None
    end = math.floor(now) // _LIQ_BUCKET_S * _LIQ_BUCKET_S
    sums: dict[tuple[str, str], list[float]] = {(side, w): [] for side in ("long", "short") for _, w in _LIQ_WINDOWS}
    rows_by_key = state.liq if isinstance(state.liq, Mapping) else {}
    for key, rows in rows_by_key.items():
        try:
            src, sym, side = key
        except (TypeError, ValueError):
            continue
        if src not in counted or sym != symbol or side not in ("long", "short"):
            continue
        try:
            items = list(rows or ())
        except TypeError:
            continue
        for row in items:
            try:
                bucket_t, usd = row
            except (TypeError, ValueError):
                continue
            if not (_num(bucket_t) and _num(usd)) or usd < 0:
                continue
            age = end - math.floor(bucket_t) // _LIQ_BUCKET_S * _LIQ_BUCKET_S
            if age <= 0:
                continue
            for span, name in _LIQ_WINDOWS:
                if age <= span:
                    sums[(side, name)].append(float(usd))
    out = {f"{side}_usd_{name}": math.fsum(sums[(side, name)])
           for name in ("5m", "15m", "1h") for side in ("long", "short")}
    out["avg_15m_6h_long"] = math.fsum(sums[("long", "6h")]) / 24.0
    out["avg_15m_6h_short"] = math.fsum(sums[("short", "6h")]) / 24.0
    out = {k: out[k] for k in _LIQ_TOTALS}
    out["climax"] = _climax(out, floor)
    return out


def _clean_liq(liq, floor: float) -> dict:
    """Our copy of a liquidation digest, climax recomputed from its totals; {} when any total is missing
    or impossible (an unusable digest is unavailable, never zero)."""
    if not isinstance(liq, Mapping):
        return {}
    out = {}
    for key in _LIQ_TOTALS:
        value = liq.get(key)
        if not _num(value) or value < 0:
            return {}
        out[key] = float(value)
    out["climax"] = _climax(out, floor)
    return out


def _settled_8h(funding_settled, now: float) -> float | None:
    """The last settled rate per 8 hours; a settlement after `now` is not known yet."""
    if not isinstance(funding_settled, (tuple, list)) or len(funding_settled) != 3:
        return None
    ts, rate, interval_h = funding_settled
    if not (_num(ts) and _num(rate) and _num(interval_h)) or interval_h <= 0 or ts > now:
        return None
    return rate * 8.0 / interval_h


def _accruing_8h(ctx) -> float | None:
    if ctx is None:
        return None
    rate, interval_h = getattr(ctx, "funding_rate", None), getattr(ctx, "funding_interval_h", None)
    if not (_num(rate) and _num(interval_h)) or interval_h <= 0:
        return None
    return rate * 8.0 / interval_h


def _oi_change(ctx, oi_1h_ago) -> float | None:
    oi = getattr(ctx, "open_interest", None) if ctx is not None else None
    if not (_num(oi) and oi >= 0 and _num(oi_1h_ago) and oi_1h_ago > 0):
        return None
    return (oi - oi_1h_ago) / oi_1h_ago


def _spread(book) -> float | None:
    if book is None:
        return None
    try:
        mid, spread = book.mid, book.spread_frac
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, ArithmeticError):
        return None
    if not (_num(mid) and mid > 0 and _num(spread)) or spread < 0:
        return None
    return float(spread)


def _event_fields(event) -> tuple[float | None, str | None]:
    """minutes_to_event and event_kind, only from a real calendar (fixed windows and the fail-closed
    state never move a position, 6.5)."""
    if not isinstance(event, Mapping):
        return None, None
    source = event.get("source")
    if not (isinstance(source, str) and source in _REAL_SOURCES):
        return None, None
    if event.get("blackout") is True:
        minutes = 0.0
    else:
        m = event.get("minutes_to_next")
        if not _num(m):
            return None, None
        minutes = max(0.0, float(m))
    kind = event.get("kind")
    return minutes, kind if isinstance(kind, str) and kind else None


def _known_state(state) -> bool:
    """A TrendState built from enough bars, with a direction of -1, 0 or +1 and a usable strength."""
    if not (isinstance(state, TrendState) and state.known):
        return False
    d = state.direction
    return isinstance(d, int) and not isinstance(d, bool) and d in (-1, 0, 1) and _num(state.strength)


# --- values shared per bar close (rule 8) -------------------------------------------------------------
#
# Every book, the snapshot and the exit inputs read the same few indicators over the same windows, and a
# 15m or 1h window changes only when its bar closes. Each value below is computed once per window and
# kept on the BarSeries (BarSeries.memo): the key is the exact fixed window the indicator reads (its
# first and last bar and its length), so a value never depends on how much history the caller holds and
# a new bar, a refused late bar, a cleared gap or a new store can never be served an older value. Every
# tail handed in here comes from the BarStore, whose closed series hold only closed bars with usable
# prices and strictly increasing open times (6.1), so each helper returns exactly what the plain
# indicator returns on the same tail.

def _fixed(tail: list[Bar], k: int) -> list[Bar]:
    """The last k bars of a store tail: the window an indicator that reads the last k closed bars uses."""
    return tail[-k:] if len(tail) > k else tail


def _shared_atr(bars: BarStore, symbol: str, tf: str, tail: list[Bar]) -> float | None:
    """atr(tail, 14): it reads exactly the last 141 closed bars."""
    w = _fixed(tail, _ATR_BARS)
    return bars.series(symbol, tf).memo(("atr", _ATR_PERIOD), w, lambda: atr(w, _ATR_PERIOD))


def _plain_ints(*xs) -> bool:
    return all(type(x) is int for x in xs)


def _trend_tuple(series, w: list[Bar], tf: str, fast: int, slow: int) -> tuple:
    """trend_state(w, tf, fast, slow) as (direction, strength, note), its strength's ATR shared too: the
    ATR reads the last 10k + 1 bars of the same store window."""
    def atr_of(rows: list[Bar], period: int) -> float | None:
        if type(period) is not int or period < 1:
            return atr(rows, period)
        tail = _fixed(rows, 10 * period + 1)
        return series.memo(("atr", period), tail, lambda: atr(tail, period))
    st = _trend_state(w, tf, fast, slow, atr_of)
    return st.direction, st.strength, st.note


def _shared_trend(bars: BarStore, symbol: str, tf: str, tail: list[Bar], fast, slow) -> TrendState:
    """trend_state(tail, tf, fast, slow): it reads exactly the last 5 * slow + 5 closed bars. A fresh
    TrendState each call, so no snapshot can change another's."""
    if not _plain_ints(fast, slow):
        return trend_state(tail, tf, fast, slow)        # let it refuse the settings as it always has
    w = _fixed(tail, 5 * slow + 5)
    series = bars.series(symbol, tf)
    direction, strength, note = series.memo(("trend", fast, slow), w,
                                            lambda: _trend_tuple(series, w, tf, fast, slow))
    return TrendState(tf, direction, strength, note)


def _shared_structure(bars: BarStore, symbol: str, tail: list[Bar], fast, slow) -> int | None:
    """structure(tail, fast, slow) on 15m: it reads exactly the last 5 * slow + 5 closed bars."""
    if not _plain_ints(fast, slow):
        return structure(tail, fast, slow)
    w = _fixed(tail, 5 * slow + 5)
    return bars.series(symbol, "15m").memo(("structure", fast, slow), w, lambda: structure(w, fast, slow))


_REGIME_ADX = 11 * _ATR_PERIOD + 1       # regime.classify reads ADX(14) of exactly the last 155 1h bars


def _shared_regime(bars: BarStore, symbol: str, m15: list[Bar], h1: list[Bar], rcfg: dict) -> str:
    """classify(m15, h1, rcfg): it reads exactly the last 21 15m bars, the last 155 1h bars and the five
    thresholds. Kept on the 15m series with the 1h window and the thresholds pinned too (the 1h window by
    its first and last bar, which only one window of that series can have, and its length)."""
    w15, w1h = _fixed(m15, _REGIME_15M), _fixed(h1, _REGIME_ADX)
    pins = (w1h[0] if w1h else None, w1h[-1] if w1h else None, len(w1h), dict(rcfg))
    return bars.series(symbol, "15m").memo("regime", w15, lambda: classify(w15, w1h, rcfg), pins)


def _bar_vwap(rows) -> float | None:
    """indicators.vwap of store bars (every one priced): math.fsum is exact, so the order of the terms
    never changes the sum."""
    den = [b.v for b in rows]
    total = math.fsum(den)
    if total <= 0:
        return None
    return math.fsum([(b.h + b.l + b.c) / 3.0 * b.v for b in rows]) / total


def _vwap_24h(m1: list[Bar]) -> float | None:
    """rolling_vwap(m1, 1440, 10) of a store tail: the bars that opened in the 1440 minutes ending with
    the last close, found by bisection (open times strictly increase), None with fewer than 1430."""
    if not m1:
        return None
    start = m1[-1].t + 60 - 60 * _VWAP_MIN
    i = bisect.bisect_left(m1, start, key=_open_time)
    if len(m1) - i < _VWAP_MIN - _VWAP_TOLERANCE:
        return None
    return _bar_vwap(m1[i:])


def _session_vwap(m1: list[Bar], now: float) -> float | None:
    """session_vwap(m1, now, 240) of a store tail closed by `now`: the bars that opened since 00:00 UTC."""
    day0 = math.floor(now) // 86400 * 86400
    if now - day0 < 60 * _SESSION_MIN:
        return None
    return _bar_vwap(m1[bisect.bisect_left(m1, day0, key=_open_time):])


def _swing_of(tail: list[Bar]) -> tuple[float | None, float | None]:
    """(low, high) of the latest confirmed 15m swings (left = right = 2) in a tail of the last 192 15m bars."""
    highs, lows = swing_points(tail, _SWING_SIDE, _SWING_SIDE)
    return lows[-1][1] if lows else None, highs[-1][1] if highs else None


def _readiness(plan: _Plan, tails: dict[str, list[Bar]], baseline, now: float | None) -> list[str]:
    """Section 5's unmet requirements, in table order, as short plain phrases ("4h trend 120/255
    bars"). Missing minutes only count where the requirement counts bars, so one missing minute never
    holds a symbol for a day."""
    out = []
    m1 = tails["1m"]
    in_day = 0
    if m1:
        start = m1[-1].t + 60 - 86400        # the 1440 minutes rolling_vwap reads
        in_day = len(m1) - bisect.bisect_left(m1, start, key=_open_time)
    if in_day < _VWAP_READY:
        out.append(f"24h VWAP {in_day}/{_VWAP_READY} bars")
    # Taker flow is scored when it is known and left unknown otherwise. Hyperliquid candles carry no
    # buy volume, and a quiet minute never fills one in, so requiring 60 known minutes kept the desk
    # from ever opening a paper trade.
    for tf in _TREND_READY:
        if plan.weights.get(tf) == 0:
            continue                         # left out of the trend: a young coin need not wait for its bars
        need, n = 5 * plan.pairs[tf][1] + 5, len(tails[tf])
        if n < need:
            out.append(f"{tf} trend {n}/{need} bars")
    for tf in plan.atr_tfs:
        n = len(tails[tf])
        if n < _ATR_BARS:
            out.append(f"{tf} ATR {n}/{_ATR_BARS} bars")
    n1h, n4h = len(tails["1h"]), len(tails["4h"])
    if n1h < _ADX_BARS:
        out.append(f"1h ADX {n1h}/{_ADX_BARS} bars")
    if n1h < _ROOM_1H:
        out.append(f"room check {n1h}/{_ROOM_1H} 1h bars")
    if n4h < _ROOM_4H:
        out.append(f"room check {n4h}/{_ROOM_4H} 4h bars")
    have = baseline.samples(align(now, "5m")) if baseline is not None and now is not None else 0
    want = getattr(baseline, "min_samples", plan.min_samples) if baseline is not None else plan.min_samples
    if have < want:
        out.append(f"volume baseline {have}/{want} days")
    for tf, label in (("1d", "prior day level"), ("1w", "prior week level")):
        if not tails[tf]:
            out.append(f"{label} 0/1 bars")
    return out


# --- the public functions -----------------------------------------------------------------------------

def snapshot_inputs(state: InputState, symbol: str, now: float, pcfg: dict) -> dict:
    """The keyword arguments of build_snapshot for one symbol at `now` (6.6 rules 1 to 4, 6 and 7): a
    stale input is passed as None or {} and named in `stale`. The bar checks (bar_1m and the rule 5
    gap) need the BarStore, so build_snapshot adds those."""
    now = _time(now)
    plan = _plan(pcfg)
    stale: set[str] = set()
    if not _fresh(_get(state.last_trade_ts, symbol), now, _limit(plan, "trades")):
        stale.add("trades")
    rows = _get(state.ctx, symbol)
    ctx = _latest_ctx(rows, symbol, now)
    oi_1h_ago = None
    if ctx is None or not _fresh(ctx.ts, now, _limit(plan, "ctx")):
        ctx = None
        stale.add("ctx")
    else:
        oi_1h_ago = _oi_hour_ago(rows, ctx, symbol, now)
    book = _get(state.book, symbol)
    if book is None or not _for_symbol(book, symbol) or not _fresh(getattr(book, "ts", None), now,
                                                                   _limit(plan, "book")):
        book = None
        stale.add("book")
    liq = _liq_totals(state, symbol, now, _floor(plan, symbol))
    if liq is None:
        liq = {}
        stale.add("liquidations")
    events = state.events if isinstance(state.events, Mapping) and state.events else None
    if events is None:
        stale.add("calendar")
    news = _get(state.news, symbol)
    if not (isinstance(news, Mapping) and news):
        news = {}
        stale.add("headlines")
    polymarket = state.polymarket
    if not (isinstance(polymarket, Mapping) and polymarket):
        polymarket = {}
        stale.add("polymarket")
    stale.update(_names(state.stale_extra or ()))
    return {"ctx": ctx, "oi_1h_ago": oi_1h_ago, "funding_settled": _get(state.settled, symbol),
            "book": book, "liq": liq, "events": events, "news": news, "polymarket": polymarket,
            "stale": _stale_list(stale)}


def build_snapshot(symbol: str, now: float, bars: BarStore, pcfg: dict, baseline: VolumeBaseline | None, *,
                   ctx: MarketCtx | None = None, oi_1h_ago: float | None = None,
                   funding_settled: tuple[float, float, float] | None = None,
                   book: BookSnapshot | None = None, liq: dict | None = None,
                   events: dict | None = None, news: dict | None = None,
                   polymarket: dict | None = None, stale: Sequence[str] = ()) -> Snapshot:
    """Everything the strategy may look at for `symbol` at `now` (6.6), from bars closed by `now`.
    Missing inputs are unknown (None or {}) and named in `stale`; history that is still too short is
    named in `readiness`."""
    now = _time(now)
    plan = _plan(pcfg)
    tails = _tails(bars, symbol, now, plan)
    m1 = tails["1m"]
    names = set(_names(stale))

    if ctx is not None and not _for_symbol(ctx, symbol):
        ctx = None
    if book is not None and not _for_symbol(book, symbol):
        book = None
    liq_out = _clean_liq(liq, _floor(plan, symbol))
    if isinstance(events, Mapping) and events and isinstance(events.get("blackout"), bool):
        events_out = dict(events)
    else:
        events_out = dict(_FAIL_CLOSED_EVENTS)
        names.add("calendar")
    news_out = dict(news) if isinstance(news, Mapping) and news else {}
    polymarket_out = dict(polymarket) if isinstance(polymarket, Mapping) and polymarket else {}
    for missing, name in ((ctx is None, "ctx"), (book is None, "book"), (not liq_out, "liquidations"),
                          (not news_out, "headlines"), (not polymarket_out, "polymarket")):
        if missing:
            names.add(name)
    if not m1 or now - (m1[-1].t + 60) > _limit(plan, "bar_1m"):
        names.add("bar_1m")
    if _gap_stale(bars, symbol, now):
        names.add("gap")

    trends = {tf: _shared_trend(bars, symbol, tf, tails[tf], *plan.pairs[tf]) for tf in TIMEFRAMES}
    atrs = {tf: _shared_atr(bars, symbol, tf, tails[tf]) for tf in plan.atr_tfs}
    shock = price_shock(m1, atrs["15m"], _SHOCK_MULT, _SHOCK_BARS)
    if liq_out.get("climax") is True or shock is True:
        cascade = True
    elif shock is None:
        cascade = None
    else:
        cascade = False                     # shock known false; liquidations quiet or unavailable
    bias, coverage = htf_bias(trends, plan.weights)
    leader = _leader(bars, symbol, now, plan)
    if leader and bias is not None:
        bias = (1.0 - plan.leader_weight) * bias + plan.leader_weight * leader["bias"]
    return Snapshot(
        symbol=symbol, ts=now, price=_price(bars, symbol, now, m1), venue=bars.venue,
        trends=trends, atr=atrs,
        vwap_24h=_vwap_24h(m1), session_vwap=_session_vwap(m1, now),
        flow=_flow(m1), volume_z=_volume_z(tails["5m"], baseline, now),
        oi_change_1h=_oi_change(ctx, oi_1h_ago),
        price_change_1h=_change(m1, 3600), price_change_24h=_change(m1, 86400),
        funding_8h=_settled_8h(funding_settled, now), funding_now_8h=_accruing_8h(ctx),
        book_imbalance=book_imbalance(book), spread_frac=_spread(book),
        liq=liq_out, cascade=cascade,
        regime=_shared_regime(bars, symbol, tails["15m"], tails["1h"], plan.regime),
        bias=bias, coverage=coverage,
        leader=leader,
        structure_15m=_shared_structure(bars, symbol, tails["15m"], *plan.pairs["15m"]),
        events=events_out, news=news_out, polymarket=polymarket_out,
        stale=_stale_list(names), readiness=_readiness(plan, tails, baseline, now))   # readiness(now=now)


def htf_bias(trends: dict[str, TrendState], weights: dict[str, float]) -> tuple[float | None, float]:
    """(bias, coverage): sum(w x dir x (0.5 + 0.5 x strength)) over the known weighted timeframes divided
    by ALL the weight, and the known share of the weight. An unknown or missing timeframe pulls the bias
    toward 0 instead of handing its weight to the rest; with nothing known the bias is None."""
    if not isinstance(weights, Mapping):
        return None, 0.0
    trends = trends if isinstance(trends, Mapping) else {}
    total, known, parts = [], [], []
    for tf, w in weights.items():
        if not _num(w) or w <= 0:
            continue
        total.append(float(w))
        state = trends.get(tf)
        if not _known_state(state):
            continue
        known.append(float(w))
        strength = min(1.0, max(0.0, float(state.strength)))
        parts.append(float(w) * state.direction * (0.5 + 0.5 * strength))
    all_weight, known_weight = math.fsum(total), math.fsum(known)
    if all_weight <= 0 or known_weight <= 0:
        return None, 0.0
    return math.fsum(parts) / all_weight, known_weight / all_weight


def exit_inputs(bars: BarStore, symbol: str, event: dict | None = None, *,
                pcfg: dict | None = None) -> ExitInputs:
    """What the exit manager reads, from closed bars only (6.6): ATR(14) of 5m, 15m, 1h and 4h, the latest
    confirmed 15m swing (left = right = 2), the 1h trend direction, and the next event only from a real
    calendar. The caller computes it after the 1m bar is in the store, with the event state for
    bar.t + 60, so live and backtest read the same bars. The trend is strategy.flip_tf's
    (1h by default) and uses the settings' EMA pair
    (strategy.ema_fast / ema_slow, or a trend_ema pair for 1h), the same pair as the snapshot's 1h
    trend, so an exit never reads a different trend than the entry did; without pcfg, the defaults."""
    # each value below is the one of the store's newest bars (bars.closed(symbol, tf, n)), shared with
    # the snapshot and recomputed only when its timeframe closes a bar
    atrs = {tf: bars.series(symbol, tf).memo_last(("atr", _ATR_PERIOD), _ATR_BARS,
                                                  lambda w: atr(w, _ATR_PERIOD)) for tf in _EXIT_ATR_TFS}
    low, high = bars.series(symbol, "15m").memo_last(("swing", _SWING_SIDE, _SWING_BARS), _SWING_BARS, _swing_of)
    cfg = PERPS_DEFAULTS if pcfg is None else pcfg
    flip_tf = _merged_some(cfg if isinstance(cfg, Mapping) else {}, "strategy", ("flip_tf",))["flip_tf"]
    fast, slow = _plan(cfg).pairs[flip_tf]
    if _plain_ints(fast, slow):
        h1 = bars.series(symbol, flip_tf)
        direction, _, note = h1.memo_last(("trend", fast, slow), 5 * slow + 5,
                                          lambda w: _trend_tuple(h1, w, flip_tf, fast, slow))
        trend = TrendState(flip_tf, direction, 0.0, note)      # only its direction and whether it is known
    else:
        trend = trend_state(bars.closed(symbol, flip_tf, 5 * slow + 5), flip_tf, fast, slow)
    minutes, kind = _event_fields(event)
    return ExitInputs(atr=atrs, swing_low_15m=low, swing_high_15m=high,
                      trend_1h=trend.direction if trend.known else None,
                      minutes_to_event=minutes, event_kind=kind)


def readiness(bars: BarStore, symbol: str, pcfg: dict, baseline: VolumeBaseline | None, *,
              now: float | None = None) -> list[str]:
    """Section 5's unmet history requirements for `symbol` ([] when ready). With `now`, only bars closed
    by `now` count, exactly as in build_snapshot (whose readiness is this list for its own `now`), so a
    store filled further ahead never changes an earlier answer; without it, as of the newest closed bar
    in the store."""
    plan = _plan(pcfg)
    when = _newest_close(bars, symbol) if now is None else _time(now)
    return _readiness(plan, _tails(bars, symbol, when, plan), baseline, when)
