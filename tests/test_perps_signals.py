"""Tests for ctmc.perps.signals (docs/PERPS_SPEC.md 6.7): the four triggers long and short at their exact
boundary prices, the Donchian base, fail-closed reclaims, stops per basis with the floor, the room check,
the six score components with hand-computed numbers, every blocker and its plain sentence, the reasons,
the features digest, passes_variant's order, trigger ids and a deterministic output order.

Every bar is synthetic and deterministic: a flat background at 100 (closes on 100, wicks under half the
range) seeded into a real BarStore, with hand-placed bars where a test needs a shape. Prices are dyadic
(ATR(15m) 0.625, ATR(1h) 1.25, ATR(5m) 0.3125) so every spec multiple is exact in binary and a boundary
test tests the boundary. Nothing touches the network, the clock or the disk."""
from __future__ import annotations

import copy
import math
import re
from datetime import datetime, timezone

import pytest

from ctmc.perps.bars import BarStore, align
from ctmc.perps.config import perps_section_config, variant_config
from ctmc.perps.indicators import ema_last
from ctmc.perps.levels import round_tick
from ctmc.perps.models import (FILTER_BLOCKERS, INSUFFICIENT, SAFETY_BLOCKERS, SETUP_KINDS, SKIP_CODES, Bar,
                               Reject, Setup, Snapshot, TrendState)
from ctmc.perps.risk import stop_floor
from ctmc.perps.signals import Strategy, passes_variant

SYM = "SOL"
PCFG = perps_section_config({})          # validated defaults; tests copy before changing anything
SCFG = PCFG["strategy"]
RCFG = PCFG["risk"]
COSTS = PCFG["costs"]
TZ = PCFG["timezone"]                    # America/Los_Angeles


def utc(y: int, mo: int, d: int, h: int = 0, mi: int = 0, s: int = 0) -> int:
    return int(datetime(y, mo, d, h, mi, s, tzinfo=timezone.utc).timestamp())


WED = utc(2025, 1, 15)                   # a Wednesday, 00:00 UTC
DAY = 86400
TS = WED + 12 * 3600                     # 12:00 UTC (04:00 PST): the 11:55 5m bar has just closed
BT = TS - 300                            # open of the trigger bar b
YESTERDAY = WED - DAY                    # the prior UTC day's 1d bar
STEPS = {"5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": DAY}
COUNTS = {"5m": 120, "15m": 300, "1h": 260, "4h": 120, "1d": 40}
BG = {"o": 99.75, "h": 100.25, "l": 99.5, "c": 100.0, "v": 10.0, "buy_v": 5.0}
DAILY = {"o": 100.0, "h": 103.0, "l": 97.0, "c": 100.0, "v": 1000.0, "buy_v": 500.0}
ATR = {"5m": 0.3125, "15m": 0.625, "1h": 1.25, "4h": 2.5, "1d": 5.0}
CLEAR = {"blackout": False, "next_title": None, "next_ts": None, "minutes_to_next": None, "kind": None,
         "source": "forexfactory"}
FAIL_CLOSED = {"blackout": True, "next_title": None, "next_ts": None, "minutes_to_next": None, "kind": None,
               "source": "none"}
UP = {tf: TrendState(tf, 1, 0.8) for tf in ("1w", "1d", "4h", "1h", "15m")}
DOWN = {tf: TrendState(tf, -1, 0.8) for tf in ("1w", "1d", "4h", "1h", "15m")}
DIGEST = {"leader", "wick", "bias", "coverage", "room_r", "ext_atr", "buy_ratio_15m", "cvd_slope_30m", "volume_z", "oi_change_1h",
          "funding_8h", "regime", "spread_frac", "stop_pct", "level", "level_kind", "cascade", "news_count_1h",
          "news_sentiment_1h", "fed_cut_next", "fed_cut_d24h"}


# --- synthetic data ---------------------------------------------------------------------------------

class World:
    """Closed bars per timeframe keyed by open time, seeded into a real BarStore on demand. The background
    is flat at 100; one unmitigated 1h pivot each way (102.5 above, 97.5 below) gives the room check a
    target, and the daily bars (97..103) keep the prior-day levels out of the way unless a test moves them."""

    def __init__(self, ts: int = TS, symbol: str = SYM, scale: float = 1.0) -> None:
        self.ts, self.symbol, self.scale = ts, symbol, scale
        self.bt = ts - 300
        self.rows: dict[str, dict[int, dict]] = {}
        for tf, step in STEPS.items():
            last = align(ts, tf) - step
            shape = DAILY if tf == "1d" else BG
            self.rows[tf] = {last - i * step: dict(shape) for i in range(COUNTS[tf])}
        h1 = align(ts, "1h") - 3600
        self.put("1h", h1 - 60 * 3600, h=102.5)
        self.put("1h", h1 - 70 * 3600, l=97.5)

    def put(self, tf: str, t: int, **fields) -> World:
        row = dict(self.rows[tf].get(t, DAILY if tf == "1d" else BG))
        if "buy" in fields:
            fields["buy_v"] = fields.pop("buy")
        row.update(fields)
        self.rows[tf][t] = row
        return self

    def d(self, i: int, **fields) -> World:
        """The decision bar i bars before b (0 = b)."""
        return self.put("5m", self.bt - i * 300, **fields)

    def b(self, **fields) -> World:
        return self.d(0, **fields)

    def p(self, **fields) -> World:
        return self.d(1, **fields)

    def drop(self, tf: str, t: int) -> World:
        self.rows[tf].pop(t, None)
        return self

    def store(self) -> BarStore:
        st = BarStore([self.symbol])
        k = self.scale
        for tf in ("1d", "4h", "1h", "15m", "5m"):
            rows = [Bar(t, r["o"] * k, r["h"] * k, r["l"] * k, r["c"] * k, r["v"], r["buy_v"])
                    for t, r in sorted(self.rows[tf].items())]
            st.seed(self.symbol, tf, rows, until=self.ts)
        return st


def snap(**kw) -> Snapshot:
    base = dict(symbol=SYM, ts=float(TS), price=100.875, venue="binance", trends=dict(UP), atr=dict(ATR),
                vwap_24h=100.0, flow={"buy_ratio_5m": 0.6, "buy_ratio_15m": 0.58, "buy_ratio_1h": 0.55,
                                      "cvd_slope_30m": 0.2},
                volume_z=1.5, oi_change_1h=0.012, price_change_1h=0.01, price_change_24h=0.02,
                funding_8h=0.00004, funding_now_8h=0.00004, spread_frac=0.0001, liq={}, cascade=False,
                regime="trend", bias=0.82, coverage=1.0, structure_15m=1, events=dict(CLEAR), news={},
                polymarket={}, stale=[], readiness=[])
    base.update(kw)
    return Snapshot(**base)


def snap_short(**kw) -> Snapshot:
    base = dict(price=98.875, trends=dict(DOWN), bias=-0.82, structure_15m=-1,
                flow={"buy_ratio_5m": 0.4, "buy_ratio_15m": 0.42, "buy_ratio_1h": 0.45, "cvd_slope_30m": -0.2},
                price_change_1h=-0.01, price_change_24h=-0.02, funding_8h=-0.00004, funding_now_8h=-0.00004)
    base.update(kw)
    return snap(**base)


def liq(**kw) -> dict:
    base = {"long_usd_5m": 0.0, "short_usd_5m": 0.0, "long_usd_15m": 0.0, "short_usd_15m": 0.0,
            "long_usd_1h": 0.0, "short_usd_1h": 0.0, "avg_15m_6h_long": 1_000_000.0,
            "avg_15m_6h_short": 1_000_000.0, "climax": False}
    base.update(kw)
    return base


def atr_without(tf: str) -> dict:
    return {k: v for k, v in ATR.items() if k != tf}


def cfg(**over) -> dict:
    out = copy.deepcopy(SCFG)
    out.update(over)
    return out


def run(world: World, s: Snapshot | None = None, scfg: dict | None = None, decision_tf: str = "5m") -> list[Setup]:
    return Strategy(scfg or SCFG, RCFG, COSTS, decision_tf).evaluate(s or snap(), world.store())


def one(setups: list[Setup], side: str, kind: str) -> Setup | None:
    found = [x for x in setups if x.side == side and x.kind == kind]
    assert len(found) <= 1, "at most one setup per side and kind"
    return found[0] if found else None


# --- scenarios ----------------------------------------------------------------------------------------

def breakout_long(w: World | None = None) -> World:
    """b breaks yesterday's high 100.5 from a p that closed exactly on it (price 100.875)."""
    w = w or World()
    w.put("1d", YESTERDAY, h=100.5)
    w.p(o=100.0, h=100.5, l=99.875, c=100.5)
    w.b(o=100.5, h=101.0, l=100.4375, c=100.875, v=17.0, buy=10.0)
    return w


def breakout_short(w: World | None = None) -> World:
    """b breaks yesterday's low 99.25 from a p that closed exactly on it (price 98.875)."""
    w = w or World()
    w.put("1d", YESTERDAY, l=99.25)
    w.p(o=100.0, h=100.125, l=99.25, c=99.25)
    w.b(o=99.25, h=99.3125, l=98.75, c=98.875, v=17.0, buy=7.0)
    return w


def based(second: int | None = 13, second_h: float = 100.375, low: float | None = None) -> World:
    """A Donchian level at 100.5 (bar 10 of the 48 bars before b) with a second touch at `second`.
    p closes above the Asia high (100.25), so only the Donchian level can be the breakout (price 100.625)."""
    w = World()
    w.put("5m", w.bt - (48 - 10) * 300, h=100.5)
    if second is not None:
        w.put("5m", w.bt - (48 - second) * 300, h=second_h)
    if low is not None:
        w.put("5m", w.bt - (48 - 20) * 300, l=low)
    w.p(o=100.25, h=100.3125, l=100.1875, c=100.3125)
    w.b(o=100.3125, h=100.75, l=100.25, c=100.625)
    return w


def pullback_long(w: World | None = None, touch: float = 99.8125) -> World:
    """p dips to EMA20(15m) = 100 at exactly 0.3 x ATR(15m); b closes back above p's high (price 100.125)."""
    w = w or World()
    w.p(o=100.0, h=100.0625, l=touch, c=99.875)
    w.b(o=99.875, h=100.25, l=99.75, c=100.125)
    return w


def pullback_short(w: World | None = None, touch: float = 100.1875) -> World:
    """p bounces to EMA20(15m) = 100 at exactly 0.3 x ATR(15m); b closes back below p's low (price 99.875)."""
    w = w or World()
    w.p(o=100.0, h=touch, l=99.9375, c=100.125)
    w.b(o=100.125, h=100.25, l=99.75, c=99.875)
    return w


def reclaim_long(w: World | None = None, sweep: float = 99.375, close: float = 99.625) -> World:
    """p sweeps exactly 0.2 x ATR(15m) under the Asia low 99.5; b closes back above it (price 99.625)."""
    w = w or World()
    w.p(o=99.75, h=99.875, l=sweep, c=sweep + 0.0625)
    w.b(o=99.4375, h=99.8125, l=99.4375, c=close)
    return w


def reclaim_short(w: World | None = None, sweep: float = 100.375, close: float = 100.125) -> World:
    """p sweeps exactly 0.2 x ATR(15m) over the Asia high 100.25; b closes back below it (price 100.125)."""
    w = w or World()
    w.p(o=100.25, h=sweep, l=100.125, c=100.3125)
    w.b(o=100.3125, h=100.3125, l=100.0, c=close)
    return w


def donchian_long(w: World | None = None, close: float = 100.3125) -> World:
    w = w or World()
    w.b(o=100.0, h=100.375, l=99.9375, c=close)
    return w


def donchian_short(w: World | None = None, close: float = 99.4375) -> World:
    w = w or World()
    w.b(o=100.0, h=100.0625, l=99.375, c=close)
    return w


LIQ_LONG = liq(long_usd_15m=2_000_000.0)          # exactly 2 x the 6h 15-minute average
LIQ_SHORT = liq(short_usd_15m=2_000_000.0)


def cvd_divergence_bars(w: World) -> World:
    """Sellers took the earlier half of the last 12 decision bars, buyers the later half: with the sweep's
    lower low in the later half, cumulative delta makes a higher low (a long CVD divergence)."""
    for i in range(6, 12):
        w.d(i, buy=2.0)
    for i in range(0, 6):
        w.d(i, buy=8.0)
    return w


# --- construction -------------------------------------------------------------------------------------

def test_strategy_refuses_a_decision_timeframe_without_a_fixed_length():
    for tf in ("1M", "7m", None):
        with pytest.raises(ValueError):
            Strategy(SCFG, RCFG, COSTS, tf)
    assert Strategy(SCFG, RCFG, COSTS).decision_tf == "5m"


def test_a_flat_market_fires_nothing():
    assert run(World()) == []


# --- breakout -----------------------------------------------------------------------------------------

def test_breakout_long_fires_from_a_previous_close_exactly_on_the_level():
    s = one(run(breakout_long()), "long", "breakout")
    assert s is not None
    assert (s.level, s.level_kind) == (100.5, "prior_day_high")
    assert s.trigger_id == "SOL:long:breakout:100.5"
    assert s.ts == TS and isinstance(s.ts, float)
    assert (s.symbol, s.side, s.entry, s.atr, s.coverage) == (SYM, "long", 100.875, 0.625, 1.0)
    assert s.blockers == {} and s.ok


def test_breakout_long_needs_a_close_strictly_above_the_level():
    w = breakout_long().b(o=100.4375, h=101.0, l=100.4375, c=100.5)
    assert one(run(w, snap(price=100.5)), "long", "breakout") is None


def test_breakout_long_from_a_previous_close_above_the_level_does_not_fire():
    w = breakout_long().p(o=100.0, h=100.5625, l=99.875, c=100.5625)
    assert one(run(w), "long", "breakout") is None


def test_breakout_needs_the_trigger_bar_to_close_in_its_direction():
    w = breakout_long().b(o=100.875, h=101.0, l=100.4375, c=100.875)
    assert one(run(w), "long", "breakout") is None
    w = breakout_short().b(o=98.875, h=99.3125, l=98.75, c=98.875)
    assert one(run(w, snap_short()), "short", "breakout") is None


def test_breakout_short_fires_from_a_previous_close_exactly_on_the_level():
    s = one(run(breakout_short(), snap_short()), "short", "breakout")
    assert s is not None
    assert (s.level, s.level_kind) == (99.25, "prior_day_low")
    assert s.trigger_id == "SOL:short:breakout:99.25"
    assert s.blockers == {}


def test_breakout_short_needs_a_close_strictly_below_the_level():
    w = breakout_short().b(o=99.3125, h=99.3125, l=98.75, c=99.25)
    assert one(run(w, snap_short(price=99.25)), "short", "breakout") is None


def test_breakout_short_from_a_previous_close_below_the_level_does_not_fire():
    w = breakout_short().p(o=100.0, h=100.125, l=99.1875, c=99.1875)
    assert one(run(w, snap_short()), "short", "breakout") is None


def test_breakout_takes_the_first_level_crossed_in_levels_order():
    # p closed under both the Asia high (100.25) and yesterday's high (100.5); b closed above both:
    # the nearest level in the breakout direction (levels' ascending order for a long) is the one.
    w = World().put("1d", YESTERDAY, h=100.5).b(o=100.0, h=101.0, l=99.9375, c=100.875)
    s = one(run(w), "long", "breakout")
    assert (s.level, s.level_kind) == (100.25, "asia_high")      # not the Donchian at the same price


def test_breakout_of_a_donchian_level_needs_a_base():
    s = one(run(based(), snap(price=100.625)), "long", "breakout")
    assert s is not None and (s.level, s.level_kind) == (100.5, "donchian")
    assert s.trigger_id == "SOL:long:breakout:100.5"


@pytest.mark.parametrize("world", [
    pytest.param(lambda: based(second=12), id="touches-two-bars-apart"),
    pytest.param(lambda: based(second=None), id="one-touch"),
    pytest.param(lambda: based(second_h=100.3125), id="second-high-outside-a-quarter-atr"),
    pytest.param(lambda: based(low=97.25), id="range-wider-than-base_max_atr"),
])
def test_a_donchian_level_without_a_base_is_no_breakout(world):
    assert one(run(world(), snap(price=100.625)), "long", "breakout") is None


def test_donchian_base_boundaries_are_inclusive():
    # a second high exactly 0.25 x ATR(15m) under the level touches, and a range exactly base_max_atr x
    # ATR(1h) (2.5 x 1.25 = 3.125) is narrow enough
    assert one(run(based(second_h=100.34375), snap(price=100.625)), "long", "breakout") is not None
    assert one(run(based(low=97.375), snap(price=100.625)), "long", "breakout") is not None


def test_donchian_base_with_unknown_hourly_atr_fails_closed():
    assert one(run(based(), snap(price=100.625, atr=atr_without("1h"))), "long", "breakout") is None


# --- pullback -----------------------------------------------------------------------------------------

def test_pullback_long_fires_at_the_touch_boundary():
    setups = run(pullback_long(), snap(price=100.125, vwap_24h=99.0))
    s = one(setups, "long", "pullback")
    assert s is not None
    assert (s.level, s.level_kind) == (99.5, "pullback")       # the lowest low of the last 4 closed 15m bars
    assert s.trigger_id == f"SOL:long:pullback:{round_tick(99.5, SYM, SCFG)}" == "SOL:long:pullback:99.5"
    assert [(x.side, x.kind) for x in setups] == [("long", "pullback")]


def test_pullback_long_just_outside_the_touch_does_not_fire():
    assert one(run(pullback_long(touch=99.8), snap(price=100.125, vwap_24h=99.0)), "long", "pullback") is None


def test_pullback_needs_a_close_strictly_above_the_previous_high():
    w = pullback_long().b(o=99.875, h=100.25, l=99.75, c=100.0625)
    assert one(run(w, snap(price=100.0625, vwap_24h=99.0)), "long", "pullback") is None


@pytest.mark.parametrize("over", [
    pytest.param({"structure_15m": 0}, id="structure-flat"),
    pytest.param({"structure_15m": None}, id="structure-unknown"),
    pytest.param({"trends": {**UP, "1h": TrendState("1h", 0, 0.0)}}, id="1h-flat"),
    pytest.param({"trends": {**UP, "1h": TrendState("1h", 1, 0.8, INSUFFICIENT)}}, id="1h-unknown"),
    pytest.param({"atr": atr_without("15m")}, id="atr15-unknown"),
])
def test_pullback_needs_up_structure_an_up_hourly_trend_and_an_atr(over):
    s = snap(price=100.125, vwap_24h=99.0, **over)
    assert one(run(pullback_long(), s), "long", "pullback") is None


def test_pullback_uses_the_closer_reference_below_price():
    # the 24h VWAP (100.0625) sits between EMA20 (100) and price: it is the reference, and p's low is
    # 0.25 under it, so no touch, even though the same low touches the EMA
    assert one(run(pullback_long(), snap(price=100.125, vwap_24h=100.0625)), "long", "pullback") is None
    w = pullback_long(touch=99.875)                                 # 0.1875 under the VWAP
    s = one(run(w, snap(price=100.125, vwap_24h=100.0625)), "long", "pullback")
    assert s is not None
    assert "24h VWAP" in s.reasons[1]


def test_pullback_ignores_a_reference_above_price():
    s = one(run(pullback_long(), snap(price=100.125, vwap_24h=100.5)), "long", "pullback")
    assert s is not None and "EMA20 (15m)" in s.reasons[1]


def test_pullback_without_ema20_history_does_not_fire():
    w = pullback_long()
    for t in sorted(w.rows["15m"])[:-60]:
        w.drop("15m", t)
    assert one(run(w, snap(price=100.125, vwap_24h=99.0)), "long", "pullback") is None


def test_pullback_low_includes_decision_bars_since_the_last_closed_quarter():
    w = World(ts=TS + 300)                     # decision at 12:05: b is the 12:00 bar
    for k in (1, 2, 3, 4):
        w.put("15m", TS - k * 900, o=99.9375, l=99.875)
    pullback_long(w)
    s = one(run(w, snap(ts=float(TS + 300), price=100.125, vwap_24h=99.0)), "long", "pullback")
    assert s.level == 99.75                    # b's low, below the four quarters' 99.875
    assert s.ts == TS + 300


def test_pullback_needs_all_four_closed_quarters():
    w = pullback_long().drop("15m", TS - 1800)
    assert one(run(w, snap(price=100.125, vwap_24h=99.0)), "long", "pullback") is None


def test_pullback_short_fires_at_the_touch_boundary():
    setups = run(pullback_short(), snap_short(price=99.875, vwap_24h=101.0))
    s = one(setups, "short", "pullback")
    assert s is not None
    assert (s.level, s.level_kind) == (100.25, "pullback")     # the highest high of the last 4 quarters
    assert s.trigger_id == "SOL:short:pullback:100.25"
    assert [(x.side, x.kind) for x in setups] == [("short", "pullback")]


def test_pullback_short_just_outside_the_touch_does_not_fire():
    s = snap_short(price=99.875, vwap_24h=101.0)
    assert one(run(pullback_short(touch=100.2), s), "short", "pullback") is None


# --- reclaim ------------------------------------------------------------------------------------------

def test_reclaim_long_fires_at_the_sweep_and_spike_boundaries():
    setups = run(reclaim_long(), snap(price=99.625, liq=LIQ_LONG))
    s = one(setups, "long", "reclaim")
    assert s is not None
    assert (s.level, s.level_kind) == (99.5, "asia_low")
    assert s.trigger_id == "SOL:long:reclaim:99.5"
    assert [(x.side, x.kind) for x in setups] == [("long", "reclaim")]


def test_reclaim_long_needs_a_sweep_of_a_fifth_of_an_atr():
    assert one(run(reclaim_long(sweep=99.4375), snap(price=99.625, liq=LIQ_LONG)), "long", "reclaim") is None


def test_reclaim_long_needs_a_close_strictly_back_above():
    assert one(run(reclaim_long(close=99.5), snap(price=99.5, liq=LIQ_LONG)), "long", "reclaim") is None


def test_reclaim_with_no_confirmation_known_gives_no_setup():
    w = reclaim_long()
    for t in list(w.rows["5m"]):
        w.put("5m", t, buy=None)               # taker flow unknown: no CVD divergence can be seen
    assert one(run(w, snap(price=99.625, liq={})), "long", "reclaim") is None


def test_reclaim_with_known_but_missing_confirmation_gives_no_setup():
    s = snap(price=99.625, liq=liq(long_usd_15m=1_990_000.0))        # 1.99 x, and flat taker flow
    assert one(run(reclaim_long(), s), "long", "reclaim") is None
    s = snap(price=99.625, liq=liq(long_usd_15m=0.0, avg_15m_6h_long=0.0))   # nothing liquidated at all
    assert one(run(reclaim_long(), s), "long", "reclaim") is None


def test_reclaim_confirmed_by_cvd_divergence():
    s = one(run(cvd_divergence_bars(reclaim_long()), snap(price=99.625, liq={})), "long", "reclaim")
    assert s is not None
    assert s.components["setup"] == 0.7 and s.components["flow"] == 1.0


def test_reclaim_takes_the_highest_reclaimed_level_for_a_long():
    w = reclaim_long(sweep=99.25).put("1d", YESTERDAY, l=99.4375)      # both swept by >= 0.125
    s = one(run(w, snap(price=99.625, liq=LIQ_LONG)), "long", "reclaim")
    assert (s.level, s.level_kind) == (99.5, "asia_low")


def test_reclaim_of_the_latest_confirmed_15m_swing_low():
    w = World()
    for t, low in zip((TS - 5400, TS - 4500, TS - 3600, TS - 2700, TS - 1800),
                      (99.875, 99.8125, 99.6875, 99.8125, 99.875)):
        w.put("15m", t, o=99.9375, l=low)          # a swing low at 11:00, confirmed by 11:30's close
    reclaim_long(w, sweep=99.5625, close=99.75)
    s = one(run(w, snap(price=99.75, liq=LIQ_LONG)), "long", "reclaim")
    assert (s.level, s.level_kind) == (99.6875, "swing_15m_low")
    assert s.trigger_id == f"SOL:long:reclaim:{round_tick(99.6875, SYM, SCFG)}"


def test_reclaim_of_the_prior_days_low():
    w = World().put("1d", YESTERDAY, l=99.0)
    w.p(o=99.5, h=99.5625, l=98.875, c=98.9375)        # 0.2 x ATR(15m) under 99.0 (and under Asia's 99.5)
    w.b(o=98.9375, h=99.3125, l=98.9375, c=99.25)      # back above 99.0, still under 99.5
    s = one(run(w, snap(price=99.25, liq=LIQ_LONG)), "long", "reclaim")
    assert (s.level, s.level_kind) == (99.0, "prior_day_low")


def test_donchian_and_pivot_levels_are_never_reclaim_levels():
    # the spec's three reclaim levels are the 15m swing, the prior day's and today's Asia extreme; a
    # Donchian low or a 1h pivot low swept and closed back above gives no reclaim
    w = World().d(20, l=99.375)                        # the lowest low of the 48 bars before b
    w.b(o=99.5, h=99.5, l=99.25, c=99.4375)            # b sweeps it by 0.2 x ATR(15m), closes back above
    setups = run(w, snap(price=99.4375, liq=LIQ_LONG))
    assert one(setups, "long", "reclaim") is None
    w = World()                                        # the unmitigated 1h pivot low at 97.5
    w.b(o=97.75, h=97.875, l=97.375, c=97.625)
    assert one(run(w, snap(price=97.625, liq=LIQ_LONG)), "long", "reclaim") is None


def test_reclaim_reads_the_asia_low_as_it_stood_when_b_opened():
    # b = [07:55, 08:00): the Asia session was not over when b opened, so its low is no level yet
    early = WED + 8 * 3600
    s = snap(ts=float(early), price=99.625, liq=LIQ_LONG)
    assert one(run(reclaim_long(World(ts=early)), s), "long", "reclaim") is None
    late = early + 300                                 # b = [08:00, 08:05)
    s = one(run(reclaim_long(World(ts=late)), snap(ts=float(late), price=99.625, liq=LIQ_LONG)), "long", "reclaim")
    assert (s.level, s.level_kind) == (99.5, "asia_low")


def test_reclaim_short_fires_at_the_sweep_and_spike_boundaries():
    setups = run(reclaim_short(), snap_short(price=100.125, liq=LIQ_SHORT))
    s = one(setups, "short", "reclaim")
    assert s is not None
    assert (s.level, s.level_kind) == (100.25, "asia_high")
    assert s.trigger_id == "SOL:short:reclaim:100.25"
    assert [(x.side, x.kind) for x in setups] == [("short", "reclaim")]


def test_reclaim_short_of_the_prior_days_high():
    # the mirror of the prior day's low: the day's high swept and closed back under, the Asia high not
    w = World().put("1d", YESTERDAY, h=101.0)
    w.p(o=100.5, h=101.125, l=100.4375, c=101.0625)      # 0.2 x ATR(15m) over 101.0 (and over Asia's 100.25)
    w.b(o=101.0625, h=101.0625, l=100.6875, c=100.75)    # back under 101.0, still over 100.25
    s = one(run(w, snap_short(price=100.75, liq=LIQ_SHORT)), "short", "reclaim")
    assert (s.level, s.level_kind) == (101.0, "prior_day_high")


def test_reclaim_short_of_the_latest_confirmed_15m_swing_high():
    w = World()
    for t, high in zip((TS - 5400, TS - 4500, TS - 3600, TS - 2700, TS - 1800),
                       (100.125, 100.1875, 100.3125, 100.1875, 100.125)):
        w.put("15m", t, o=100.0625, h=high)               # a swing high at 11:00, confirmed by 11:30's close
    reclaim_short(w, sweep=100.4375, close=100.25)        # closes on the Asia high: that one is not reclaimed
    s = one(run(w, snap_short(price=100.25, liq=LIQ_SHORT)), "short", "reclaim")
    assert (s.level, s.level_kind) == (100.3125, "swing_15m_high")
    assert s.trigger_id == f"SOL:short:reclaim:{round_tick(100.3125, SYM, SCFG)}"


def test_reclaim_short_needs_its_own_side_of_the_liquidations():
    # long liquidations confirm a long reclaim, never a short one
    assert one(run(reclaim_short(), snap_short(price=100.125, liq=LIQ_LONG)), "short", "reclaim") is None


def test_reclaim_short_boundaries():
    s = snap_short(price=100.125, liq=LIQ_SHORT)
    assert one(run(reclaim_short(sweep=100.3125), s), "short", "reclaim") is None
    assert one(run(reclaim_short(close=100.25), snap_short(price=100.25, liq=LIQ_SHORT)), "short", "reclaim") is None


# --- donchian -----------------------------------------------------------------------------------------

def test_donchian_long_fires_above_the_twelve_bar_high():
    s = one(run(donchian_long(), snap(price=100.3125)), "long", "donchian")
    assert s is not None
    assert (s.level, s.level_kind) == (100.25, "donchian")
    assert s.trigger_id == "SOL:long:donchian:100.25"


def test_donchian_long_close_on_the_high_does_not_fire():
    assert one(run(donchian_long(close=100.25), snap(price=100.25)), "long", "donchian") is None


def test_donchian_short_fires_below_the_twelve_bar_low():
    s = one(run(donchian_short(), snap_short(price=99.4375)), "short", "donchian")
    assert s is not None and (s.level, s.trigger_id) == (99.5, "SOL:short:donchian:99.5")
    assert one(run(donchian_short(close=99.5), snap_short(price=99.5)), "short", "donchian") is None


def test_donchian_with_a_hole_in_its_window_does_not_fire_and_no_bar_is_invented():
    w = donchian_long().drop("5m", BT - 5 * 300)
    setups = run(w, snap(price=100.3125))
    assert one(setups, "long", "donchian") is None
    brk = one(setups, "long", "breakout")              # the Asia high still breaks; no Donchian level exists
    assert brk is not None and brk.level_kind == "asia_high"


# --- swing: the 4h bar closes beyond the extreme of the 30 4h bars before it ------------------------------

H4 = 4 * 3600
LAST_4H = TS - H4                        # open of the 4h bar that closed at TS


def swing_long(w: World | None = None, close: float = 100.5) -> World:
    """The 4h bar that closed at TS ends above the high (100.25) of the 30 4h bars before it."""
    w = w or World()
    w.put("4h", LAST_4H, o=100.0, h=max(100.75, close), l=99.875, c=close)
    return w


def swing_short(w: World | None = None, close: float = 99.25) -> World:
    """The 4h bar that closed at TS ends below the low (99.5) of the 30 4h bars before it."""
    w = w or World()
    w.put("4h", LAST_4H, o=100.0, h=100.125, l=99.0, c=close)
    return w


def test_swing_long_fires_when_the_4h_bar_closes_above_the_30_bar_high():
    s = one(run(swing_long(), snap(price=100.5)), "long", "swing")
    assert s is not None and s.ts == TS
    assert (s.level, s.level_kind, s.trigger_id) == (100.25, "donchian_4h", "SOL:long:swing:100.25")


def test_swing_long_close_on_the_high_does_not_fire():
    assert run(swing_long(close=100.25), snap(price=100.25)) == []


def test_swing_short_fires_below_the_30_bar_low():
    s = one(run(swing_short(), snap_short(price=99.25)), "short", "swing")
    assert s is not None and (s.level, s.level_kind, s.trigger_id) == (99.5, "donchian_4h", "SOL:short:swing:99.5")
    assert run(swing_short(close=99.5), snap_short(price=99.5)) == []


def test_swing_reads_exactly_the_bars_of_its_lookback():
    older = swing_long().put("4h", LAST_4H - 31 * H4, h=101.0)        # one bar too old to count
    assert one(run(older, snap(price=100.5)), "long", "swing").level == 100.25
    oldest = swing_long().put("4h", LAST_4H - 30 * H4, h=101.0)       # the oldest bar of the 30
    assert run(oldest, snap(price=100.5)) == []
    newest = swing_long().put("4h", LAST_4H - H4, h=101.0)            # the bar right before the trigger bar
    assert run(newest, snap(price=100.5)) == []
    assert one(run(oldest, snap(price=100.5), cfg(swing_lookback=29)), "long", "swing").level == 100.25


def test_swing_with_a_hole_in_its_4h_window_does_not_fire_and_no_bar_is_invented():
    assert run(swing_long().drop("4h", LAST_4H - 7 * H4), snap(price=100.5)) == []
    short = swing_long()
    for t in sorted(short.rows["4h"])[:-30]:                           # the trigger bar and only 29 before it
        short.drop("4h", t)
    assert run(short, snap(price=100.5)) == []


def test_swing_needs_the_4h_bar_that_just_closed():
    w = swing_long().drop("4h", LAST_4H)                               # not closed yet: its last minute is missing
    w.put("4h", LAST_4H - H4, o=100.0, h=100.75, l=99.875, c=100.5)    # the bar before it did break out
    assert run(w, snap(price=100.5)) == []


@pytest.mark.parametrize("late, fires", [(0, True), (300, True), (600, False), (3600, False)])
def test_swing_fires_on_the_decision_bars_of_the_five_minutes_after_the_4h_close(late, fires):
    # one late or missing minute must not lose a signal that comes once in four hours; the trigger id is
    # the same on every one of these bars, so a book still acts on it once
    w = swing_long(World(ts=TS + late))
    s = one(run(w, snap(ts=float(TS + late), price=100.5)), "long", "swing")
    assert (s is not None) == fires
    if fires:
        assert s.trigger_id == "SOL:long:swing:100.25" and s.ts == TS + late


def test_swing_stop_is_three_4h_atrs_from_the_price_on_its_own_basis():
    s = one(run(swing_long(), snap(price=100.5)), "long", "swing")
    assert s.stops == {"4h": 93.0} and s.stop == 93.0                  # 100.5 - 3 x ATR(4h) 2.5
    assert s.features["stop_pct"] == {"4h": 7.5 / 100.5}
    assert s.atr == 0.625                                              # Setup.atr stays ATR(15m)
    short = one(run(swing_short(), snap_short(price=99.25)), "short", "swing")
    assert short.stops == {"4h": 106.75} and short.stop == 106.75
    wide = one(run(swing_long(), snap(price=100.5), cfg(swing_stop_atr=4.0)), "long", "swing")
    assert wide.stops == {"4h": 90.5}


def test_swing_without_the_4h_atr_has_no_stop():
    s = one(run(swing_long(), snap(price=100.5, atr=atr_without("4h"))), "long", "swing")
    assert s.stops == {"4h": None} and s.stop is None and s.room_r == {"4h": None}
    assert s.blockers["no_stop"] == "not enough history yet"
    assert s.features["stop_pct"] == {"4h": None}


def test_swing_room_is_measured_from_its_own_stop():
    s = one(run(swing_long(), snap(price=100.5)), "long", "swing")
    assert s.target == 102.5 and s.room_r == {"4h": 2.0 / 7.5}
    assert s.reasons[7] == "0.2R of room to 102.50"


def test_swing_reasons_name_the_4h_breakout():
    s = one(run(swing_long(), snap(price=100.5)), "long", "swing")
    assert s.reasons[1] == "4h closed above the 30-bar high 100.25"
    assert s.reasons[2] == "Buyers took 58% of taker volume over 15m, CVD agrees"
    assert s.components["setup"] == 0.4 and len(s.reasons) == 8
    short = one(run(swing_short(), snap_short(price=99.25)), "short", "swing")
    assert short.reasons[1] == "4h closed below the 30-bar low 99.50"


def test_swing_is_allowed_in_every_regime_and_is_never_a_chase():
    for regime in ("trend", "range", "chop", "unknown"):
        s = one(run(swing_long(close=101.5), snap(price=101.5, regime=regime)), "long", "swing")
        assert "regime" not in s.blockers and "chase" not in s.blockers      # 2 ATR(15m) past the level


def test_the_other_kinds_keep_their_two_bases_next_to_a_swing():
    setups = run(swing_long(breakout_long()))
    kinds = [x.kind for x in setups]
    assert kinds[0] == "breakout" and kinds[-1] == "swing" and kinds.count("swing") == 1
    for x in setups:
        bases = {"4h"} if x.kind == "swing" else {"15m", "5m"}
        assert set(x.stops) == set(x.room_r) == set(x.features["stop_pct"]) == bases


def test_strategy_refuses_a_swing_lookback_that_is_not_a_whole_number_of_bars():
    for bad in (0, -3, 2.5, True, "30", None):
        with pytest.raises(ValueError, match="swing_lookback"):
            Strategy(cfg(swing_lookback=bad), RCFG, COSTS)


# --- swing1h: the same rule on 1h bars, the 1h bar closes beyond the extreme of the 120 before it ----------

H1 = 3600
LAST_1H = TS - H1                        # open of the 1h bar that closed at TS
# The background's two 1h pivots (102.5 sixty bars back, 97.5 seventy bars back) are the 120-bar extremes.


def swing1h_long(w: World | None = None, close: float = 103.0) -> World:
    """The 1h bar that closed at TS ends above the high (102.5) of the 120 1h bars before it."""
    w = w or World()
    w.put("1h", LAST_1H, o=100.0, h=max(103.25, close), l=99.875, c=close)
    return w


def swing1h_short(w: World | None = None, close: float = 97.0) -> World:
    """The 1h bar that closed at TS ends below the low (97.5) of the 120 1h bars before it."""
    w = w or World()
    w.put("1h", LAST_1H, o=100.0, h=100.125, l=min(96.75, close), c=close)
    return w


def test_swing1h_long_fires_when_the_1h_bar_closes_above_the_120_bar_high():
    s = one(run(swing1h_long(), snap(price=103.0)), "long", "swing1h")
    assert s is not None and s.ts == TS
    assert (s.level, s.level_kind, s.trigger_id) == (102.5, "donchian_1h", "SOL:long:swing1h:102.5")


def test_swing1h_close_on_the_edge_does_not_fire_and_the_4h_kind_is_not_touched():
    assert run(swing1h_long(close=102.5), snap(price=102.5)) == []
    assert run(swing1h_short(close=97.5), snap_short(price=97.5)) == []
    assert [x.kind for x in run(swing1h_long(), snap(price=103.0))] == ["swing1h"]      # no 4h breakout with it
    assert [x.kind for x in run(swing_long(), snap(price=100.5))] == ["swing"]          # and no 1h one with a 4h


def test_swing1h_short_fires_below_the_120_bar_low():
    s = one(run(swing1h_short(), snap_short(price=97.0)), "short", "swing1h")
    assert s is not None and (s.level, s.level_kind, s.trigger_id) == (97.5, "donchian_1h", "SOL:short:swing1h:97.5")


def test_swing1h_reads_exactly_the_bars_of_its_own_lookback():
    older = swing1h_long().put("1h", LAST_1H - 121 * H1, h=104.0)     # one bar too old to count
    assert one(run(older, snap(price=103.0)), "long", "swing1h").level == 102.5
    oldest = swing1h_long().put("1h", LAST_1H - 120 * H1, h=104.0)    # the oldest bar of the 120
    assert run(oldest, snap(price=103.0)) == []
    newest = swing1h_long().put("1h", LAST_1H - H1, h=104.0)          # the bar right before the trigger bar
    assert run(newest, snap(price=103.0)) == []
    assert one(run(oldest, snap(price=103.0), cfg(swing1h_lookback=119)), "long", "swing1h").level == 102.5
    # the 4h kind's lookback is its own setting: changing it leaves the 1h window alone
    assert one(run(oldest, snap(price=103.0), cfg(swing_lookback=29)), "long", "swing1h") is None


def test_swing1h_with_a_hole_in_its_1h_window_does_not_fire_and_no_bar_is_invented():
    assert run(swing1h_long().drop("1h", LAST_1H - 7 * H1), snap(price=103.0)) == []
    short = swing1h_long()
    for t in sorted(short.rows["1h"])[:-120]:                          # the trigger bar and only 119 before it
        short.drop("1h", t)
    assert run(short, snap(price=103.0)) == []


def test_swing1h_needs_the_1h_bar_that_just_closed():
    w = swing1h_long().drop("1h", LAST_1H)                             # not closed yet
    w.put("1h", LAST_1H - H1, o=100.0, h=103.25, l=99.875, c=103.0)    # the bar before it did break out
    assert run(w, snap(price=103.0)) == []


@pytest.mark.parametrize("late, fires", [(0, True), (300, True), (600, False), (3600, False)])
def test_swing1h_fires_on_the_decision_bars_of_the_five_minutes_after_the_1h_close(late, fires):
    w = swing1h_long(World(ts=TS + late))
    s = one(run(w, snap(ts=float(TS + late), price=103.0)), "long", "swing1h")
    assert (s is not None) == fires
    if fires:
        assert s.trigger_id == "SOL:long:swing1h:102.5" and s.ts == TS + late


def test_swing1h_stop_is_three_1h_atrs_from_the_price_on_its_own_basis():
    s = one(run(swing1h_long(), snap(price=103.0)), "long", "swing1h")
    assert s.stops == {"1h": 99.25} and s.stop == 99.25                # 103 - 3 x ATR(1h) 1.25
    assert s.features["stop_pct"] == {"1h": 3.75 / 103.0} and set(s.room_r) == {"1h"}
    assert s.atr == 0.625                                              # Setup.atr stays ATR(15m)
    short = one(run(swing1h_short(), snap_short(price=97.0)), "short", "swing1h")
    assert short.stops == {"1h": 100.75} and short.stop == 100.75
    wide = one(run(swing1h_long(), snap(price=103.0), cfg(swing1h_stop_atr=4.0)), "long", "swing1h")
    assert wide.stops == {"1h": 98.0}
    # the 4h kind's multiple is its own setting
    assert one(run(swing1h_long(), snap(price=103.0), cfg(swing_stop_atr=4.0)), "long", "swing1h").stops == {"1h": 99.25}


def test_swing1h_without_the_1h_atr_has_no_stop():
    s = one(run(swing1h_long(), snap(price=103.0, atr=atr_without("1h"))), "long", "swing1h")
    assert s.stops == {"1h": None} and s.stop is None and s.room_r == {"1h": None}
    assert s.blockers["no_stop"] == "not enough history yet"
    assert s.features["stop_pct"] == {"1h": None}


def test_swing1h_reasons_name_the_1h_breakout():
    s = one(run(swing1h_long(), snap(price=103.0)), "long", "swing1h")
    # 103 is 2.4 hourly ATRs above the 24h VWAP (100): the sentence says so, as it does for every kind
    assert s.reasons[1] == "1h closed above the 120-bar high 102.50; already 2.4 hourly ATRs above the 24h VWAP"
    assert s.reasons[2] == "Buyers took 58% of taker volume over 15m, CVD agrees"
    assert s.components["setup"] == 0.1 and len(s.reasons) == 8
    short = one(run(swing1h_short(), snap_short(price=97.0)), "short", "swing1h")
    assert short.reasons[1] == "1h closed below the 120-bar low 97.50; already 2.4 hourly ATRs below the 24h VWAP"


def test_swing1h_is_allowed_in_every_regime_and_is_never_a_chase():
    for regime in ("trend", "range", "chop", "unknown"):
        s = one(run(swing1h_long(close=105.0), snap(price=105.0, regime=regime)), "long", "swing1h")
        assert "regime" not in s.blockers and "chase" not in s.blockers      # 4 ATR(15m) past the level
    blocked = one(run(swing1h_long(), snap(price=103.0, regime="chop"),
                      cfg(allowed_regimes={**SCFG["allowed_regimes"], "swing1h": ["trend"]})), "long", "swing1h")
    assert blocked.blockers["regime"].endswith("1h breakouts need a trend")


def test_both_long_hold_kinds_fire_together_each_on_its_own_basis_after_the_intraday_kinds():
    setups = run(swing1h_long(swing_long(breakout_long())))
    kinds = [x.kind for x in setups]
    assert kinds[0] == "breakout" and kinds[-2:] == ["swing", "swing1h"]
    for x in setups:
        bases = {"swing": {"4h"}, "swing1h": {"1h"}}.get(x.kind, {"15m", "5m"})
        assert set(x.stops) == set(x.room_r) == set(x.features["stop_pct"]) == bases


def test_strategy_refuses_a_swing1h_lookback_that_is_not_a_whole_number_of_bars():
    for bad in (0, -3, 2.5, True, "120", None):
        with pytest.raises(ValueError, match="swing1h_lookback"):
            Strategy(cfg(swing1h_lookback=bad), RCFG, COSTS)


# --- bars, gaps and history ---------------------------------------------------------------------------

def test_no_trigger_bar_or_previous_bar_means_no_setup():
    assert run(breakout_long().drop("5m", BT)) == []
    assert run(breakout_long().drop("5m", BT - 300)) == []


def test_an_unusable_snapshot_time_gives_no_setup():
    for ts in (math.nan, math.inf, None):
        assert run(breakout_long(), snap(ts=ts)) == []


def test_setup_time_is_the_close_of_the_trigger_bar():
    s = one(run(breakout_long(), snap(ts=float(TS + 7))), "long", "breakout")
    assert s.ts == TS


def test_a_bar_that_closes_after_the_snapshot_is_never_read():
    w = World(ts=TS + 300)                             # the store already holds the 12:00 bar
    w.put("1d", YESTERDAY, h=100.5)
    w.d(2, o=100.0, h=100.5, l=99.875, c=100.5)        # 11:50 = p for a decision at 12:00
    w.d(1, o=100.5, h=101.0, l=100.4375, c=100.875, v=17.0, buy=10.0)   # 11:55 = b
    w.b(o=100.875, h=100.875, l=99.0, c=99.25)         # 12:00 closes at 12:05: not known at 12:00
    s = one(run(w, snap()), "long", "breakout")
    assert s is not None and s.ts == TS and s.level == 100.5


def test_too_little_room_history_blocks_with_room_unknown():
    w = breakout_long()
    for t in sorted(w.rows["1h"])[:-150]:
        w.drop("1h", t)
    s = one(run(w), "long", "breakout")
    assert s.blockers["room_unknown"] == "room unknown: not enough history for the levels ahead"
    assert s.room_r == {"15m": None, "5m": None} and s.target is None
    assert s.reasons[-1] == "Room unknown: not enough history for the levels ahead"


def test_short_decision_history_scores_what_is_known_and_invents_nothing():
    w = breakout_long()
    for t in sorted(w.rows["5m"])[:-10]:
        w.drop("5m", t)
    setups = run(w)
    s = one(setups, "long", "breakout")
    assert s is not None and s.level_kind == "prior_day_high"
    assert one(setups, "long", "donchian") is None     # 12 bars before b do not exist
    assert s.components["setup"] == 0.8                # no 20-bar volume average: no volume bonus
    assert s.components["participation"] == pytest.approx(0.4)
    assert s.components["context"] == 0.7              # the failed-breakout check is unknown: penalty
    assert s.stops["5m"] == pytest.approx(99.4375)


def test_decision_timeframe_15m_reads_15m_bars():
    w = World()
    w.put("1d", YESTERDAY, h=100.5)
    w.put("15m", TS - 1800, o=100.0, h=100.5, l=99.875, c=100.5)
    w.put("15m", TS - 900, o=100.5, h=101.0, l=100.4375, c=100.875)
    s = one(run(w, decision_tf="15m"), "long", "breakout")
    assert s is not None and s.ts == TS and s.level == 100.5
    assert s.stops["5m"] == 99.5 - 0.2 * 0.625         # the decision timeframe's ATR is ATR(15m)


def store_with_later_bars(w: World, k: int = 10) -> BarStore:
    """w's store plus k wild bars after the last one of every timeframe: bars that closed after the
    decision, as a replayed store, or one read by a decision computed late, holds them."""
    st = BarStore([w.symbol])
    m = w.scale
    for tf in ("1d", "4h", "1h", "15m", "5m"):
        rows = [Bar(t, r["o"] * m, r["h"] * m, r["l"] * m, r["c"] * m, r["v"], r["buy_v"])
                for t, r in sorted(w.rows[tf].items())]
        last = rows[-1].t
        rows += [Bar(last + (i + 1) * STEPS[tf], 300.0, 500.0, 1.0, 2.0, 1000.0, 999.0) for i in range(k)]
        assert st.seed(w.symbol, tf, rows, until=w.ts + 40 * DAY) == len(rows)
    return st


@pytest.mark.parametrize("make, s, tf", [
    pytest.param(breakout_long, snap(), "5m", id="breakout-long"),
    pytest.param(breakout_short, snap_short(), "5m", id="breakout-short"),
    pytest.param(based, snap(price=100.625), "5m", id="donchian-base"),
    pytest.param(pullback_long, snap(price=100.125, vwap_24h=99.0), "5m", id="pullback"),
    pytest.param(reclaim_long, snap(price=99.625, liq=LIQ_LONG), "5m", id="reclaim"),
    pytest.param(donchian_long, snap(price=100.3125), "5m", id="donchian"),
    pytest.param(lambda: World().put("1d", YESTERDAY, h=100.5)
                 .put("15m", TS - 1800, o=100.0, h=100.5, l=99.875, c=100.5)
                 .put("15m", TS - 900, o=100.5, h=101.0, l=100.4375, c=100.875), snap(), "15m", id="15m"),
])
def test_bars_stored_after_the_decision_never_shorten_a_window(make, s, tf):
    # every read filters by close time first and takes its tail after, so ten bars that closed after
    # snap.ts in every timeframe change nothing (a fixed extra read would have lost the oldest bars)
    w = make()
    expected = run(w, s, decision_tf=tf)
    assert expected                                    # something fired: every window was read
    assert Strategy(SCFG, RCFG, COSTS, tf).evaluate(s, store_with_later_bars(w)) == expected


# --- stops --------------------------------------------------------------------------------------------

def test_stops_for_a_long_breakout():
    s = one(run(breakout_long()), "long", "breakout")
    assert s.stops == {"15m": 100.1875, "5m": 99.4375}    # L - 0.5 ATR(15m); lowest of 3 bars - 0.2 ATR(5m)
    assert s.stop == s.stops["15m"]


def test_stops_for_a_short_breakout():
    s = one(run(breakout_short(), snap_short()), "short", "breakout")
    assert s.stops == {"15m": 99.5625, "5m": 100.3125}


def test_breakout_stop_takes_the_tighter_of_the_level_and_the_15m_swing():
    w = breakout_long()
    for k, low in zip((5, 4, 3, 2, 1), (100.375, 100.4375, 100.3125, 100.4375, 100.375)):
        w.put("15m", TS - k * 900, o=100.4375, h=100.75, l=low, c=100.625)
    s = one(run(w), "long", "breakout")
    assert s.stops["15m"] == 100.25                     # swing 100.3125 - 0.1 ATR beats L - 0.5 ATR


def test_breakout_stop_ignores_a_swing_above_entry():
    w = breakout_long()
    for k, low in zip((5, 4, 3, 2, 1), (101.0625, 101.125, 101.0, 101.125, 101.0625)):
        w.put("15m", TS - k * 900, o=101.125, h=101.4375, l=low, c=101.3125)
    s = one(run(w), "long", "breakout")
    assert s.stops["15m"] == 100.1875


def test_a_closer_stop_moves_out_to_the_floor_never_in():
    s = one(run(breakout_long(), snap(price=100.75)), "long", "breakout")
    assert s.stops["15m"] == 100.125                   # 100.1875 is 0.5625 away: out to 1 x ATR(15m)
    wide = one(run(breakout_long()), "long", "breakout")
    assert wide.stops["15m"] == 100.1875               # 0.6875 away: wider than the floor, left alone


def test_the_15m_floor_is_risk_stop_floor_with_the_cost_part():
    s = snap(atr={**ATR, "15m": 0.125})                # tiny ATR: the cost floor (0.58% at 1bp spread) rules
    setup = one(run(breakout_long(), s), "long", "breakout")
    floor = stop_floor(100.875, 0.125, "15m", SCFG, RCFG, COSTS, 0.0001)
    assert floor == pytest.approx(0.005814 * 100.875)
    assert 100.875 - setup.stops["15m"] >= floor
    assert 100.875 - setup.stops["15m"] == pytest.approx(floor, abs=1e-9)


def test_the_5m_floor_is_min_stop_pct_only():
    w = breakout_long()
    w.d(2, o=100.4375, h=100.5, l=100.375, c=100.4375)
    w.p(o=100.4375, h=100.5, l=100.4375, c=100.5)
    s = one(run(w, snap(price=100.5)), "long", "breakout")
    gap = 100.5 - s.stops["5m"]
    assert gap >= RCFG["min_stop_pct"] * 100.5
    assert gap == pytest.approx(0.0025 * 100.5, abs=1e-9)      # not the 0.58% cost floor
    assert s.stops["15m"] == 99.875


def test_a_5m_stop_that_cannot_be_computed_is_none_without_a_blocker():
    s = one(run(breakout_long(), snap(atr=atr_without("5m"))), "long", "breakout")
    assert s.stops["5m"] is None and s.room_r["5m"] is None
    assert "no_stop" not in s.blockers and s.features["stop_pct"]["5m"] is None
    s = one(run(breakout_long().drop("5m", BT - 600)), "long", "breakout")     # one of the last 3 bars missing
    assert s.stops["5m"] is None and "no_stop" not in s.blockers


def test_no_default_stop_without_the_15m_atr():
    setups = run(breakout_long(), snap(atr=atr_without("15m")))
    s = one(setups, "long", "breakout")
    assert s.stop is None and s.stops["15m"] is None and s.atr is None
    assert s.blockers["no_stop"] == "not enough history yet"
    assert s.stops["5m"] == 99.4375                    # the 5m basis does not need ATR(15m)
    assert one(setups, "long", "pullback") is None     # a pullback cannot even be seen without it


def test_pullback_and_reclaim_stops():
    pb = one(run(pullback_long(), snap(price=100.125, vwap_24h=99.0)), "long", "pullback")
    assert pb.stops == {"15m": 99.34375, "5m": 99.421875}     # low - 0.25 ATR(15m); lowest of 4 - 0.25 ATR(5m)
    rc = one(run(reclaim_long(), snap(price=99.625, liq=LIQ_LONG)), "long", "reclaim")
    assert rc.stops == {"15m": 99.0, "5m": 99.3125}           # sweep - 0.2 ATR(15m) floored; sweep - 0.2 ATR(5m)
    rs = one(run(reclaim_short(), snap_short(price=100.125, liq=LIQ_SHORT)), "short", "reclaim")
    assert rs.stops == {"15m": 100.75, "5m": 100.4375}
    ps = one(run(pullback_short(), snap_short(price=99.875, vwap_24h=101.0)), "short", "pullback")
    assert ps.stops["15m"] == 100.5                           # high + 0.25 ATR is 0.53 away: out to 1 x ATR


def test_unknown_price_blocks_and_leaves_no_stop_and_no_room():
    s = one(run(breakout_long(), snap(price=None)), "long", "breakout")
    assert s.entry is None and s.stops == {"15m": None, "5m": None} and s.room_r == {"15m": None, "5m": None}
    assert s.blockers["price_unknown"] == "price unknown: no recent trade price"
    assert s.blockers["no_stop"] == "no stop: price unknown"
    assert s.blockers["extension"] == "extension unknown: price unknown"
    assert s.target is None


# --- target and room ----------------------------------------------------------------------------------

def test_room_to_the_nearest_target_beyond_entry():
    s = one(run(breakout_long()), "long", "breakout")
    assert s.target == 102.5 and s.features["target_kind"] == "pivot_1h"
    assert s.room_r["15m"] == pytest.approx(1.625 / 0.6875)
    assert s.room_r["5m"] == pytest.approx(1.625 / 1.4375)


def test_a_level_within_a_tenth_of_the_hourly_atr_is_not_the_target():
    w = breakout_long()
    for t in range(WED - 9 * DAY, WED - 2 * DAY, DAY):          # last week (Mon 6th .. Sun 12th)
        w.put("1d", t, h=101.0)                               # exactly entry + 0.1 x ATR(1h)
    assert one(run(w), "long", "breakout").target == 102.5
    for t in range(WED - 9 * DAY, WED - 2 * DAY, DAY):
        w.put("1d", t, h=101.0625)
    s = one(run(w), "long", "breakout")
    assert (s.target, s.features["target_kind"]) == (101.0625, "prior_week_high")
    assert s.room_r["15m"] == pytest.approx(0.1875 / 0.6875)


def test_open_sky_gives_infinite_room():
    w = breakout_long().put("1h", align(TS, "1h") - 61 * 3600, h=100.25)     # the pivot high is gone
    for t in list(w.rows["1d"]):
        w.put("1d", t, h=100.5)
    s = one(run(w), "long", "breakout")
    assert s.target is None and s.room_r == {"15m": math.inf, "5m": math.inf}
    assert "room_unknown" not in s.blockers
    assert s.reasons[-1] == "Open sky: no level ahead"


def test_room_for_a_short():
    s = one(run(breakout_short(), snap_short()), "short", "breakout")
    assert s.target == 97.5 and s.room_r["15m"] == 2.0


# --- components ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("side, bias, expected", [
    ("long", 0.82, 0.82), ("long", -0.5, 0.0), ("long", None, 0.0), ("long", 1.5, 1.0),
    ("short", -0.6, 0.6), ("short", 0.3, 0.0),
])
def test_trend_component(side, bias, expected):
    if side == "long":
        s = one(run(breakout_long(), snap(bias=bias)), side, "breakout")
    else:
        s = one(run(breakout_short(), snap_short(bias=bias)), side, "breakout")
    assert s.components["trend"] == pytest.approx(expected)


def test_setup_component_breakout_gets_every_bonus():
    s = one(run(breakout_long()), "long", "breakout")
    assert s.components["setup"] == 1.0
    s = one(run(breakout_short(), snap_short()), "short", "breakout")
    assert s.components["setup"] == 1.0


def test_setup_component_breakout_partial_bonuses():
    w = breakout_long().b(o=100.5, h=101.25, l=100.4375, c=100.75, v=14.0)     # mid-range, 1.4x volume
    assert one(run(w, snap(price=100.75)), "long", "breakout").components["setup"] == 0.6   # the level only
    s = one(run(donchian_long(), snap(price=100.3125)), "long", "breakout")     # Asia high: no level bonus
    assert s.components["setup"] == 0.6                                         # top quarter only
    d = one(run(breakout_long()), "long", "donchian")                           # top + volume, no level bonus
    assert d.components["setup"] == 0.8


def test_setup_component_top_quarter_and_volume_boundaries():
    w = breakout_long().b(o=100.5, h=101.0, l=100.5, c=100.875, v=15.0)
    assert one(run(w), "long", "breakout").components["setup"] == 1.0          # exactly 75% and exactly 1.5x
    w = breakout_long().b(o=100.5, h=101.0, l=100.5, c=100.875, v=14.875)
    assert one(run(w), "long", "breakout").components["setup"] == 0.8


def test_setup_component_pullback_bonuses():
    s = one(run(pullback_long(), snap(price=100.125, vwap_24h=99.0)), "long", "pullback")
    assert s.components["setup"] == 0.6                                         # 1h strength 0.8 only
    w = pullback_long().b(o=99.875, h=100.25, l=99.625, c=100.125)              # lower wick exactly 40%
    weak = {**UP, "1h": TrendState("1h", 1, 0.49)}
    s = one(run(w, snap(price=100.125, vwap_24h=99.0, trends=weak)), "long", "pullback")
    assert s.components["setup"] == 0.6                                         # the wick only


def test_setup_component_pullback_held_the_ema50():
    w = pullback_long()
    quarters = sorted(w.rows["15m"])
    for t in quarters[:200]:
        w.put("15m", t, o=89.75, h=90.25, l=89.5, c=90.0)
    for t in quarters[-4:]:
        w.put("15m", t, o=99.9375, l=99.875)
    closes = [w.rows["15m"][t]["c"] for t in quarters]
    assert ema_last(closes, 20) == 100.0 and ema_last(closes, 50) < 99.875     # the scenario holds
    s = one(run(w, snap(price=100.125, vwap_24h=99.0)), "long", "pullback")
    assert s.level == 99.875
    assert s.components["setup"] == 0.8                                         # held EMA50 + 1h strength


def test_setup_component_pullback_low_exactly_on_the_ema50_holds_it():
    w = pullback_long()
    quarters = sorted(w.rows["15m"])
    for t in quarters[-4:]:
        w.put("15m", t, o=100.0, l=100.0, c=100.0)
    assert ema_last([w.rows["15m"][t]["c"] for t in quarters], 50) == 100.0
    s = one(run(w, snap(price=100.125, vwap_24h=99.0)), "long", "pullback")
    assert s.level == 100.0
    assert s.components["setup"] == 0.8                                         # held EMA50 + 1h strength


def test_setup_component_pullback_trend_strength_at_exactly_one_half():
    half = {**UP, "1h": TrendState("1h", 1, 0.5)}
    s = one(run(pullback_long(), snap(price=100.125, vwap_24h=99.0, trends=half)), "long", "pullback")
    assert s.components["setup"] == 0.6


def test_setup_component_reclaim_bonuses():
    s = one(run(reclaim_long(), snap(price=99.625, liq=LIQ_LONG)), "long", "reclaim")
    assert s.components["setup"] == 0.7
    s = one(run(cvd_divergence_bars(reclaim_long()), snap(price=99.625, liq=LIQ_LONG)), "long", "reclaim")
    assert s.components["setup"] == 1.0


@pytest.mark.parametrize("vwap, setup", [
    pytest.param(99.0, 1.0, id="exactly-1.5-atr-above"),
    pytest.param(98.9375, 0.7, id="1.55-atr-above"),
    pytest.param(101.5, 1.0, id="long-below-the-vwap"),
    pytest.param(None, 0.7, id="vwap-unknown"),
])
def test_signed_extension_penalty_for_a_long(vwap, setup):
    s = one(run(breakout_long(), snap(vwap_24h=vwap)), "long", "breakout")
    assert s.components["setup"] == setup


def test_signed_extension_penalty_with_unknown_hourly_atr():
    s = one(run(breakout_long(), snap(atr=atr_without("1h"))), "long", "breakout")
    assert s.components["setup"] == 0.7 and s.features["ext_atr"] is None


def test_signed_extension_penalty_for_a_short():
    s = one(run(breakout_short(), snap_short(vwap_24h=100.875)), "short", "breakout")
    assert s.features["ext_atr"] == pytest.approx(1.6) and s.components["setup"] == 0.7
    s = one(run(breakout_short(), snap_short(vwap_24h=98.0)), "short", "breakout")
    assert s.features["ext_atr"] == pytest.approx(-0.7) and s.components["setup"] == 1.0   # short above VWAP


@pytest.mark.parametrize("flow, expected", [
    ({"buy_ratio_15m": 0.58, "cvd_slope_30m": 0.2}, 1.0),
    ({"buy_ratio_15m": 0.525, "cvd_slope_30m": 0.2}, 0.65),
    ({"buy_ratio_15m": 0.58, "cvd_slope_30m": -0.2}, 0.7),
    ({"buy_ratio_15m": 0.5, "cvd_slope_30m": 0.0}, 0.0),
    ({"buy_ratio_15m": 0.45, "cvd_slope_30m": None}, 0.0),
    ({}, 0.0),
])
def test_flow_component_for_a_breakout(flow, expected):
    s = one(run(breakout_long(), snap(flow=flow)), "long", "breakout")
    assert s.components["flow"] == pytest.approx(expected)


def test_flow_unknown_scores_zero_with_its_reason():
    s = one(run(breakout_long(), snap(flow={})), "long", "breakout")
    assert s.components["flow"] == 0.0 and s.reasons[2] == "taker flow unavailable"


@pytest.mark.parametrize("world, make, side, kind, over", [
    pytest.param(breakout_long, snap, "long", "breakout", {"cvd_slope_30m": 0.2}, id="long-breakout"),
    pytest.param(breakout_short, snap_short, "short", "breakout", {"cvd_slope_30m": -0.2}, id="short-breakout"),
    pytest.param(donchian_long, snap, "long", "donchian", {"cvd_slope_30m": 0.2}, id="long-donchian"),
])
def test_flow_without_the_15m_buy_ratio_scores_zero_even_when_cvd_agrees(world, make, side, kind, over):
    # Spec 6.7: unknown taker flow scores 0 with the reason "taker flow unavailable". An agreeing CVD
    # slope alone must not earn the 0.3 while the reason tells the owner the flow is unavailable.
    extra = {"price": 100.3125} if kind == "donchian" else {}
    s = one(run(world(), make(flow={"buy_ratio_15m": None, **over}, **extra)), side, kind)
    assert s.reasons[2] == "taker flow unavailable"
    assert s.components["flow"] == 0.0


def test_flow_component_for_a_short_breakout():
    s = one(run(breakout_short(), snap_short()), "short", "breakout")
    assert s.components["flow"] == pytest.approx(1.0)          # sellers 58%, CVD falling


def test_flow_component_for_a_pullback():
    w = pullback_long()
    for i in (1, 2, 3):
        w.d(i, buy=4.5)                                        # the dip: buyers 45%
    w.b(buy=5.25)                                              # b: buyers 52.5%
    s = one(run(w, snap(price=100.125, vwap_24h=99.0)), "long", "pullback")
    assert s.components["flow"] == pytest.approx(0.4 * 0.5 + 0.6 * 0.5)
    w.d(2, buy=None)                                           # one dip bar's taker flow unknown
    s = one(run(w, snap(price=100.125, vwap_24h=99.0)), "long", "pullback")
    assert s.components["flow"] == pytest.approx(0.3)


def test_flow_component_for_a_reclaim():
    s = one(run(reclaim_long(), snap(price=99.625, liq=LIQ_LONG)), "long", "reclaim")
    assert s.components["flow"] == 0.5


@pytest.mark.parametrize("volume_z, expected", [(1.5, 0.9), (0.75, 0.75), (None, 0.5), (-0.5, 0.5), (2.0, 1.0)])
def test_participation_component_for_a_breakout(volume_z, expected):
    s = one(run(breakout_long(), snap(volume_z=volume_z)), "long", "breakout")
    assert s.components["participation"] == pytest.approx(expected)


@pytest.mark.parametrize("b_v, expected", [(15.0, 0.9), (14.875, 0.4)])
def test_participation_breakout_bar_at_exactly_one_and_a_half_times_the_mean(b_v, expected):
    s = one(run(breakout_long().b(v=b_v)), "long", "breakout")              # the 20 bars before: v = 10
    assert s.components["participation"] == pytest.approx(expected)


@pytest.mark.parametrize("b_v, expected", [(10.0, 0.4), (9.875, 0.0)])
def test_participation_pullback_bar_at_exactly_the_20_bar_mean(b_v, expected):
    s = one(run(pullback_long().b(v=b_v), snap(price=100.125, vwap_24h=99.0)), "long", "pullback")
    assert s.components["participation"] == pytest.approx(expected)              # a busy dip: no quiet part


@pytest.mark.parametrize("dip_v, expected", [(6.0, 1.0), (8.0, 1.0), (8.25, 0.4)])
def test_participation_component_for_a_pullback(dip_v, expected):
    w = pullback_long()
    for i in (1, 2, 3):
        w.d(i, v=dip_v)                                        # a quiet dip: <= 0.8 x the 12 bars before it
    s = one(run(w, snap(price=100.125, vwap_24h=99.0)), "long", "pullback")
    assert s.components["participation"] == pytest.approx(expected)


def test_participation_component_for_a_reclaim():
    s = one(run(reclaim_long(), snap(price=99.625, liq=LIQ_LONG, volume_z=0.75)), "long", "reclaim")
    assert s.components["participation"] == pytest.approx(0.5)
    s = one(run(reclaim_long(), snap(price=99.625, liq=LIQ_LONG, volume_z=None)), "long", "reclaim")
    assert s.components["participation"] == 0.0


@pytest.mark.parametrize("over, expected", [
    pytest.param({}, 1.0, id="new-longs-flat-funding"),
    pytest.param({"oi_change_1h": 0.002}, 0.7, id="oi-flat"),
    pytest.param({"oi_change_1h": 0.003}, 1.0, id="oi-at-the-flat-edge"),
    pytest.param({"price_change_1h": 0.003}, 0.7, id="price-change-under-a-quarter-atr"),
    pytest.param({"price_change_1h": 0.25 * 1.25 / 100.875}, 1.0, id="price-change-at-a-quarter-atr"),
    pytest.param({"oi_change_1h": -0.012}, 0.64, id="squeeze"),
    pytest.param({"price_change_1h": -0.01}, 0.4, id="price-against"),
    pytest.param({"oi_change_1h": None}, 0.4, id="oi-unknown"),
    pytest.param({"price_change_1h": None}, 0.4, id="price-change-unknown"),
    pytest.param({"oi_change_1h": 0.002, "price_change_1h": None}, 0.7, id="oi-flat-price-change-unknown"),
    pytest.param({"oi_change_1h": 0.002, "atr": atr_without("1h")}, 0.7, id="oi-flat-atr1h-unknown"),
    pytest.param({"atr": atr_without("1h")}, 0.4, id="atr1h-unknown"),
    pytest.param({"funding_8h": 0.0003}, 0.8, id="funding-half-way-to-crowded"),
    pytest.param({"funding_8h": -0.0003}, 1.0, id="shorts-pay"),
    pytest.param({"funding_8h": 0.0005}, 0.6, id="funding-at-crowded"),
    pytest.param({"funding_8h": 0.0001}, 1.0, id="funding-flat-edge"),
    pytest.param({"funding_8h": None}, 0.6, id="funding-unknown"),
])
def test_positioning_component(over, expected):
    s = one(run(breakout_long(), snap(**over)), "long", "breakout")
    assert s.components["positioning"] == pytest.approx(expected)


@pytest.mark.parametrize("over, expected", [
    pytest.param({"price_change_1h": -0.01, "funding_8h": -0.00004}, 1.0, id="trapped-shorts"),
    pytest.param({"price_change_1h": -0.01, "funding_8h": 0.0}, 1.0, id="trapped-shorts-at-zero-funding"),
    pytest.param({"price_change_1h": -0.01, "funding_8h": 0.0002}, 0.3, id="longs-paying"),
    pytest.param({"price_change_1h": -0.01, "oi_change_1h": -0.012, "funding_8h": -0.00004}, 0.4, id="oi-fell"),
    pytest.param({"price_change_1h": -0.01, "funding_8h": None}, 0.0, id="funding-unknown"),
])
def test_positioning_component_for_a_reclaim(over, expected):
    s = one(run(reclaim_long(), snap(price=99.625, liq=LIQ_LONG, **over)), "long", "reclaim")
    assert s.components["positioning"] == pytest.approx(expected)


@pytest.mark.parametrize("regime, expected", [("trend", 1.0), ("range", 0.6), ("unknown", 0.6), ("chop", 1.0),
                                               ("sideways", 0.6), (None, 0.6)])
def test_context_component_regime(regime, expected):
    s = one(run(breakout_long(), snap(regime=regime)), "long", "breakout")
    assert s.components["context"] == expected


def test_context_opposing_wick_on_the_last_closed_15m_bar():
    w = breakout_long().put("15m", TS - 900, o=99.75, h=100.25, l=99.5, c=99.875)     # upper wick exactly 50%
    assert one(run(w), "long", "breakout").components["context"] == 0.6
    w = breakout_long().put("15m", TS - 900, o=99.75, h=100.25, l=99.5, c=99.9375)    # 41.7%
    assert one(run(w), "long", "breakout").components["context"] == 1.0
    w = breakout_short().put("15m", TS - 900, o=100.0, h=100.25, l=99.5, c=100.125)   # lower wick 67%
    assert one(run(w, snap_short()), "short", "breakout").components["context"] == 0.6
    w = breakout_long().drop("15m", TS - 900)                                          # unknown: full penalty
    assert one(run(w), "long", "breakout").components["context"] == 0.6


def test_context_recent_failed_breakout():
    w = breakout_long().put("5m", BT - 15 * 300, o=100.0, h=100.5, l=99.875, c=100.375)   # broke out, fell back
    assert one(run(w), "long", "breakout").components["context"] == 0.7
    w = breakout_long().drop("5m", BT - 30 * 300)          # a hole in the 36-bar window: unknown, full penalty
    assert one(run(w), "long", "breakout").components["context"] == 0.7


def test_context_clamps_at_zero():
    w = breakout_long().put("5m", BT - 15 * 300, o=100.0, h=100.5, l=99.875, c=100.375)
    w.put("15m", TS - 900, o=99.75, h=100.25, l=99.5, c=99.875)
    assert one(run(w, snap(regime="unknown")), "long", "breakout").components["context"] == 0.0


def test_score_is_the_weighted_sum_rounded_to_a_tenth():
    s = one(run(breakout_long()), "long", "breakout")
    assert s.components == pytest.approx({"trend": 0.82, "setup": 1.0, "flow": 1.0, "participation": 0.9,
                                          "positioning": 1.0, "context": 1.0})
    assert s.score == 93.6
    weights = {"trend": 50, "setup": 10, "flow": 10, "participation": 10, "positioning": 10, "context": 10}
    s = one(run(breakout_long(), scfg=cfg(weights=weights)), "long", "breakout")
    assert s.score == 90.0
    s = one(run(breakout_long(), snap(flow={"buy_ratio_15m": 0.525, "cvd_slope_30m": 0.2})), "long", "breakout")
    expected = round(math.fsum(SCFG["weights"][k] * s.components[k] for k in SCFG["weights"]), 1)
    assert s.score == expected and s.score == round(s.score, 1)


def test_unknown_inputs_never_crash_and_never_score():
    junk = snap(bias=math.nan, coverage="full", volume_z=math.inf, oi_change_1h=True, price_change_1h=None,
                funding_8h=math.nan, flow={"buy_ratio_15m": "0.6", "cvd_slope_30m": math.nan}, vwap_24h=-5.0,
                atr={"15m": math.nan, "1h": -1.0, "5m": None}, trends={"1h": "up"}, liq="lots", news=None,
                polymarket=7, events=None, stale=None, readiness=None, structure_15m=True, spread_frac=math.nan)
    s = one(run(breakout_long(), junk), "long", "breakout")
    assert s is not None
    assert s.components["trend"] == 0.0 and s.components["flow"] == 0.0 and s.components["positioning"] == 0.0
    assert s.components["participation"] == 0.5        # only b's own 1.7x volume counts
    assert s.stops == {"15m": None, "5m": None}
    for code in ("coverage", "event", "no_stop", "bias", "structure", "extension"):
        assert code in s.blockers
    assert s.features["news_count_1h"] is None and s.features["fed_cut_next"] is None


# --- blockers -----------------------------------------------------------------------------------------

CPI_SOON = {"blackout": True, "next_title": "CPI m/m", "next_ts": float(TS + 1320), "minutes_to_next": 22.0,
            "kind": "CPI", "source": "forexfactory"}
CPI_NOW = {**CPI_SOON, "next_ts": float(TS - 600), "minutes_to_next": 0.0}
FIXED = {"blackout": True, "next_title": "US data window 08:25-08:50 New York time (no calendar)",
         "next_ts": float(TS - 300), "minutes_to_next": 0.0, "kind": None, "source": "fixed_windows"}


@pytest.mark.parametrize("over, code, sentence", [
    ({"price": None}, "price_unknown", "price unknown: no recent trade price"),
    ({"stale": ["trades", "ctx"]}, "stale", "data stale: trades"),
    ({"stale": ["venue_switch", "gap", "bar_1m"]}, "stale",
     "data stale: 1m bars, a hole in the 1m bars, the bar venue just switched"),
    ({"readiness": ["4h trend 120/255 bars"]}, "not_ready", "not ready: 4h trend 120/255 bars"),
    ({"readiness": ["a 1/2 bars", "b 1/2 bars", "c 1/2 bars", "d 1/2 bars", "e 1/2 bars"]}, "not_ready",
     "not ready: a 1/2 bars; b 1/2 bars; c 1/2 bars and 2 more"),
    ({"coverage": 0.67}, "coverage", "higher timeframes unknown (coverage 0.67)"),
    ({"coverage": None}, "coverage", "higher timeframes unknown (coverage unknown)"),
    ({"events": CPI_SOON}, "event", "CPI in 22 min: no new entries around high-impact releases"),
    ({"events": CPI_NOW}, "event", "CPI window now: no new entries around high-impact releases"),
    ({"events": FIXED}, "event",
     "US data window 08:25-08:50 New York time (no calendar): no new entries around high-impact releases"),
    ({"events": FAIL_CLOSED}, "event", "event calendar unknown: no new entries until it is known"),
    ({"events": {}}, "event", "event calendar unknown: no new entries until it is known"),
    ({"cascade": True}, "cascade", "liquidation cascade in progress: wait for it to settle"),
    ({"cascade": None}, "cascade", "cascade guard blind: no liquidation feed and no price-shock data"),
    ({"atr": atr_without("15m")}, "no_stop", "not enough history yet"),
    ({"bias": 0.12}, "bias", "against the higher-timeframe trend (bias +0.12)"),
    ({"bias": None}, "bias", "higher-timeframe trend unknown"),
    ({"structure_15m": 0}, "structure", "15m structure is not up"),
    ({"structure_15m": None}, "structure", "15m structure is unknown"),
    ({"trends": {**UP, "1d": TrendState("1d", -1, 0.6)}}, "daily", "the daily trend is down"),
    ({"vwap_24h": 97.375}, "extension", "too extended: 2.8 hourly ATRs above the 24h VWAP"),
    ({"vwap_24h": None}, "extension", "extension unknown: 24h VWAP not ready"),
    ({"atr": atr_without("1h")}, "extension", "extension unknown: 1h ATR not ready"),
    ({"price": 101.0625}, "chase", "chasing: 0.9 ATR past the level"),
    ({"funding_8h": 0.0012}, "funding", "funding crowded: +0.12%/8h"),
])
def test_each_blocker_with_its_plain_sentence(over, code, sentence):
    s = one(run(breakout_long(), snap(**over)), "long", "breakout")
    assert s is not None                            # a blocked setup is still returned
    assert s.blockers[code] == sentence
    assert not s.ok
    assert set(s.blockers) <= SAFETY_BLOCKERS | FILTER_BLOCKERS


@pytest.mark.parametrize("over", [
    pytest.param({"coverage": 0.8}, id="coverage-at-the-minimum"),
    pytest.param({"bias": 0.4}, id="bias-at-the-minimum"),
    pytest.param({"vwap_24h": 97.75}, id="extension-exactly-2.5"),
    pytest.param({"price": 100.96875}, id="chase-exactly-0.75"),
    pytest.param({"funding_8h": 0.001}, id="funding-exactly-twice-crowded"),
    pytest.param({"trends": {**UP, "1d": TrendState("1d", -1, 0.0, INSUFFICIENT)}}, id="daily-unknown"),
    pytest.param({"stale": ["book", "liquidations", "headlines", "polymarket", "ctx"]}, id="other-stale-inputs"),
])
def test_blocker_boundaries_do_not_block(over):
    s = one(run(breakout_long(), snap(**over)), "long", "breakout")
    assert s.blockers == {}


def test_short_blocker_sentences():
    s = one(run(breakout_short(), snap_short(structure_15m=1)), "short", "breakout")
    assert s.blockers["structure"] == "15m structure is not down"
    s = one(run(breakout_short(), snap_short(trends={**DOWN, "1d": TrendState("1d", 1, 0.5)})), "short", "breakout")
    assert s.blockers["daily"] == "the daily trend is up"
    s = one(run(breakout_short(), snap_short(vwap_24h=102.125)), "short", "breakout")
    assert s.blockers["extension"] == "too extended: 2.6 hourly ATRs below the 24h VWAP"
    s = one(run(breakout_short(), snap_short(funding_8h=-0.0012)), "short", "breakout")
    assert s.blockers["funding"] == "funding crowded: -0.12%/8h"
    s = one(run(breakout_short(), snap_short(bias=-0.12)), "short", "breakout")
    assert s.blockers["bias"] == "against the higher-timeframe trend (bias -0.12)"


def test_room_unknown_and_security_blockers():
    s = one(run(breakout_long(), snap(news={"count_1h": 3, "sentiment_1h": -0.6, "security_alert": True,
                                            "top": None})), "long", "breakout")
    assert "security" not in s.blockers                     # news_guard "observe" only records it
    s = one(run(breakout_long(), snap(news={"count_1h": 3, "sentiment_1h": -0.6, "security_alert": True,
                                            "top": None}), scfg=cfg(news_guard="enforce")), "long", "breakout")
    assert s.blockers["security"] == "security alert: a hack, exploit or depeg headline about SOL in the last hour"
    s = one(run(breakout_long(), snap(news={"count_1h": 0, "sentiment_1h": None, "security_alert": False,
                                            "top": None}), scfg=cfg(news_guard="enforce")), "long", "breakout")
    assert "security" not in s.blockers


def test_regime_blocker_names_the_regime_the_adx_and_what_the_kind_needs():
    s = one(run(breakout_long(), snap(regime="range")), "long", "breakout")
    assert re.fullmatch(r"ranging \(ADX \d+\): breakouts need a trend", s.blockers["regime"])
    s = one(run(breakout_long(), snap(regime="unknown")), "long", "breakout")
    assert re.fullmatch(r"regime unclear \(ADX \d+\): breakouts need a trend", s.blockers["regime"])
    s = one(run(reclaim_long(), snap(price=99.625, liq=LIQ_LONG, regime="chop")), "long", "reclaim")
    assert re.fullmatch(r"choppy \(ADX \d+\): reclaims need a trend or a range", s.blockers["regime"])
    d = one(run(breakout_long(), snap(regime="chop")), "long", "donchian")
    assert re.fullmatch(r"choppy \(ADX \d+\): Donchian breakouts need a trend or a range", d.blockers["regime"])
    rc = one(run(reclaim_long(), snap(price=99.625, liq=LIQ_LONG, regime="range")), "long", "reclaim")
    assert "regime" not in rc.blockers


def test_regime_blocker_without_adx_history():
    w = breakout_long()
    for t in sorted(w.rows["1h"])[:-100]:
        w.drop("1h", t)
    s = one(run(w, snap(regime="range")), "long", "breakout")
    assert s.blockers["regime"] == "ranging: breakouts need a trend"


def test_chase_applies_to_donchian_setups_but_not_to_pullbacks_or_reclaims():
    d = one(run(breakout_long(), snap(price=101.0625)), "long", "donchian")
    assert d.blockers["chase"] == "chasing: 0.9 ATR past the level"
    pb = one(run(pullback_long(), snap(price=101.0625, vwap_24h=99.0)), "long", "pullback")
    assert "chase" not in pb.blockers


def test_blockers_are_listed_in_the_spec_order():
    s = one(run(breakout_long(), snap(funding_8h=0.0012, bias=0.1, cascade=True, stale=["trades"], coverage=0.5,
                                      structure_15m=0)), "long", "breakout")
    assert list(s.blockers) == ["stale", "coverage", "cascade", "bias", "structure", "funding"]


# --- reasons and features -----------------------------------------------------------------------------

def test_reasons_are_one_plain_line_per_component():
    s = one(run(breakout_long()), "long", "breakout")
    assert len(s.reasons) == 8
    assert s.reasons[0] == "Higher timeframes up: 1w ▲ 1d ▲ 4h ▲ 1h ▲ 15m ▲ (bias +0.82)"
    assert s.reasons[1] == "5m closed above yesterday's high 100.50 on 1.7x volume"
    assert s.reasons[2] == "Buyers took 58% of taker volume over 15m, CVD agrees"
    assert s.reasons[3] == "Volume +1.5σ vs the same 15 minutes on earlier days; 5m bar 1.7x the 20-bar average"
    assert s.reasons[4] == "OI +1.2% in 1h with price up: new longs"
    assert s.reasons[5] == "Funding +0.004%/8h: not crowded"
    assert re.fullmatch(r"Trending \(ADX \d+\)", s.reasons[6])
    assert s.reasons[7] == "2.3R of room to 102.50"


def breakout_at(ts: int) -> World:
    """breakout_long at another decision time: b breaks the prior UTC day's high 100.5 (price 100.875)."""
    w = World(ts=ts)
    w.put("1d", align(ts, "1d") - DAY, h=100.5)
    w.p(o=100.0, h=100.5, l=99.875, c=100.5)
    w.b(o=100.5, h=101.0, l=100.4375, c=100.875, v=17.0, buy=10.0)
    return w


def volume_reason(tz, ts: int = TS, volume_z: float | None = 1.5) -> str:
    setups = Strategy(SCFG, RCFG, COSTS, tz=tz).evaluate(snap(ts=float(ts), volume_z=volume_z),
                                                         breakout_at(ts).store())
    return one(setups, "long", "breakout").reasons[3]


def test_volume_reason_names_the_day_and_local_time_of_the_baseline_slot():
    # given the zone of the volume baseline's slots, the reason names the slot the volume was compared
    # in, as the spec's "Volume +1.8σ for a Tuesday 09:00 PT". TS is Wednesday 12:00 UTC.
    tail = "; 5m bar 1.7x the 20-bar average"
    assert volume_reason(TZ) == "Volume +1.5σ for a Wednesday 04:00 PT" + tail
    assert volume_reason(None) == "Volume +1.5σ vs the same 15 minutes on earlier days" + tail
    assert volume_reason("America/New_York") == "Volume +1.5σ for a Wednesday 07:00 EST" + tail
    assert volume_reason("Europe/Berlin") == "Volume +1.5σ for a Wednesday 13:00 CET" + tail
    assert volume_reason("UTC") == "Volume +1.5σ for a Wednesday 12:00 UTC" + tail
    # Los Angeles reads PT in summer too; a Saturday is named as the weekend day it is
    assert volume_reason(TZ, utc(2025, 7, 16, 16)) == "Volume +1.5σ for a Wednesday 09:00 PT" + tail
    assert volume_reason("America/New_York", utc(2025, 7, 16, 16)) == "Volume +1.5σ for a Wednesday 12:00 EDT" + tail
    assert volume_reason(TZ, utc(2025, 1, 18, 17)) == "Volume +1.5σ for a Saturday 09:00 PT" + tail
    # the 15 minutes that end at local midnight belong to the day they close (the baseline sorts a
    # sample by its last second): Friday's last slot, compared with weekdays, is "Friday 24:00"
    assert volume_reason(TZ, utc(2025, 1, 18, 8)) == "Volume +1.5σ for a Friday 24:00 PT" + tail
    assert volume_reason(TZ, utc(2025, 1, 18, 8, 5)) == "Volume +1.5σ for a Saturday 00:05 PT" + tail
    # with no z there is no slot to name
    assert volume_reason(TZ, volume_z=None) == "Volume vs earlier days unknown" + tail


def test_strategy_refuses_a_zone_it_cannot_read():
    for tz in ("Not/AZone", "", 5, True):
        with pytest.raises(ValueError):
            Strategy(SCFG, RCFG, COSTS, tz=tz)
    with pytest.raises(TypeError):
        Strategy(SCFG, RCFG, COSTS, "5m", TZ)                # tz is keyword-only
    assert Strategy(SCFG, RCFG, COSTS, tz=TZ).tz == TZ and Strategy(SCFG, RCFG, COSTS).tz is None


def test_reasons_for_a_short_and_unknown_timeframes():
    trends = {**DOWN}
    del trends["1w"]
    s = one(run(breakout_short(), snap_short(trends=trends)), "short", "breakout")
    assert s.reasons[0] == "Higher timeframes down: 1w ? 1d ▼ 4h ▼ 1h ▼ 15m ▼ (bias -0.82)"
    assert s.reasons[1] == "5m closed below yesterday's low 99.25 on 1.7x volume"
    assert s.reasons[2].startswith("Sellers took 58% of taker volume over 15m")
    assert s.reasons[4] == "OI +1.2% in 1h with price down: new shorts"


def test_reasons_mention_the_penalties():
    w = breakout_long().put("15m", TS - 900, o=99.75, h=100.25, l=99.5, c=99.875)
    s = one(run(w, snap(vwap_24h=None, funding_8h=0.0012, regime="range")), "long", "breakout")
    assert s.reasons[1].endswith("; extension unknown")
    assert s.reasons[5] == "Funding +0.12%/8h: crowded"
    assert "upper wick on the last 15m bar" in s.reasons[6] and s.reasons[6].startswith("Ranging")


def test_reasons_say_which_positioning_input_is_unknown():
    s = one(run(breakout_long(), snap(price_change_1h=None, funding_8h=None)), "long", "breakout")
    assert s.reasons[4] == "OI +1.2% in 1h, price change unknown"
    assert s.reasons[5] == "Funding unknown"
    s = one(run(breakout_long(), snap(oi_change_1h=None)), "long", "breakout")
    assert s.reasons[4] == "Open interest change unknown"


def test_features_digest():
    s = one(run(breakout_long()), "long", "breakout")
    f = s.features
    assert set(f) == DIGEST | {"target_kind"}
    assert f["stop_pct"] == {"15m": 0.6875 / 100.875, "5m": 1.4375 / 100.875}
    assert f["room_r"] == s.room_r and f["room_r"] is not s.room_r
    assert (f["bias"], f["coverage"], f["ext_atr"], f["buy_ratio_15m"], f["cvd_slope_30m"]) == (0.82, 1.0, 0.7, 0.58, 0.2)
    assert (f["volume_z"], f["oi_change_1h"], f["funding_8h"], f["regime"], f["spread_frac"]) == (
        1.5, 0.012, 0.00004, "trend", 0.0001)
    assert (f["level"], f["level_kind"], f["cascade"]) == (100.5, "prior_day_high", False)
    assert [f[k] for k in ("news_count_1h", "news_sentiment_1h", "fed_cut_next", "fed_cut_d24h")] == [None] * 4


def test_features_carry_news_and_polymarket_when_known():
    s = snap(news={"count_1h": 3, "sentiment_1h": -0.25, "security_alert": False, "top": None},
             polymarket={"fed": [], "fed_cut_next": 0.62, "fed_cut_d24h": -0.03})
    f = one(run(breakout_long(), s), "long", "breakout").features
    assert (f["news_count_1h"], f["news_sentiment_1h"], f["fed_cut_next"], f["fed_cut_d24h"]) == (3, -0.25, 0.62, -0.03)


def test_trigger_ids_and_reason_prices_use_the_symbol_tick():
    k = 980.0
    w = breakout_long(World(symbol="BTC", scale=k))
    s = snap(symbol="BTC", price=100.875 * k, atr={tf: v * k for tf, v in ATR.items()}, vwap_24h=100.0 * k)
    brk = one(run(w, s), "long", "breakout")
    assert brk.trigger_id == "BTC:long:breakout:98490.0"
    assert brk.reasons[1] == "5m closed above yesterday's high 98,490 on 1.7x volume"
    assert brk.reasons[7] == "2.3R of room to 100,450"


# --- output order and determinism -------------------------------------------------------------------

def test_output_order_is_long_before_short_then_the_kind_order():
    w = World().put("1d", YESTERDAY, h=100.75).b(o=100.0, h=101.0, l=99.9375, c=100.5)
    setups = run(w, snap(price=100.5, liq=liq(short_usd_15m=3_000_000.0)))
    assert [(x.side, x.kind) for x in setups] == [("long", "breakout"), ("long", "pullback"),
                                                  ("long", "donchian"), ("short", "reclaim")]
    rc = setups[-1]
    assert (rc.level, rc.level_kind) == (100.75, "prior_day_high")
    assert {"bias", "structure"} <= set(rc.blockers)                   # blocked, still returned
    assert list(SETUP_KINDS) == ["breakout", "pullback", "reclaim", "donchian", "reentry", "swing", "swing1h"]


def test_evaluate_is_deterministic():
    w = breakout_long()
    first = run(w)
    second = run(w)
    assert [(x.side, x.kind) for x in first] == [("long", "breakout"), ("long", "pullback"), ("long", "donchian")]
    assert first == second


def breakout_store_with_minutes() -> BarStore:
    st = breakout_long().store()
    minutes = [Bar(t, 99.75, 100.25, 99.5, 100.0, 1.0, 0.5) for t in range(TS - 1500 * 60, TS - 60, 60)]
    minutes.append(Bar(TS - 60, 100.5, 101.0, 100.4375, 100.875, 1.0, 0.6))
    st.seed(SYM, "1m", minutes, until=TS)
    return st


def test_integration_with_a_snapshot_built_by_features():
    from ctmc.perps.features import build_snapshot
    st = breakout_store_with_minutes()
    s = build_snapshot(SYM, float(TS), st, PCFG, None, events=dict(CLEAR))
    setups = Strategy(SCFG, RCFG, COSTS).evaluate(s, st)
    brk = one(setups, "long", "breakout")
    assert brk is not None and brk.ts == TS and brk.level == 100.5
    assert brk.entry == s.price == 100.875 and brk.atr == s.atr["15m"]
    assert set(brk.features) == DIGEST | {"target_kind"}
    assert set(brk.blockers) <= SAFETY_BLOCKERS | FILTER_BLOCKERS
    assert len(brk.reasons) == 8


def test_integration_a_missing_calendar_fails_closed_with_the_event_blocker():
    from ctmc.perps.features import build_snapshot
    st = breakout_store_with_minutes()
    s = build_snapshot(SYM, float(TS), st, PCFG, None)               # no calendar passed: fail-closed state
    brk = one(Strategy(SCFG, RCFG, COSTS).evaluate(s, st), "long", "breakout")
    assert brk is not None
    assert brk.blockers["event"] == "event calendar unknown: no new entries until it is known"
    assert passes_variant(brk, s, book("loose"), TZ).code in SAFETY_BLOCKERS


def test_integration_a_quiet_quarter_hour_leaves_no_taker_flow_to_score():
    # The last 15 one-minute bars traded nothing after a quarter hour of buying: build_snapshot reports the
    # 15m buy ratio unknown and the 30m CVD slope rising, and the breakout's flow scores 0, not 0.3.
    from ctmc.perps.features import build_snapshot
    st = breakout_long().store()
    minutes = [Bar(t, 99.75, 100.25, 99.5, 100.0, 1.0, 0.5) for t in range(TS - 1500 * 60, TS - 1800, 60)]
    minutes += [Bar(t, 100.0, 100.5, 99.875, 100.5, 1.0, 0.8) for t in range(TS - 1800, TS - 900, 60)]
    minutes += [Bar(t, 100.875, 100.875, 100.875, 100.875, 0.0, 0.0) for t in range(TS - 900, TS, 60)]
    st.seed(SYM, "1m", minutes, until=TS)
    s = build_snapshot(SYM, float(TS), st, PCFG, None, events=dict(CLEAR))
    assert s.flow["buy_ratio_15m"] is None and s.flow["cvd_slope_30m"] > 0
    brk = one(Strategy(SCFG, RCFG, COSTS).evaluate(s, st), "long", "breakout")
    assert brk.reasons[2] == "taker flow unavailable"
    assert brk.components["flow"] == 0.0


# --- passes_variant -----------------------------------------------------------------------------------

def mk(**kw) -> Setup:
    base = dict(symbol=SYM, side="long", ts=float(TS), kind="breakout", trigger_id="SOL:long:breakout:100.5",
                score=75.0, entry=100.875, stop=100.1875, stops={"15m": 100.1875, "5m": 99.4375}, target=102.5,
                room_r={"15m": 2.36, "5m": 1.13}, level=100.5, level_kind="prior_day_high", atr=0.625,
                coverage=1.0, components={"trend": 0.82, "setup": 1.0, "flow": 0.7, "participation": 0.6,
                                          "positioning": 1.0, "context": 1.0},
                reasons=[], blockers={}, features={"target_kind": "pivot_1h"})
    base.update(kw)
    return Setup(**base)


def book(name: str, **over) -> dict:
    out = copy.deepcopy(variant_config(PCFG, name)["strategy"])
    out.update(over)
    return out


BASE = book("base")


def test_a_clean_setup_passes():
    assert passes_variant(mk(), snap(), BASE, TZ) is None


def mk_swing(**kw) -> Setup:
    """A 4h breakout as Strategy._swing builds it: the 4h stop only, a low score, little room."""
    base = dict(kind="swing", trigger_id="SOL:long:swing:100.25", score=22.0, entry=100.5, stop=93.0,
                stops={"4h": 93.0}, room_r={"4h": 0.27}, level=100.25, level_kind="donchian_4h")
    base.update(kw)
    return mk(**base)


def test_the_swing_book_takes_every_4h_breakout_and_nothing_else():
    swing = book("swing")
    assert passes_variant(mk_swing(), snap(), swing, TZ) is None              # score 22 and 0.27R of room: taken
    filters = {code: f"sentence for {code}" for code in FILTER_BLOCKERS}
    assert passes_variant(mk_swing(blockers=filters), snap(), swing, TZ) is None      # the study had no filter
    assert passes_variant(mk_swing(room_r={"4h": math.inf}, target=None), snap(), swing, TZ) is None
    assert passes_variant(mk(), snap(), swing, TZ) == Reject("kind", "breakout setups are not traded by this book")
    assert passes_variant(mk(kind="reentry"), snap(), swing, TZ) == Reject("stop", "no stop for this basis")


def test_no_book_lets_the_swing_book_skip_a_safety_blocker():
    for code in SAFETY_BLOCKERS:
        got = passes_variant(mk_swing(blockers={code: f"sentence for {code}"}), snap(), book("swing"), TZ)
        assert got == Reject(code, f"sentence for {code}")


@pytest.mark.parametrize("name", [n for n in PCFG["variants"] if n != "swing"])
def test_every_other_book_leaves_a_4h_breakout_alone(name):
    got = passes_variant(mk_swing(score=99.0, room_r={"4h": math.inf}, target=None), snap(), book(name), TZ)
    assert got == Reject("kind", "swing setups are not traded by this book")


def test_safety_blockers_come_first_in_the_spec_order_and_cannot_be_ignored():
    s = mk(blockers={"bias": "b", "no_stop": "n", "price_unknown": "p"}, score=10.0, kind="donchian")
    assert passes_variant(s, snap(), BASE, TZ) == Reject("price_unknown", "p")
    s = mk(blockers={"stale": "data stale: trades"})
    assert passes_variant(s, snap(), book("base", ignore_blockers=["stale"]), TZ) == Reject("stale", "data stale: trades")


SPEC_SAFETY = ["price_unknown", "stale", "not_ready", "coverage", "room_unknown", "event", "cascade", "security",
               "no_stop"]
SPEC_FILTER = ["bias", "leader", "structure", "daily", "regime", "extension", "chase", "funding"]


def test_passes_variant_walks_every_blocker_in_the_spec_order():
    assert set(SPEC_SAFETY) == SAFETY_BLOCKERS and set(SPEC_FILTER) == FILTER_BLOCKERS
    codes = SPEC_SAFETY + SPEC_FILTER
    blockers = {code: f"sentence for {code}" for code in reversed(codes)}
    for code in codes:
        assert passes_variant(mk(blockers=dict(blockers)), snap(), BASE, TZ) == Reject(code, f"sentence for {code}")
        del blockers[code]
    assert passes_variant(mk(blockers=blockers), snap(), BASE, TZ) is None


def test_an_unknown_blocker_code_fails_closed():
    s = mk(blockers={"mystery": "something no book knows"})
    assert passes_variant(s, snap(), BASE, TZ) == Reject("mystery", "something no book knows")
    assert passes_variant(s, snap(), book("base", ignore_blockers=["mystery"]), TZ).code == "mystery"
    assert passes_variant(mk(blockers={"bias": "b", "mystery": "m"}), snap(), BASE, TZ).code == "mystery"
    assert passes_variant(mk(blockers={"mystery": "m", "event": "e"}), snap(), BASE, TZ).code == "event"


def test_filter_blockers_in_the_spec_order_unless_ignored():
    s = mk(blockers={"funding": "f", "structure": "s", "regime": "r"})
    assert passes_variant(s, snap(), BASE, TZ) == Reject("structure", "s")
    assert passes_variant(s, snap(), book("loose"), TZ) == Reject("funding", "f")      # ignores regime, structure
    assert passes_variant(s, snap(), book("base", ignore_blockers=["funding", "structure", "regime"]), TZ) is None


def test_kind_not_traded_by_the_book():
    s = mk(kind="donchian", trigger_id="SOL:long:donchian:100.5")
    assert passes_variant(s, snap(), BASE, TZ) == Reject("kind", "donchian setups are not traded by this book")
    assert passes_variant(s, snap(), book("loose"), TZ) is None


def test_stop_basis_stop_and_room_checks():
    stop5m = book("stop5m")
    assert passes_variant(mk(stops={"15m": 100.1875, "5m": None}, room_r={"15m": 2.36, "5m": None}), snap(),
                          stop5m, TZ) == Reject("stop", "no stop for this basis")
    assert passes_variant(mk(room_r={"15m": 2.36, "5m": None}), snap(), stop5m, TZ) == Reject(
        "room_unknown", "room unknown: not enough history for the levels ahead")
    assert passes_variant(mk(room_r={"15m": 1.45, "5m": 5.0}), snap(), BASE, TZ) == Reject(
        "room", "only 1.4R of room to the 1h level at 102.50")
    assert passes_variant(mk(room_r={"15m": 5.0, "5m": 1.13}), snap(), stop5m, TZ).code == "room"
    assert passes_variant(mk(room_r={"15m": 2.0, "5m": 0.1}), snap(), BASE, TZ) is None          # exactly min_rr
    assert passes_variant(mk(room_r={"15m": math.inf, "5m": math.inf}, target=None), snap(), BASE, TZ) is None
    assert passes_variant(mk(room_r={"15m": math.nan, "5m": 1.0}), snap(), BASE, TZ).code == "room_unknown"


def test_room_sentence_names_the_capping_level():
    s = mk(room_r={"15m": 1.97, "5m": 1.0}, target=101.25, features={"target_kind": "prior_day_high"})
    assert passes_variant(s, snap(), BASE, TZ).reason == "only 1.9R of room to yesterday's high at 101.25"
    s = mk(room_r={"15m": 1.0, "5m": 1.0}, features={})
    assert passes_variant(s, snap(), BASE, TZ).reason == "only 1.0R of room to the next level at 102.50"


def test_score_below_the_book_minimum():
    assert passes_variant(mk(score=59.9), snap(), BASE, TZ) == Reject("score", "score 59.9 is below 60")
    assert passes_variant(mk(score=60.0), snap(), BASE, TZ) is None
    assert passes_variant(mk(score=69.9), snap(), book("score70"), TZ).code == "score"


def test_confirm_needs_flow_and_participation():
    confirm = book("confirm")
    weak = mk(components={**mk().components, "flow": 0.49})
    r = passes_variant(weak, snap(), confirm, TZ)
    assert r.code == "confirm" and r.reason == "not confirmed: taker flow 0.49 is below 0.50"
    both = mk(components={**mk().components, "flow": 0.2, "participation": 0.3})
    assert passes_variant(both, snap(), confirm, TZ).reason == (
        "not confirmed: taker flow 0.20 and participation 0.30 are below 0.50")
    edge = mk(components={**mk().components, "flow": 0.5, "participation": 0.5})
    assert passes_variant(edge, snap(), confirm, TZ) is None
    assert passes_variant(weak, snap(), BASE, TZ) is None


def test_min_volume_z_for_breakouts_donchians_and_reclaims_only():
    vol = book("base", min_volume_z=1.0)
    assert passes_variant(mk(), snap(volume_z=0.5), vol, TZ) == Reject(
        "volume", "volume +0.5σ is below this book's +1.0σ")
    assert passes_variant(mk(), snap(volume_z=None), vol, TZ) == Reject(
        "volume", "volume unknown: this book needs +1.0σ")
    assert passes_variant(mk(), snap(volume_z=1.0), vol, TZ) is None
    assert passes_variant(mk(kind="pullback"), snap(volume_z=None), vol, TZ) is None
    assert passes_variant(mk(kind="reclaim"), snap(volume_z=0.2), vol, TZ).code == "volume"


def test_hours_follow_local_time_through_daylight_saving():
    night = book("night")                                       # [0, 4) Pacific
    winter = utc(2025, 1, 15, 11)                               # 03:00 PST: inside
    summer = utc(2025, 7, 16, 11)                               # 04:00 PDT: outside
    assert passes_variant(mk(ts=float(winter)), snap(), night, TZ) is None
    assert passes_variant(mk(ts=float(summer)), snap(), night, TZ) == Reject(
        "hours", "outside this book's hours (00:00-04:00 PDT)")
    assert passes_variant(mk(ts=float(summer - 1)), snap(), night, TZ) is None        # 03:59:59 PDT


@pytest.mark.parametrize("when, inside", [
    pytest.param(utc(2025, 3, 9, 9, 59, 59), True, id="spring-01:59:59-PST"),
    pytest.param(utc(2025, 3, 9, 10), True, id="spring-03:00-PDT-just-after-the-jump"),
    pytest.param(utc(2025, 3, 9, 11), False, id="spring-04:00-PDT"),
    pytest.param(utc(2025, 11, 2, 8, 30), True, id="fall-first-01:30-PDT"),
    pytest.param(utc(2025, 11, 2, 9, 30), True, id="fall-second-01:30-PST"),
    pytest.param(utc(2025, 11, 2, 11, 59, 59), True, id="fall-03:59:59-PST"),
    pytest.param(utc(2025, 11, 2, 12), False, id="fall-04:00-PST"),
])
def test_hours_on_the_daylight_saving_change_days(when, inside):
    r = passes_variant(mk(ts=float(when)), snap(), book("night"), TZ)               # [0, 4) Pacific wall clock
    assert (r is None) is inside


@pytest.mark.parametrize("hours, local, inside", [
    ([22, 2], (23, 30), True), ([22, 2], (1, 59), True), ([22, 2], (2, 0), False), ([22, 2], (21, 59), False),
    ([22, 2], (22, 0), True), ([9.5, 16], (9, 15), False), ([9.5, 16], (9, 45), True), ([5, 5], (5, 0), False),
    ([0, 24], (23, 59), True), ([0, 24], (0, 0), True),
])
def test_hours_window_wraps_past_midnight(hours, local, inside):
    from zoneinfo import ZoneInfo
    ts = datetime(2025, 3, 20, *local, tzinfo=ZoneInfo(TZ)).timestamp()
    r = passes_variant(mk(ts=ts), snap(), book("base", hours_pt=hours), TZ)
    assert (r is None) is inside
    if r is not None:
        assert r.code == "hours"


def test_passes_variant_order_first_failure_wins():
    night = book("night", min_volume_z=1.0, require_confirm=True)
    summer = float(utc(2025, 7, 16, 11))
    bad = dict(kind="donchian", score=10.0, room_r={"15m": 0.5, "5m": 0.5},
               components={**mk().components, "flow": 0.1}, ts=summer)
    assert passes_variant(mk(**bad), snap(volume_z=None), night, TZ).code == "kind"
    bad["kind"] = "breakout"
    assert passes_variant(mk(**bad), snap(volume_z=None), night, TZ).code == "room"
    bad["room_r"] = {"15m": 3.0, "5m": 3.0}
    assert passes_variant(mk(**bad), snap(volume_z=None), night, TZ).code == "score"
    bad["score"] = 90.0
    assert passes_variant(mk(**bad), snap(volume_z=None), night, TZ).code == "confirm"
    bad["components"] = mk().components
    assert passes_variant(mk(**bad), snap(volume_z=None), night, TZ).code == "volume"
    assert passes_variant(mk(**bad), snap(volume_z=2.0), night, TZ).code == "hours"
    bad["ts"] = float(utc(2025, 7, 16, 9))                      # 02:00 PDT
    assert passes_variant(mk(**bad), snap(volume_z=2.0), night, TZ) is None


def test_every_reject_code_is_a_known_skip_code():
    codes = {passes_variant(s, snap(volume_z=None), cfg_, TZ).code for s, cfg_ in [
        (mk(blockers={"event": "e"}), BASE), (mk(blockers={"chase": "c"}), BASE), (mk(kind="donchian"), BASE),
        (mk(stops={"15m": None, "5m": None}), BASE), (mk(room_r={"15m": None, "5m": None}), BASE),
        (mk(room_r={"15m": 0.5, "5m": 0.5}), BASE), (mk(score=1.0), BASE),
        (mk(components={**mk().components, "flow": 0.0}), book("confirm")),
        (mk(), book("base", min_volume_z=0.0)), (mk(ts=float(utc(2025, 7, 16, 18))), book("night")),
    ]}
    assert codes <= SKIP_CODES
    assert codes == {"event", "chase", "kind", "stop", "room_unknown", "room", "score", "confirm", "volume", "hours"}


def test_evaluated_setups_pass_the_base_book():
    s = one(run(breakout_long()), "long", "breakout")
    assert passes_variant(s, snap(), BASE, TZ) is None
    blocked = one(run(breakout_long(), snap(stale=["trades"])), "long", "breakout")
    assert passes_variant(blocked, snap(), BASE, TZ) == Reject("stale", "data stale: trades")
    # the base book needs 2R of room: 2.36R on the 15m basis, but only 1.13R on the 5m one
    assert passes_variant(s, snap(), book("stop5m"), TZ).reason == "only 1.1R of room to the 1h level at 102.50"
