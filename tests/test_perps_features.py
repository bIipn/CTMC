"""Tests for ctmc.perps.features (docs/PERPS_SPEC.md 6.6 and section 5): the input state, the Snapshot,
the exit inputs, htf_bias and readiness. Every bar is synthetic and deterministic (seeded random walks or
hand-built shapes); nothing touches the network, the clock or the disk."""
from __future__ import annotations

import copy
import functools
import inspect
import math
import random
from collections import deque
from dataclasses import replace
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from ctmc.perps.bars import BarStore, align
from ctmc.perps.config import perps_section_config
from ctmc.perps.events import REAL_SOURCES, EventCalendar
from ctmc.perps.features import (InputState, build_snapshot, exit_inputs, htf_bias, readiness,
                                 snapshot_inputs)
from ctmc.perps.indicators import (VolumeBaseline, atr, book_imbalance, buy_ratio, cvd_slope,
                                   rolling_volume, rolling_vwap, session_vwap, structure, swing_points,
                                   trend_state)
from ctmc.perps.models import (INSUFFICIENT, TIMEFRAMES, Bar, BookSnapshot, ExitInputs, MarketCtx,
                               Snapshot, Trade, TrendState)
from ctmc.perps.regime import classify, price_shock

SYM = "BTC"
LA = ZoneInfo("America/Los_Angeles")
PCFG = perps_section_config({})          # validated defaults; tests copy it before changing anything


def utc(y: int, mo: int, d: int, h: int = 0, mi: int = 0) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp())


D0 = utc(2026, 6, 10)                    # a Wednesday, 00:00 UTC
SEAM = D0 + 8 * 3600                     # 08:00 UTC (01:00 PDT): aligned to every timeframe up to 4h
STEP = {"1m": 60, "5m": 300, "10m": 600, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "1d": 86400}
FULL = {"1m": 1500, "5m": 300, "10m": 300, "15m": 300, "30m": 300, "1h": 300, "4h": 300, "1d": 800}
ATR_TFS = {"5m", "15m", "1h", "4h", "1d"}
FLOW_KEYS = {"buy_ratio_5m", "buy_ratio_15m", "buy_ratio_1h", "cvd_slope_30m"}
LIQ_KEYS = {"long_usd_5m", "short_usd_5m", "long_usd_15m", "short_usd_15m", "long_usd_1h", "short_usd_1h",
            "avg_15m_6h_long", "avg_15m_6h_short", "climax"}
FAIL_CLOSED = {"blackout": True, "next_title": None, "next_ts": None, "minutes_to_next": None, "kind": None,
               "source": "none"}
EMPTY_READINESS = [
        "24h VWAP 0/1430 bars",
    "5m trend 0/255 bars", "15m trend 0/255 bars", "1h trend 0/255 bars", "4h trend 0/255 bars",
    "1d trend 0/255 bars", "1w trend 0/105 bars",
    "5m ATR 0/141 bars", "15m ATR 0/141 bars", "1h ATR 0/141 bars", "4h ATR 0/141 bars", "1d ATR 0/141 bars",
    "1h ADX 0/155 bars", "room check 0/200 1h bars", "room check 0/100 4h bars",
    "volume baseline 0/5 days", "prior day level 0/1 bars", "prior week level 0/1 bars",
]


# --- synthetic data ---------------------------------------------------------------------------------

@functools.lru_cache(maxsize=None)
def _walk(start: int, step: int, n: int, seed: int, buy: bool) -> tuple[Bar, ...]:
    rnd = random.Random(seed)
    out, c = [], 100.0
    for i in range(n):
        o = c
        c = o * (1.0 + rnd.uniform(-0.004, 0.0045))
        h = max(o, c) * (1.0 + rnd.uniform(0.0, 0.002))
        l = min(o, c) * (1.0 - rnd.uniform(0.0, 0.002))
        v = 10.0 * (0.5 + rnd.random())
        bv = v * rnd.uniform(0.3, 0.7)
        out.append(Bar(start + i * step, o, h, l, c, v, bv if buy else None))
    return tuple(out)


def walk(start: int, step: int, n: int, seed: int = 1, buy: bool = True) -> list[Bar]:
    """A seeded random walk of closed bars (callers never mutate them: the store copies what it keeps)."""
    return list(_walk(start, step, n, seed, buy))


def full_store(sizes: dict | None = None, *, seam: int = SEAM, buy_1m: bool = True) -> BarStore:
    """Every timeframe seeded to the seam from its own history, as the backtester and a live start do;
    1w and 1M are built from the 1d seed. A size of 0 leaves that timeframe empty."""
    st = BarStore([SYM], venue="binance")
    for i, (tf, n) in enumerate({**FULL, **(sizes or {})}.items()):
        if not n:
            continue
        step = STEP[tf]
        end = seam // step * step
        st.seed(SYM, tf, walk(end - n * step, step, n, seed=10 + i, buy=buy_1m or tf != "1m"), until=seam)
    return st


def baseline_for(*ends: int, days: int = 14) -> VolumeBaseline:
    """Earlier samples of the 5-minute slots that end at `ends`, one per day each, oldest first."""
    bl = VolumeBaseline("America/Los_Angeles")
    for k in range(days, 0, -1):
        for end in ends:
            bl.add(end - k * 86400, 30.0 + 5.0 * (k % 4))
    return bl


def ctx_at(ts: float, oi: float | None = 1000.0, source: str = "binance", rate: float | None = 0.0001,
           interval: float | None = 8.0) -> MarketCtx:
    return MarketCtx(SYM, ts, source, mark=100.0, index=100.0, mid=100.0, funding_rate=rate,
                     funding_interval_h=interval, open_interest=oi)


BOOK = BookSnapshot(SYM, SEAM - 2.0, "binance", bids=[(99.9, 5.0), (99.8, 3.0)], asks=[(100.1, 2.0), (100.2, 4.0)])
EV_FF = {"blackout": False, "next_title": "CPI m/m", "next_ts": SEAM + 2520.0, "minutes_to_next": 42.0,
         "kind": "CPI", "source": "forexfactory"}
NEWS = {"count_1h": 2, "sentiment_1h": 0.1, "security_alert": False, "top": []}
POLY = {"fed": [], "btc": [], "fed_cut_next": None, "fed_cut_d24h": None}
QUIET = {"long_usd_5m": 0.0, "short_usd_5m": 0.0, "long_usd_15m": 0.0, "short_usd_15m": 0.0,
         "long_usd_1h": 0.0, "short_usd_1h": 0.0, "avg_15m_6h_long": 0.0, "avg_15m_6h_short": 0.0,
         "climax": False}
CLIMAX = {"long_usd_5m": 2e6, "short_usd_5m": 0.0, "long_usd_15m": 2e6, "short_usd_15m": 0.0,
          "long_usd_1h": 2e6, "short_usd_1h": 0.0, "avg_15m_6h_long": 2e6 / 24, "avg_15m_6h_short": 0.0,
          "climax": True}


def inputs(now: float = SEAM, **over) -> dict:
    """Every build_snapshot input present and fresh."""
    kw = {"ctx": ctx_at(now - 5.0), "oi_1h_ago": 1000.0, "funding_settled": (now - 1800.0, 0.0001, 8.0),
          "book": BOOK, "liq": dict(QUIET), "events": dict(EV_FF), "news": dict(NEWS),
          "polymarket": dict(POLY), "stale": ()}
    kw.update(over)
    return kw


def live_state(now: float = SEAM) -> InputState:
    """An InputState with every feed fresh: one ctx sample a minute for the last hour, and so on."""
    st = InputState(venue="binance")
    st.last_trade_ts[SYM] = now - 1.0
    st.ctx[SYM] = deque(ctx_at(now - 3600 + 60 * i, oi=1000.0 + i) for i in range(61))
    st.settled[SYM] = (now - 1800.0, 0.0001, 8.0)
    st.book[SYM] = replace(BOOK, ts=now - 2.0)
    st.liq_since["binance"] = now - 7 * 3600
    st.liq[("binance", SYM, "long")] = deque([(align(now, "5m") - 300, 1000.0)])
    st.events = dict(EV_FF)
    st.news = {SYM: dict(NEWS)}
    st.polymarket = dict(POLY)
    return st


def with_cfg(**changes) -> dict:
    """A copy of the defaults with nested changes: with_cfg(decision_tf="1m", strategy={"ema_fast": 10})."""
    cfg = copy.deepcopy(PCFG)
    for key, value in changes.items():
        if isinstance(value, dict):
            cfg[key].update(value)
        else:
            cfg[key] = value
    return cfg


# --- htf_bias ---------------------------------------------------------------------------------------

W = {"1w": 1, "1d": 2, "4h": 2, "1h": 3, "15m": 1}


def tstate(tf: str, d: int, s: float = 0.0, known: bool = True) -> TrendState:
    return TrendState(tf, d, s, "" if known else INSUFFICIENT)


def test_htf_bias_weighted_formula_over_all_weights():
    trends = {"1w": tstate("1w", 1, 1.0), "1d": tstate("1d", 1, 0.5), "4h": tstate("4h", -1, 0.0),
              "1h": tstate("1h", 0, 0.0), "15m": tstate("15m", 1, 0.2)}
    bias, coverage = htf_bias(trends, W)
    assert bias == pytest.approx((1 * 1.0 + 2 * 0.75 - 2 * 0.5 + 0.0 + 1 * 0.6) / 9)
    assert coverage == 1.0


def test_htf_bias_unknown_timeframe_pulls_toward_zero_instead_of_handing_its_weight_on():
    trends = {tf: tstate(tf, 1, 1.0) for tf in W}
    trends["1h"] = tstate("1h", 1, 1.0, known=False)
    bias, coverage = htf_bias(trends, W)
    assert bias == pytest.approx(6 / 9)
    assert coverage == pytest.approx(6 / 9)


def test_htf_bias_missing_timeframe_counts_as_unknown():
    trends = {tf: tstate(tf, -1, 1.0) for tf in W if tf != "1w"}
    bias, coverage = htf_bias(trends, W)
    assert bias == pytest.approx(-8 / 9)
    assert coverage == pytest.approx(8 / 9)


def test_htf_bias_known_flat_timeframes_count_toward_coverage_only():
    assert htf_bias({tf: tstate(tf, 0, 0.7) for tf in W}, W) == (0.0, 1.0)


@pytest.mark.parametrize("trends, weights", [
    ({tf: tstate(tf, 1, 1.0, known=False) for tf in W}, W),
    ({}, W),
    ({tf: tstate(tf, 1, 1.0) for tf in W}, {}),
])
def test_htf_bias_is_none_when_coverage_is_zero(trends, weights):
    assert htf_bias(trends, weights) == (None, 0.0)


def test_htf_bias_ignores_unweighted_timeframes_and_values_that_are_not_trend_states():
    trends = {"5m": tstate("5m", 1, 1.0), "1h": {"direction": 1, "strength": 1.0}, "1d": tstate("1d", 1, 0.0)}
    bias, coverage = htf_bias(trends, W)
    assert bias == pytest.approx(2 * 0.5 / 9)
    assert coverage == pytest.approx(2 / 9)


# --- InputState and snapshot_inputs -----------------------------------------------------------------

def test_input_state_needs_only_the_venue_and_never_shares_its_containers():
    a, b = InputState(venue="binance"), InputState(venue="hyperliquid")
    assert (a.last_trade_ts, a.ctx, a.settled, a.book, a.liq, a.liq_since) == ({}, {}, {}, {}, {}, {})
    assert a.events is None and a.news is None and a.polymarket is None and a.stale_extra == set()
    a.last_trade_ts[SYM] = 1.0
    a.stale_extra.add("venue_switch")
    assert b.last_trade_ts == {} and b.stale_extra == set()


def test_input_state_takes_the_spec_fields_in_order():
    names = [f for f in inspect.signature(InputState).parameters]
    assert names == ["venue", "last_trade_ts", "ctx", "settled", "book", "liq", "liq_since", "events", "news",
                     "polymarket", "stale_extra"]
    st = InputState("binance", {SYM: SEAM}, {}, {}, {}, {}, {}, None, None, None, {"venue_switch"})
    assert snapshot_inputs(st, SYM, SEAM, PCFG)["stale"] == [
        "ctx", "book", "liquidations", "calendar", "headlines", "polymarket", "venue_switch"]


def test_a_partial_settings_dict_falls_back_to_the_defaults():
    st, bl = full_store({"4h": 120}), baseline_for(SEAM)
    assert snapshot_inputs(live_state(), SYM, SEAM, {}) == snapshot_inputs(live_state(), SYM, SEAM, PCFG)
    assert build_snapshot(SYM, SEAM, st, {}, bl, **inputs()) == build_snapshot(SYM, SEAM, st, PCFG, bl, **inputs())
    assert readiness(st, SYM, {}, bl) == readiness(st, SYM, PCFG, bl) == [
        "4h trend 120/255 bars", "4h ATR 120/141 bars"]


def test_a_partial_nested_settings_dict_keeps_the_other_nested_defaults():
    # The settings loader lays a nested map such as trend_ema over the defaults key by key, so one custom
    # pair leaves the weekly EMA 10/20 in place (section 5), and one symbol's floor leaves BTC's 1M floor.
    st, bl = full_store(), baseline_for(SEAM)
    partial = {"strategy": {"trend_ema": {"4h": [10, 30]}, "liq_climax_floor_usd": {"ETH": 1.0}}}
    loaded = perps_section_config(partial)
    assert readiness(st, SYM, partial, bl) == readiness(st, SYM, loaded, bl) == []
    snap = build_snapshot(SYM, SEAM, st, partial, bl, **inputs())
    assert snap == build_snapshot(SYM, SEAM, st, loaded, bl, **inputs())
    assert snap.trends["1w"] == trend_state(st.closed(SYM, "1w"), "1w", 10, 20) and snap.trends["1w"].known
    assert snap.trends["4h"] == trend_state(st.closed(SYM, "4h"), "4h", 10, 30)
    burst = liq_state(SEAM, [(SEAM - 300, 5000.0)])          # far below BTC's 1M floor: no climax
    assert snapshot_inputs(burst, SYM, SEAM, partial)["liq"]["climax"] is False
    assert snapshot_inputs(burst, SYM, SEAM, loaded)["liq"]["climax"] is False


def test_an_impossible_decision_timeframe_is_a_settings_error():
    with pytest.raises(ValueError, match="decision_tf"):
        build_snapshot(SYM, SEAM, full_store(), with_cfg(decision_tf="2h"), None)


def test_a_trade_time_far_in_the_future_is_a_bad_row_not_a_fresh_feed():
    st = live_state()
    st.last_trade_ts[SYM] = SEAM + 299.0
    assert "trades" not in snapshot_inputs(st, SYM, SEAM, PCFG)["stale"]
    st.last_trade_ts[SYM] = SEAM + 3600.0
    assert "trades" in snapshot_inputs(st, SYM, SEAM, PCFG)["stale"]


def test_snapshot_inputs_returns_exactly_the_keyword_arguments_of_build_snapshot():
    params = inspect.signature(build_snapshot).parameters.values()
    keyword_only = {p.name for p in params if p.kind is inspect.Parameter.KEYWORD_ONLY}
    assert set(snapshot_inputs(live_state(), SYM, SEAM, PCFG)) == keyword_only


def test_snapshot_inputs_with_every_feed_fresh():
    st = live_state()
    out = snapshot_inputs(st, SYM, SEAM, PCFG)
    assert out["stale"] == []
    assert out["ctx"] is st.ctx[SYM][-1] and out["ctx"].open_interest == 1060.0
    assert out["oi_1h_ago"] == 1000.0                    # the sample at now - 3600, nearest to an hour ago
    assert out["funding_settled"] is st.settled[SYM]     # rule 3: the rate applied at the last settlement
    assert out["book"] is st.book[SYM]
    assert out["events"] == EV_FF and out["news"] == NEWS and out["polymarket"] == POLY
    assert set(out["liq"]) == LIQ_KEYS and out["liq"]["long_usd_5m"] == 1000.0 and out["liq"]["climax"] is False


def test_snapshot_inputs_with_nothing_seen_names_every_feed():
    out = snapshot_inputs(InputState(venue="binance"), SYM, SEAM, PCFG)
    assert out["stale"] == ["trades", "ctx", "book", "liquidations", "calendar", "headlines", "polymarket"]
    assert out["ctx"] is None and out["oi_1h_ago"] is None and out["funding_settled"] is None
    assert out["book"] is None and out["liq"] == {} and out["events"] is None
    assert out["news"] == {} and out["polymarket"] == {}


@pytest.mark.parametrize("age, stale", [(0.0, False), (30.0, False), (30.5, True)])
def test_trades_are_stale_only_when_older_than_the_limit(age, stale):
    st = live_state()
    st.last_trade_ts[SYM] = SEAM - age
    assert ("trades" in snapshot_inputs(st, SYM, SEAM, PCFG)["stale"]) is stale


@pytest.mark.parametrize("age, stale", [(60.0, False), (60.5, True)])
def test_ctx_older_than_the_limit_is_dropped_with_its_hour_ago_sample(age, stale):
    st = live_state()
    st.ctx[SYM] = deque([ctx_at(SEAM - 3600.0, oi=900.0), ctx_at(SEAM - age, oi=1000.0)])
    out = snapshot_inputs(st, SYM, SEAM, PCFG)
    assert ("ctx" in out["stale"]) is stale
    if stale:
        assert out["ctx"] is None and out["oi_1h_ago"] is None
    else:
        assert out["ctx"].open_interest == 1000.0 and out["oi_1h_ago"] == 900.0


@pytest.mark.parametrize("age, stale", [(45.0, False), (45.5, True)])
def test_book_older_than_the_limit_is_dropped(age, stale):
    st = live_state()
    st.book[SYM] = replace(BOOK, ts=SEAM - age)
    out = snapshot_inputs(st, SYM, SEAM, PCFG)
    assert ("book" in out["stale"]) is stale
    assert (out["book"] is None) is stale


def test_stale_limits_come_from_the_settings():
    st = live_state()
    st.last_trade_ts[SYM] = SEAM - 20.0
    cfg = with_cfg(stale_after_s={"trades": 10})
    assert "trades" in snapshot_inputs(st, SYM, SEAM, cfg)["stale"]


def test_ctx_a_few_seconds_ahead_is_a_venue_clock_but_one_far_ahead_is_a_bad_row():
    st = live_state()
    st.ctx[SYM].append(ctx_at(SEAM + 3.0, oi=2000.0))
    assert snapshot_inputs(st, SYM, SEAM, PCFG)["ctx"].open_interest == 2000.0
    st = live_state()
    st.ctx[SYM].append(ctx_at(SEAM + 3600.0, oi=3000.0))
    assert snapshot_inputs(st, SYM, SEAM, PCFG)["ctx"].open_interest == 1060.0


@pytest.mark.parametrize("ts, expected", [
    (SEAM - 3661.0, None), (SEAM - 3660.0, 777.0), (SEAM - 3600.0, 777.0), (SEAM - 3540.0, 777.0),
    (SEAM - 3539.0, None)])
def test_oi_1h_ago_window_is_inclusive(ts, expected):
    st = live_state()
    st.ctx[SYM] = deque([ctx_at(ts, oi=777.0), ctx_at(SEAM - 1.0, oi=800.0)])
    assert snapshot_inputs(st, SYM, SEAM, PCFG)["oi_1h_ago"] == expected


def test_oi_1h_ago_comes_from_the_same_source_and_the_sample_nearest_an_hour_ago():
    st = live_state()
    st.ctx[SYM] = deque([ctx_at(SEAM - 3630.0, oi=10.0), ctx_at(SEAM - 3600.0, oi=20.0, source="bybit"),
                         ctx_at(SEAM - 3570.0, oi=30.0), ctx_at(SEAM - 1.0, oi=40.0)])
    assert snapshot_inputs(st, SYM, SEAM, PCFG)["oi_1h_ago"] == 10.0     # equally near: the older one
    st.ctx[SYM] = deque([ctx_at(SEAM - 3600.0, oi=20.0, source="bybit"), ctx_at(SEAM - 3590.0, oi=None),
                         ctx_at(SEAM - 3580.0, oi=0.0), ctx_at(SEAM - 1.0, oi=40.0)])
    assert snapshot_inputs(st, SYM, SEAM, PCFG)["oi_1h_ago"] is None     # other source or no usable OI


def test_events_news_and_polymarket_missing_are_stale():
    for empty in (None, {}):
        st = live_state()
        st.events, st.polymarket = empty, empty
        st.news = None if empty is None else {SYM: {}}
        out = snapshot_inputs(st, SYM, SEAM, PCFG)
        assert out["stale"] == ["calendar", "headlines", "polymarket"]
        assert out["events"] is None and out["news"] == {} and out["polymarket"] == {}
    st = live_state()
    st.news = {"ETH": dict(NEWS)}
    assert snapshot_inputs(st, SYM, SEAM, PCFG)["stale"] == ["headlines"]


def test_stale_extra_names_pass_through_after_the_known_names():
    st = live_state()
    st.last_trade_ts.pop(SYM)
    st.stale_extra = {"zz_custom", "venue_switch"}
    assert snapshot_inputs(st, SYM, SEAM, PCFG)["stale"] == ["trades", "venue_switch", "zz_custom"]


def test_backtest_state_names_the_feeds_a_backtest_never_has():
    now = SEAM
    st = InputState(venue="binance")
    st.last_trade_ts[SYM] = now                       # rule 7: bar.t + 60 of the last replayed 1m bar
    st.ctx[SYM] = deque(MarketCtx(SYM, now - 300 * k, "history", open_interest=1000.0 + k)
                        for k in range(24, -1, -1))   # rule 6: one history ctx per decision
    st.settled[SYM] = (now - 3600.0, 0.0001, 8.0)
    st.events = EventCalendar(PCFG["events"]).state(now, None)
    out = snapshot_inputs(st, SYM, now, PCFG)
    assert out["stale"] == ["book", "liquidations", "headlines", "polymarket"]
    assert out["ctx"].ts == now and out["ctx"].source == "history"
    assert out["oi_1h_ago"] == 1012.0
    snap = build_snapshot(SYM, now, full_store(), PCFG, baseline_for(now), **out)
    assert snap.stale == ["book", "liquidations", "headlines", "polymarket"]
    assert snap.funding_now_8h is None and snap.funding_8h == pytest.approx(0.0001)
    assert snap.oi_change_1h == pytest.approx((1000.0 - 1012.0) / 1012.0)
    assert snap.book_imbalance is None and snap.spread_frac is None and snap.liq == {}


# --- liquidations (rule 4) --------------------------------------------------------------------------

def liq_state(now: float, long=(), short=(), since: dict | None = None) -> InputState:
    st = InputState(venue="binance")
    st.liq_since = {"binance": now - 7 * 3600} if since is None else since
    st.liq[("binance", SYM, "long")] = deque(long)
    st.liq[("binance", SYM, "short")] = deque(short)
    return st


def test_liquidation_totals_use_complete_buckets_in_each_window():
    now, end = SEAM + 2.0, SEAM
    long = [(end - 21900, 99999.0),              # older than 6 h
            (end - 21600, 16000.0), (end - 3900, 8000.0), (end - 3600, 4000.0),
            (end - 900, 250.0), (end - 600, 500.0), (end - 300, 1000.0),
            (end, 77777.0)]                      # still filling at now: not used
    liq = snapshot_inputs(liq_state(now, long, [(end - 300, 10.0)]), SYM, now, PCFG)["liq"]
    assert liq == {"long_usd_5m": 1000.0, "short_usd_5m": 10.0, "long_usd_15m": 1750.0, "short_usd_15m": 10.0,
                   "long_usd_1h": 5750.0, "short_usd_1h": 10.0, "avg_15m_6h_long": 29750.0 / 24,
                   "avg_15m_6h_short": 10.0 / 24, "climax": False}


def test_liquidation_buckets_from_one_bucket_add_up_and_bad_rows_are_skipped():
    end = SEAM
    long = [(end - 300, 400.0), (end - 299, 600.0), ("x", 5.0), (end - 300, -5.0), (end - 300, math.nan), (None,)]
    liq = snapshot_inputs(liq_state(SEAM, long), SYM, SEAM, PCFG)["liq"]
    assert liq["long_usd_5m"] == 1000.0 and liq["short_usd_5m"] == 0.0


@pytest.mark.parametrize("connected_s, counted", [(6 * 3600, True), (6 * 3600 - 1, False)])
def test_a_liquidation_source_counts_after_six_hours_connected(connected_s, counted):
    st = liq_state(SEAM, [(SEAM - 300, 1000.0)], since={"binance": SEAM - connected_s})
    out = snapshot_inputs(st, SYM, SEAM, PCFG)
    assert ("liquidations" in out["stale"]) is not counted
    assert (out["liq"] == {}) is not counted


def test_only_counted_sources_and_this_symbol_enter_the_totals():
    st = liq_state(SEAM, [(SEAM - 300, 1000.0)], since={"binance": SEAM - 7 * 3600, "bybit": SEAM - 3600})
    st.liq[("bybit", SYM, "long")] = deque([(SEAM - 300, 50000.0)])
    st.liq[("binance", "ETH", "long")] = deque([(SEAM - 300, 70000.0)])
    st.liq[("binance", SYM, "sideways")] = deque([(SEAM - 300, 90000.0)])
    liq = snapshot_inputs(st, SYM, SEAM, PCFG)["liq"]
    assert liq["long_usd_5m"] == 1000.0 and liq["short_usd_5m"] == 0.0


def test_liquidation_climax_needs_three_times_the_six_hour_average_and_the_floor():
    end = SEAM
    calm = [(end - 300 * k, 100.0) for k in range(2, 73)]            # 71 earlier buckets of the 6 h
    burst = snapshot_inputs(liq_state(SEAM, calm + [(end - 300, 2e6)]), SYM, SEAM, PCFG)["liq"]
    assert burst["climax"] is True
    small = snapshot_inputs(liq_state(SEAM, calm + [(end - 300, 9e5)]), SYM, SEAM, PCFG)["liq"]
    assert small["climax"] is False                                   # below the 1M floor for BTC
    steady = [(end - 300 * k, 2e6) for k in range(1, 73)]
    assert snapshot_inputs(liq_state(SEAM, steady), SYM, SEAM, PCFG)["liq"]["climax"] is False
    at_floor = snapshot_inputs(liq_state(SEAM, [(end - 300, 1e6)]), SYM, SEAM, PCFG)["liq"]
    assert at_floor["climax"] is True                                 # >= the floor, >= 3x the average
    nothing = snapshot_inputs(liq_state(SEAM), SYM, SEAM, PCFG)["liq"]
    assert nothing["climax"] is False and nothing["long_usd_1h"] == 0.0


@pytest.mark.parametrize("last, climax", [(1_420_000.0, True), (1_419_999.0, False)])
def test_liquidation_climax_threshold_is_exactly_three_times_the_average_5_minute_total(last, climax):
    # 71 earlier buckets of 460k and a last one of 1.42M: the 6 h total is 34.08M, its average 5-minute
    # total 473,333, and three times that (= the average 15-minute total) is exactly 1.42M.
    end = SEAM
    rows = [(end - 300 * k, 460_000.0) for k in range(2, 73)] + [(end - 300, last)]
    liq = snapshot_inputs(liq_state(SEAM, short=rows), SYM, SEAM, PCFG)["liq"]
    assert liq["avg_15m_6h_short"] * 24 == pytest.approx(71 * 460_000.0 + last, rel=1e-15)
    assert liq["climax"] is climax
    st = full_store({tf: 0 for tf in FULL if tf != "1m"})
    assert build_snapshot(SYM, SEAM, st, PCFG, None, liq=liq).liq["climax"] is climax


# --- build_snapshot ---------------------------------------------------------------------------------

def test_snapshot_fields_come_from_closed_bars():
    st, bl = full_store(), baseline_for(SEAM)
    snap = build_snapshot(SYM, SEAM, st, PCFG, bl, **inputs())
    assert isinstance(snap, Snapshot)
    assert (snap.symbol, snap.ts, snap.venue) == (SYM, SEAM, "binance")
    assert snap.price == st.closed(SYM, "1m")[-1].c
    assert set(snap.trends) == set(TIMEFRAMES)
    for tf in TIMEFRAMES:
        fast, slow = (10, 20) if tf == "1w" else (20, 50)
        assert snap.trends[tf] == trend_state(st.closed(SYM, tf), tf, fast, slow)
    assert all(snap.trends[tf].known for tf in TIMEFRAMES if tf != "1M") and not snap.trends["1M"].known
    assert set(snap.atr) == ATR_TFS
    for tf in ATR_TFS:
        assert snap.atr[tf] == atr(st.closed(SYM, tf), 14) and snap.atr[tf] is not None
    m1 = st.closed(SYM, "1m")
    assert snap.vwap_24h == rolling_vwap(m1, 1440, 10) and snap.vwap_24h is not None
    assert snap.session_vwap == session_vwap(m1, SEAM, 240) and snap.session_vwap is not None
    assert snap.flow == {"buy_ratio_5m": buy_ratio(m1[-5:]), "buy_ratio_15m": buy_ratio(m1[-15:]),
                         "buy_ratio_1h": buy_ratio(m1[-60:]), "cvd_slope_30m": cvd_slope(m1[-30:])}
    assert all(v is not None for v in snap.flow.values())
    end, vol = rolling_volume(st.closed(SYM, "5m"))
    assert end == SEAM and snap.volume_z == bl.z(SEAM, vol) and snap.volume_z is not None
    assert snap.regime == classify(st.closed(SYM, "15m"), st.closed(SYM, "1h"), PCFG["regime"])
    assert (snap.bias, snap.coverage) == htf_bias(snap.trends, PCFG["strategy"]["trend_weights"])
    assert snap.coverage == 1.0
    assert snap.structure_15m == structure(st.closed(SYM, "15m"), 20, 50)
    assert snap.oi_change_1h == pytest.approx(0.0)
    assert snap.funding_8h == pytest.approx(0.0001) and snap.funding_now_8h == pytest.approx(0.0001)
    assert snap.book_imbalance == book_imbalance(BOOK)
    assert snap.spread_frac == pytest.approx(0.2 / 100.0)
    assert snap.liq == QUIET and snap.cascade is False
    assert snap.events == EV_FF and snap.news == NEWS and snap.polymarket == POLY
    assert snap.stale == [] and snap.readiness == []


def test_snapshot_inputs_feed_build_snapshot_directly():
    st = live_state()
    snap = build_snapshot(SYM, SEAM, full_store(), PCFG, baseline_for(SEAM), **snapshot_inputs(st, SYM, SEAM, PCFG))
    assert snap.stale == []
    assert snap.oi_change_1h == pytest.approx(0.06)
    assert snap.liq["long_usd_5m"] == 1000.0 and snap.liq["climax"] is False


def test_empty_store_gives_an_unknown_snapshot_not_an_error():
    snap = build_snapshot(SYM, SEAM, BarStore([SYM], venue="binance"), PCFG, None)
    assert snap.price is None and snap.venue == "binance"
    assert set(snap.trends) == set(TIMEFRAMES) and not any(t.known for t in snap.trends.values())
    assert set(snap.atr) == ATR_TFS and all(v is None for v in snap.atr.values())
    assert snap.vwap_24h is None and snap.session_vwap is None and snap.volume_z is None
    assert snap.flow == dict.fromkeys(FLOW_KEYS)
    assert snap.price_change_1h is None and snap.price_change_24h is None
    assert snap.regime == "unknown" and snap.bias is None and snap.coverage == 0.0
    assert snap.structure_15m is None and snap.cascade is None and snap.liq == {}
    assert snap.events == FAIL_CLOSED and snap.news == {} and snap.polymarket == {}
    assert snap.stale == ["bar_1m", "ctx", "book", "liquidations", "calendar", "headlines", "polymarket"]
    assert snap.readiness == EMPTY_READINESS


def test_unknown_symbol_and_unusable_time_are_errors():
    st = full_store({tf: 0 for tf in FULL if tf != "1m"})
    with pytest.raises(KeyError):
        build_snapshot("XYZ", SEAM, st, PCFG, None)
    for bad in (math.nan, None, "now"):
        with pytest.raises(ValueError):
            build_snapshot(SYM, bad, st, PCFG, None)
        with pytest.raises(ValueError):
            snapshot_inputs(live_state(), SYM, bad, PCFG)


def test_price_is_the_forming_close_but_never_a_minute_that_opens_at_or_after_now():
    st = full_store()
    st.on_trade(SYM, Trade(SEAM + 5.0, 222.0, 1.0, "long", "binance"))
    st.on_trade(SYM, Trade(SEAM + 7.0, 223.0, 1.0, "short", "binance"))
    live = build_snapshot(SYM, SEAM + 8.0, st, PCFG, None)
    assert live.price == 223.0
    assert live.flow == build_snapshot(SYM, SEAM + 8.0, full_store(), PCFG, None).flow   # closed bars only
    assert build_snapshot(SYM, SEAM, st, PCFG, None).price == st.closed(SYM, "1m")[-1].c


def test_trend_pairs_follow_the_settings():
    st = full_store()
    cfg = with_cfg(strategy={"trend_ema": {"1w": [10, 20], "4h": [10, 30]}})
    snap = build_snapshot(SYM, SEAM, st, cfg, None)
    assert snap.trends["4h"] == trend_state(st.closed(SYM, "4h"), "4h", 10, 30)
    assert snap.trends["1h"] == trend_state(st.closed(SYM, "1h"), "1h", 20, 50)


def test_weekly_trend_is_built_from_the_daily_seed_with_its_own_ema_pair():
    st = full_store()
    weeks = st.closed(SYM, "1w")
    assert len(weeks) >= 105                                  # 800 daily bars give a 1w TrendState
    snap = build_snapshot(SYM, SEAM, st, PCFG, None)
    assert snap.trends["1w"].known
    assert snap.trends["1w"] == trend_state(weeks, "1w", 10, 20)


def test_atr_timeframes_follow_the_decision_timeframe():
    st = full_store()
    snap = build_snapshot(SYM, SEAM, st, with_cfg(decision_tf="15m"), None)
    assert set(snap.atr) == {"15m", "1h", "4h", "1d"}
    snap = build_snapshot(SYM, SEAM, st, with_cfg(decision_tf="1m"), None)
    assert set(snap.atr) == {"1m", "15m", "1h", "4h", "1d"}
    assert snap.atr["1m"] == atr(st.closed(SYM, "1m"), 14)


def test_session_vwap_waits_240_minutes_after_midnight_utc():
    end = D0 + 240 * 60
    st = BarStore([SYM], venue="binance")
    st.seed(SYM, "1m", walk(end - 1440 * 60, 60, 1440, seed=3), until=end)
    assert build_snapshot(SYM, end - 60, st, PCFG, None).session_vwap is None
    today = [b for b in st.closed(SYM, "1m") if b.t >= D0]
    expected = sum((b.h + b.l + b.c) / 3 * b.v for b in today) / sum(b.v for b in today)
    assert build_snapshot(SYM, end, st, PCFG, None).session_vwap == pytest.approx(expected, rel=1e-12)


def test_flow_is_unknown_without_taker_volume_or_with_too_few_bars():
    snap = build_snapshot(SYM, SEAM, full_store(buy_1m=False), PCFG, None)
    assert snap.flow == dict.fromkeys(FLOW_KEYS)
    st = BarStore([SYM], venue="binance")
    st.seed(SYM, "1m", walk(SEAM - 600, 60, 10, seed=4), until=SEAM)
    flow = build_snapshot(SYM, SEAM, st, PCFG, None).flow
    assert flow["buy_ratio_5m"] == buy_ratio(st.closed(SYM, "1m")[-5:])
    assert flow["buy_ratio_15m"] is None and flow["buy_ratio_1h"] is None and flow["cvd_slope_30m"] is None


def five_minute_store(end: int, vols=(50.0, 50.0, 50.0), missing: tuple[int, ...] = ()) -> BarStore:
    """Three 5m bars that end at `end` (k = 3, 2, 1 bars back), some left out."""
    st = BarStore([SYM], venue="binance")
    bars = [Bar(end - 300 * k, 100.0, 101.0, 99.0, 100.0, v) for k, v in zip((3, 2, 1), vols) if k not in missing]
    st.seed(SYM, "5m", bars, until=end)
    return st


def test_volume_z_none_without_a_baseline_or_with_too_few_samples():
    assert build_snapshot(SYM, SEAM, full_store(), PCFG, None).volume_z is None
    assert build_snapshot(SYM, SEAM, full_store(), PCFG, baseline_for(SEAM, days=4)).volume_z is None


def test_volume_z_none_when_the_three_bars_are_not_consecutive_or_do_not_end_at_the_decision():
    bl = baseline_for(SEAM, SEAM + 300)                     # both slots have plenty of samples
    assert build_snapshot(SYM, SEAM, five_minute_store(SEAM), PCFG, bl).volume_z is not None
    assert build_snapshot(SYM, SEAM, five_minute_store(SEAM, missing=(2,)), PCFG, bl).volume_z is None
    assert build_snapshot(SYM, SEAM + 300, five_minute_store(SEAM + 300), PCFG, bl).volume_z is not None
    # at SEAM + 300 the last three bars end at SEAM: an older 15 minutes, not the decision's
    assert build_snapshot(SYM, SEAM + 300, five_minute_store(SEAM), PCFG, bl).volume_z is None


# Spring forward: Sunday 2026-03-08 09:00 PDT (16:00Z) against earlier weekend days at 09:00 PST (17:00Z).
# Fall back: Sunday 2026-11-01 09:00 PST (17:00Z) against earlier weekend days at 09:00 PDT (16:00Z), and
# 01:30 PST (09:30Z, the repeated hour's second pass) against 01:30 PDT (08:30Z) on earlier weekend days;
# that morning's first pass (08:30Z) is not an earlier day.
_WEEKENDS_MAR = [(2026, 2, 21), (2026, 2, 22), (2026, 2, 28), (2026, 3, 1), (2026, 3, 7)]
_WEEKENDS_OCT = [(2026, 10, 17), (2026, 10, 18), (2026, 10, 24), (2026, 10, 25), (2026, 10, 31)]


@pytest.mark.parametrize("decision, counted, ignored", [
    (utc(2026, 3, 8, 16), [utc(*d, 17) for d in _WEEKENDS_MAR], [utc(*d, 16) for d in _WEEKENDS_MAR]),
    (utc(2026, 11, 1, 17), [utc(*d, 16) for d in _WEEKENDS_OCT], [utc(*d, 17) for d in _WEEKENDS_OCT]),
    (utc(2026, 11, 1, 9, 30), [utc(*d, 8, 30) for d in _WEEKENDS_OCT],
     [utc(*d, 9, 30) for d in _WEEKENDS_OCT] + [utc(2026, 11, 1, 8, 30)]),
], ids=["spring_forward", "fall_back", "fall_back_repeated_hour"])
def test_volume_z_compares_the_same_local_slot_across_dst_days(decision, counted, ignored):
    local = datetime.fromtimestamp(decision, LA)
    assert local.weekday() == 6                                   # both DST days are Sundays
    assert all(datetime.fromtimestamp(t, LA).strftime("%H:%M") == local.strftime("%H:%M") for t in counted)
    bl = VolumeBaseline("America/Los_Angeles")
    rows = [(t, 100.0 + 10.0 * i) for i, t in enumerate(counted)] + [(t, 5000.0 + i) for i, t in enumerate(ignored)]
    for t, v in sorted(rows):
        bl.add(t, v)
    snap = build_snapshot(SYM, decision, five_minute_store(decision), PCFG, bl)
    assert snap.volume_z == pytest.approx((150.0 - 120.0) / (1.4826 * 10.0))


def test_oi_change_is_a_fraction_against_the_sample_an_hour_ago():
    st = full_store({tf: 0 for tf in FULL if tf != "1m"})
    snap = build_snapshot(SYM, SEAM, st, PCFG, None, ctx=ctx_at(SEAM, oi=1100.0), oi_1h_ago=1000.0)
    assert snap.oi_change_1h == pytest.approx(0.1)
    for ago in (None, 0.0, -5.0, math.nan):
        snap = build_snapshot(SYM, SEAM, st, PCFG, None, ctx=ctx_at(SEAM, oi=1100.0), oi_1h_ago=ago)
        assert snap.oi_change_1h is None
    assert build_snapshot(SYM, SEAM, st, PCFG, None, oi_1h_ago=1000.0).oi_change_1h is None
    assert build_snapshot(SYM, SEAM, st, PCFG, None, ctx=ctx_at(SEAM, oi=None), oi_1h_ago=1000.0).oi_change_1h is None


def test_price_changes_are_fractions_from_closed_1m_bars():
    st = full_store()
    m1 = st.closed(SYM, "1m")
    last = m1[-1]
    hour = next(b for b in m1 if b.t == last.t - 3600)
    day = next(b for b in m1 if b.t == last.t - 86400)
    snap = build_snapshot(SYM, SEAM, st, PCFG, None)
    assert snap.price_change_1h == pytest.approx(last.c / hour.c - 1.0, rel=1e-12)
    assert snap.price_change_24h == pytest.approx(last.c / day.c - 1.0, rel=1e-12)


def test_price_change_reads_the_close_as_of_an_hour_ago_and_never_a_stale_one():
    bars = walk(SEAM - 200 * 60, 60, 200, seed=6)
    last = bars[-1]
    hole = [b for b in bars if b.t != last.t - 3600]               # one missing minute: the close before it
    st = BarStore([SYM], venue="binance")
    st.seed(SYM, "1m", hole, until=SEAM)
    base = next(b for b in bars if b.t == last.t - 3660)
    assert build_snapshot(SYM, SEAM, st, PCFG, None).price_change_1h == pytest.approx(last.c / base.c - 1.0)
    wide = [b for b in bars if not last.t - 3600 - 1200 <= b.t <= last.t - 3600]   # 21 minutes missing
    st = BarStore([SYM], venue="binance")
    st.seed(SYM, "1m", wide, until=SEAM)
    snap = build_snapshot(SYM, SEAM, st, PCFG, None)
    assert snap.price_change_1h is None and snap.price_change_24h is None   # and no day of history


@pytest.mark.parametrize("settled, expected", [
    ((SEAM - 600.0, 0.0001, 1.0), 0.0008),
    ((SEAM - 600.0, 0.0001, 8.0), 0.0001),
    ((SEAM - 600.0, -0.0003, 4.0), -0.0006),
    ((SEAM, 0.0001, 8.0), 0.0001),             # settled exactly at now
    ((SEAM + 1.0, 0.0001, 8.0), None),         # a settlement after now is not known yet
    ((SEAM - 600.0, 0.0001, 0.0), None),
    ((SEAM - 600.0, None, 8.0), None),
    ((SEAM - 600.0, math.nan, 8.0), None),
    ((SEAM - 600.0, 0.0001), None),
    (None, None),
    ("bad", None),
])
def test_funding_8h_is_the_last_settled_rate_per_8_hours(settled, expected):
    st = full_store({tf: 0 for tf in FULL if tf != "1m"})
    got = build_snapshot(SYM, SEAM, st, PCFG, None, funding_settled=settled).funding_8h
    assert got == (None if expected is None else pytest.approx(expected))


def test_funding_now_is_the_accruing_rate_for_display():
    st = full_store({tf: 0 for tf in FULL if tf != "1m"})
    assert build_snapshot(SYM, SEAM, st, PCFG, None, ctx=ctx_at(SEAM, rate=0.0002, interval=1.0)).funding_now_8h \
        == pytest.approx(0.0016)
    assert build_snapshot(SYM, SEAM, st, PCFG, None, ctx=ctx_at(SEAM, rate=None)).funding_now_8h is None
    assert build_snapshot(SYM, SEAM, st, PCFG, None).funding_now_8h is None


def test_book_features_and_a_crossed_book():
    st = full_store({tf: 0 for tf in FULL if tf != "1m"})
    snap = build_snapshot(SYM, SEAM, st, PCFG, None, book=BOOK)
    assert snap.book_imbalance == book_imbalance(BOOK) and snap.book_imbalance is not None
    assert snap.spread_frac == pytest.approx(0.002)
    crossed = BookSnapshot(SYM, SEAM, "binance", bids=[(100.2, 1.0)], asks=[(100.0, 1.0)])
    assert build_snapshot(SYM, SEAM, st, PCFG, None, book=crossed).spread_frac is None
    empty = build_snapshot(SYM, SEAM, st, PCFG, None)
    assert empty.book_imbalance is None and empty.spread_frac is None and "book" in empty.stale


def test_liq_climax_follows_the_totals_and_a_bad_liq_dict_is_unavailable():
    st = full_store({tf: 0 for tf in FULL if tf != "1m"})
    snap = build_snapshot(SYM, SEAM, st, PCFG, None, liq={**CLIMAX, "climax": False})
    assert set(snap.liq) == LIQ_KEYS and snap.liq["climax"] is True
    assert build_snapshot(SYM, SEAM, st, PCFG, None, liq={**QUIET, "climax": True}).liq["climax"] is False
    for bad in (None, {}, {"long_usd_5m": 1.0}, {**QUIET, "short_usd_1h": -1.0}, {**QUIET, "avg_15m_6h_long": math.inf},
                {**QUIET, "long_usd_15m": "1"}):
        snap = build_snapshot(SYM, SEAM, st, PCFG, None, liq=bad)
        assert snap.liq == {} and "liquidations" in snap.stale


def shock_store(closes: list[float], with_15m: bool = True) -> BarStore:
    """15m bars with an ATR(14) of exactly 2.0, and 1m bars with the given closes."""
    st = BarStore([SYM], venue="binance")
    if with_15m:
        st.seed(SYM, "15m", [Bar(SEAM - (150 - i) * 900, 100.0, 101.0, 99.0, 100.0, 5.0, 2.5) for i in range(150)],
                until=SEAM)
    bars, prev = [], closes[0]
    for i, c in enumerate(closes):
        bars.append(Bar(SEAM - (len(closes) - i) * 60, prev, max(prev, c) + 0.1, min(prev, c) - 0.1, c, 5.0, 2.5))
        prev = c
    st.seed(SYM, "1m", bars, until=SEAM)
    return st


FLAT = [100.0] * 8
JUMP = [100.0, 100.0, 100.0, 101.0, 102.0, 103.0, 104.0, 105.0]     # 105 - 100 >= 2 x ATR(15m) over 5 bars


@pytest.mark.parametrize("closes, with_15m, liq, expected", [
    (FLAT, True, CLIMAX, True),
    (JUMP, True, QUIET, True),
    (FLAT, True, QUIET, False),
    (FLAT, True, None, False),          # price shock known false, liquidations unavailable
    (FLAT, False, QUIET, None),         # price shock unknown
    (FLAT, False, None, None),
    (FLAT, False, CLIMAX, True),
])
def test_cascade_tri_state(closes, with_15m, liq, expected):
    st = shock_store(closes, with_15m)
    snap = build_snapshot(SYM, SEAM, st, PCFG, None, liq=liq)
    shock = price_shock(st.closed(SYM, "1m"), snap.atr["15m"])
    assert shock is (None if not with_15m else closes is JUMP)
    assert snap.cascade is expected


def test_events_fail_closed_when_missing_or_unreadable():
    st = full_store({tf: 0 for tf in FULL if tf != "1m"})
    for missing in (None, {}, {"source": "forexfactory"}, {"blackout": "no", "source": "file"}):
        snap = build_snapshot(SYM, SEAM, st, PCFG, None, events=missing)
        assert snap.events == FAIL_CLOSED and "calendar" in snap.stale
    fixed = EventCalendar(PCFG["events"]).state(SEAM, None)
    snap = build_snapshot(SYM, SEAM, st, PCFG, None, events=fixed)
    assert snap.events == fixed and "calendar" not in snap.stale


def test_news_and_polymarket_are_empty_when_unavailable():
    st = full_store({tf: 0 for tf in FULL if tf != "1m"})
    snap = build_snapshot(SYM, SEAM, st, PCFG, None, news=None, polymarket={})
    assert snap.news == {} and snap.polymarket == {}
    assert "headlines" in snap.stale and "polymarket" in snap.stale
    snap = build_snapshot(SYM, SEAM, st, PCFG, None, news=NEWS, polymarket=POLY)
    assert snap.news == NEWS and snap.polymarket == POLY


def test_stale_names_are_ordered_and_unique():
    snap = build_snapshot(SYM, SEAM, full_store(), PCFG, baseline_for(SEAM),
                          **inputs(stale=("polymarket", "zeta", "trades", "venue_switch", "trades", 7)))
    assert snap.stale == ["trades", "polymarket", "venue_switch", "zeta"]


@pytest.mark.parametrize("age, stale", [(150.0, False), (150.5, True)])
def test_bar_1m_is_stale_when_the_last_closed_minute_is_too_old(age, stale):
    snap = build_snapshot(SYM, SEAM + age, full_store(), PCFG, None, **inputs(SEAM + age))
    assert ("bar_1m" in snap.stale) is stale


def test_gap_in_the_last_hour_is_stale_and_one_missing_minute_never_holds_readiness():
    st, bl = full_store(), baseline_for(SEAM + 1800)
    later = walk(SEAM, 60, 75, seed=8)
    for b in later[:10] + later[11:30]:                    # the minute at SEAM + 600 never arrives
        st.on_bar_1m(SYM, b)
    assert st.gaps(SYM, 0) == [(SEAM + 600, SEAM + 660)]
    now = SEAM + 1800
    snap = build_snapshot(SYM, now, st, PCFG, bl, **inputs(now))
    assert snap.stale == ["gap"]
    assert snap.readiness == [] and readiness(st, SYM, PCFG, bl) == []
    for b in later[30:]:
        st.on_bar_1m(SYM, b)
    edge = SEAM + 660 + 3600                               # the hole leaves the last 60 minutes here
    assert "gap" in build_snapshot(SYM, edge - 60, st, PCFG, None, **inputs(edge - 60)).stale
    assert "gap" not in build_snapshot(SYM, edge, st, PCFG, None, **inputs(edge)).stale


def test_a_gap_found_after_now_leaves_the_snapshot_at_now_unchanged():
    st = full_store()
    later = walk(SEAM, 60, 12, seed=14)
    for b in later[:10]:                                   # the minute at SEAM + 600 never arrives
        st.on_bar_1m(SYM, b)
    now = SEAM + 660
    first = build_snapshot(SYM, now, st, PCFG, None, **inputs(now))
    assert "gap" not in first.stale and "bar_1m" not in first.stale
    st.on_bar_1m(SYM, later[11])                           # the minute after the hole: it closes after now
    assert st.gaps(SYM, 0) == [(SEAM + 600, SEAM + 660)]
    assert build_snapshot(SYM, now, st, PCFG, None, **inputs(now)) == first
    assert "gap" in build_snapshot(SYM, now + 1, st, PCFG, None, **inputs(now + 1)).stale


def test_minutes_the_venue_confirmed_empty_are_not_a_gap():
    st = full_store()
    later = walk(SEAM, 60, 30, seed=8)
    for b in later[:10]:
        st.on_bar_1m(SYM, b)
    st.clear_gap(SYM, SEAM + 600, SEAM + 660)
    for b in later[11:]:
        st.on_bar_1m(SYM, b)
    now = SEAM + 1800
    assert "gap" not in build_snapshot(SYM, now, st, PCFG, None, **inputs(now)).stale


def test_no_look_ahead_later_bars_leave_an_earlier_snapshot_unchanged():
    st, bl = full_store(), baseline_for(SEAM + 3600)
    later = walk(SEAM, 60, 100, seed=9)

    def feed(bars):
        for b in bars:
            if st.on_bar_1m(SYM, b).get("5m"):                 # as the engine: one baseline sample per 5m bar
                found = rolling_volume(st.closed(SYM, "5m"))
                if found is not None:
                    bl.add(*found)

    feed(later[:60])
    now = SEAM + 3600
    first = build_snapshot(SYM, now, st, PCFG, bl, **inputs(now))
    first_ready = readiness(st, SYM, PCFG, bl)
    feed(later[60:80])
    feed(later[81:])                                           # a gap after now
    st.on_trade(SYM, Trade(later[-1].t + 75.0, 321.0, 1.0, "long", "binance"))   # and a forming bar
    again = build_snapshot(SYM, now, st, PCFG, bl, **inputs(now))
    assert again == first
    assert first.readiness == first_ready == []
    after = build_snapshot(SYM, later[-1].t + 90.0, st, PCFG, bl, **inputs(later[-1].t + 90.0))
    assert after.price == 321.0 and after != first


def test_live_and_backtest_agree_bar_for_bar():
    """The same minutes, built from trades (live) and replayed as closed bars (backtest), give the same
    snapshot and exit inputs; only the time and the live forming price differ."""
    live, replay, bl = full_store(), full_store(), baseline_for(SEAM + 1800)
    minutes = walk(SEAM, 60, 31, seed=12)
    for b in minutes:
        for off, px, sz, side in ((1, b.o, 2.0, "long"), (15, b.h, 1.0, "short"), (30, b.l, 1.5, "long"),
                                  (50, b.c, 0.5, "short")):
            live.on_trade(SYM, Trade(b.t + off, px, sz, side, "binance"))
            if b is minutes[-1]:
                break                                            # the last minute is forming at the decision
    live.flush(SYM, SEAM + 1802.0)
    for b in live.closed(SYM, "1m"):
        if b.t >= SEAM:
            replay.on_bar_1m(SYM, b)
    decision = SEAM + 1800
    assert [b.t for b in live.closed(SYM, "1m")][-1] == decision - 60
    s_live = build_snapshot(SYM, decision + 2.0, live, PCFG, bl, **inputs(decision))
    s_replay = build_snapshot(SYM, decision, replay, PCFG, bl, **inputs(decision))
    assert s_live.price == minutes[-1].o and s_replay.price == live.closed(SYM, "1m")[-1].c
    assert replace(s_live, ts=0.0, price=None) == replace(s_replay, ts=0.0, price=None)
    assert s_live.volume_z is not None and s_live.readiness == [] and s_live.stale == []
    assert exit_inputs(live, SYM, EV_FF) == exit_inputs(replay, SYM, EV_FF)


# --- readiness ----------------------------------------------------------------------------------------

def test_readiness_empty_store_lists_every_requirement_in_table_order():
    assert readiness(BarStore([SYM], venue="binance"), SYM, PCFG, None) == EMPTY_READINESS


def test_readiness_full_store_is_ready():
    assert readiness(full_store(), SYM, PCFG, baseline_for(SEAM)) == []


def test_readiness_names_the_short_timeframe_with_counts():
    assert readiness(full_store({"4h": 120}), SYM, PCFG, baseline_for(SEAM)) == [
        "4h trend 120/255 bars", "4h ATR 120/141 bars"]
    assert readiness(full_store({"1h": 180}), SYM, PCFG, baseline_for(SEAM)) == [
        "1h trend 180/255 bars", "room check 180/200 1h bars"]
    assert readiness(full_store({"4h": 90}), SYM, PCFG, baseline_for(SEAM)) == [
        "4h trend 90/255 bars", "4h ATR 90/141 bars", "room check 90/100 4h bars"]


def test_readiness_weekly_trend_needs_105_weeks_from_the_daily_seed():
    st = full_store({"1d": 600})
    weeks = len(st.closed(SYM, "1w"))
    assert weeks < 105
    assert readiness(st, SYM, PCFG, baseline_for(SEAM)) == [f"1w trend {weeks}/105 bars"]


def test_readiness_24h_vwap_needs_1430_closed_minutes():
    assert readiness(full_store({"1m": 1429}), SYM, PCFG, baseline_for(SEAM)) == ["24h VWAP 1429/1430 bars"]
    assert readiness(full_store({"1m": 1430}), SYM, PCFG, baseline_for(SEAM)) == []


def test_readiness_does_not_wait_for_taker_flow():
    """Unknown buy volume is scored as unknown. It must not hold every entry."""
    st = full_store(buy_1m=False)
    assert readiness(st, SYM, PCFG, baseline_for(SEAM)) == []


def test_readiness_volume_baseline_samples():
    st = full_store()
    assert readiness(st, SYM, PCFG, None) == ["volume baseline 0/5 days"]
    four = VolumeBaseline("America/Los_Angeles")
    for k in (9, 8, 7, 6):                                   # four earlier weekdays of the same slot
        four.add(SEAM - k * 86400, 40.0)
    assert readiness(st, SYM, PCFG, four) == ["volume baseline 4/5 days"]


def test_readiness_follows_the_settings():
    cfg = with_cfg(decision_tf="1m", strategy={"trend_ema": {"1w": [5, 10]}})
    got = readiness(BarStore([SYM], venue="binance"), SYM, cfg, None)
    assert "1w trend 0/55 bars" in got
    atrs = [r for r in got if " ATR " in r]
    assert atrs == ["1m ATR 0/141 bars", "15m ATR 0/141 bars", "1h ATR 0/141 bars", "4h ATR 0/141 bars",
                    "1d ATR 0/141 bars"]


def test_readiness_is_the_snapshot_readiness():
    st = full_store({"4h": 120, "1m": 1000})
    bl = baseline_for(SEAM, days=6)
    assert build_snapshot(SYM, SEAM, st, PCFG, bl).readiness == readiness(st, SYM, PCFG, bl)


def test_readiness_as_of_now_judges_only_the_bars_closed_by_then():
    st, bl = full_store({"1m": 1429}), baseline_for(SEAM, SEAM + 600)
    assert readiness(st, SYM, PCFG, bl) == ["24h VWAP 1429/1430 bars"]
    for b in walk(SEAM, 60, 10, seed=15):                    # ten minutes stored after SEAM
        st.on_bar_1m(SYM, b)
    assert readiness(st, SYM, PCFG, bl) == []                # no now: as of the newest close
    assert readiness(st, SYM, PCFG, bl, now=SEAM) == ["24h VWAP 1429/1430 bars"]
    assert readiness(st, SYM, PCFG, bl, now=SEAM + 59.5) == ["24h VWAP 1429/1430 bars"]
    assert readiness(st, SYM, PCFG, bl, now=SEAM + 60) == []   # the SEAM minute closed at SEAM + 60
    for now in (SEAM, SEAM + 300, SEAM + 600):               # build_snapshot passes its own now
        assert build_snapshot(SYM, now, st, PCFG, bl).readiness == readiness(st, SYM, PCFG, bl, now=now)
    assert readiness(BarStore([SYM], venue="binance"), SYM, PCFG, None, now=SEAM) == EMPTY_READINESS
    for bad in (math.nan, math.inf, "now", True):
        with pytest.raises(ValueError):
            readiness(st, SYM, PCFG, bl, now=bad)
    with pytest.raises(TypeError):
        readiness(st, SYM, PCFG, bl, SEAM)                   # keyword-only


# --- exit_inputs --------------------------------------------------------------------------------------

def swing_store() -> BarStore:
    """30 closed 15m bars: confirmed swing lows 95 (i = 10) and 97 (i = 25), a confirmed swing high 106
    (i = 20); the low of 90 at i = 28 and the high of 110 at i = 29 are not confirmed yet."""
    st = BarStore([SYM], venue="binance")
    bars = []
    for i in range(30):
        h = {20: 106.0, 29: 110.0}.get(i, 101.0)
        l = {10: 95.0, 25: 97.0, 28: 90.0}.get(i, 99.0)
        bars.append(Bar(SEAM - (30 - i) * 900, 100.0, h, l, 100.0, 5.0, 2.5))
    st.seed(SYM, "15m", bars, until=SEAM)
    return st


def test_exit_inputs_latest_confirmed_15m_swing():
    xin = exit_inputs(swing_store(), SYM)
    assert isinstance(xin, ExitInputs)
    assert xin.swing_low_15m == 97.0 and xin.swing_high_15m == 106.0
    assert xin.atr == {"5m": None, "15m": None, "1h": None, "4h": None} and xin.trend_1h is None


def test_exit_inputs_on_full_history_match_the_indicators():
    st = full_store()
    xin = exit_inputs(st, SYM)
    for tf in ("5m", "15m", "1h", "4h"):
        assert xin.atr[tf] == atr(st.closed(SYM, tf), 14) and xin.atr[tf] is not None
    assert set(xin.atr) == {"5m", "15m", "1h", "4h"}       # 4h: what a long-hold book trails on
    assert xin.trend_1h == trend_state(st.closed(SYM, "1h"), "1h", 20, 50).direction
    recent = st.closed(SYM, "15m")[-50:]
    highs, lows = swing_points(recent, 2, 2)
    assert highs and lows
    assert xin.swing_high_15m == highs[-1][1] and xin.swing_low_15m == lows[-1][1]
    assert xin.minutes_to_event is None and xin.event_kind is None


def test_exit_inputs_empty_store():
    assert exit_inputs(BarStore([SYM], venue="binance"), SYM) == ExitInputs(
        atr={"5m": None, "15m": None, "1h": None, "4h": None})


def turn_store() -> BarStore:
    """300 closed 1h bars: a long slide from 200, then eight hours up. EMA 5/12 already calls it up;
    EMA 20/50 does not yet."""
    closes = [200.0 - 0.4 * i for i in range(292)]
    closes += [closes[-1] + 1.5 * i for i in range(1, 9)]
    bars, prev = [], closes[0]
    for i, c in enumerate(closes):
        bars.append(Bar(SEAM - (300 - i) * 3600, prev, max(prev, c) * 1.001, min(prev, c) * 0.999, c, 5.0, 2.5))
        prev = c
    st = BarStore([SYM], venue="binance")
    st.seed(SYM, "1h", bars, until=SEAM)
    return st


def test_exit_inputs_read_the_1h_trend_with_the_settings_ema_pair():
    st = turn_store()
    h1 = st.closed(SYM, "1h")
    assert trend_state(h1, "1h", 5, 12).direction == 1 and trend_state(h1, "1h", 20, 50).direction == 0
    fast = with_cfg(strategy={"ema_fast": 5, "ema_slow": 12})
    assert exit_inputs(st, SYM, pcfg=fast).trend_1h == 1
    assert exit_inputs(st, SYM).trend_1h == 0                # no settings: the default EMA 20/50
    assert exit_inputs(st, SYM, pcfg=PCFG).trend_1h == 0
    assert exit_inputs(st, SYM, EV_FF, pcfg=fast) == replace(exit_inputs(st, SYM, EV_FF), trend_1h=1)
    with pytest.raises(TypeError):
        exit_inputs(st, SYM, None, fast)                     # keyword-only


def test_exit_inputs_atr_is_the_snapshot_atr_of_the_same_bars():
    # the trail of a swing trade reads the same ATR(4h) its stop was sized with
    st = full_store()
    snap = build_snapshot(SYM, SEAM, st, PCFG, None, **snapshot_inputs(InputState(venue="binance"), SYM, SEAM, PCFG))
    xin = exit_inputs(st, SYM, pcfg=PCFG)
    assert {tf: xin.atr[tf] for tf in xin.atr} == {tf: snap.atr[tf] for tf in xin.atr}
    assert xin.atr["4h"] is not None


def test_exit_inputs_trend_is_the_snapshot_1h_trend_under_the_same_settings():
    st = turn_store()
    for cfg in (PCFG, with_cfg(strategy={"ema_fast": 5, "ema_slow": 12}),
                with_cfg(strategy={"trend_ema": {"1w": [10, 20], "1h": [5, 12]}})):
        snap = build_snapshot(SYM, SEAM, st, cfg, None)
        assert exit_inputs(st, SYM, pcfg=cfg).trend_1h == snap.trends["1h"].direction, cfg["strategy"]


@pytest.mark.parametrize("source", sorted(REAL_SOURCES))
def test_exit_inputs_event_fields_from_a_real_calendar(source):
    st = swing_store()
    xin = exit_inputs(st, SYM, {**EV_FF, "source": source})
    assert (xin.minutes_to_event, xin.event_kind) == (42.0, "CPI")
    inside = {**EV_FF, "source": source, "blackout": True, "minutes_to_next": 0.0, "next_ts": SEAM - 60.0}
    assert (exit_inputs(st, SYM, inside).minutes_to_event, exit_inputs(st, SYM, inside).event_kind) == (0.0, "CPI")
    nothing = {"blackout": False, "next_title": None, "next_ts": None, "minutes_to_next": None, "kind": None,
               "source": source}
    assert exit_inputs(st, SYM, nothing).minutes_to_event is None


@pytest.mark.parametrize("event", [
    None, FAIL_CLOSED, {**EV_FF, "source": "fixed_windows"},
    {**EV_FF, "source": "fixed_windows", "blackout": True, "minutes_to_next": 0.0, "kind": None},
    {**EV_FF, "source": "FILE"}, {**EV_FF, "source": ["file"]}, "forexfactory"])
def test_exit_inputs_ignore_guessed_windows_and_the_fail_closed_state(event):
    xin = exit_inputs(swing_store(), SYM, event)
    assert xin.minutes_to_event is None and xin.event_kind is None


def test_copied_constants_match_their_sources():
    from ctmc.perps import features
    from ctmc.perps.feeds.base import MAX_FUTURE_S
    assert features._REAL_SOURCES == REAL_SOURCES
    assert features._MAX_FUTURE_S == MAX_FUTURE_S


def test_exit_inputs_with_the_event_calendar():
    cal = EventCalendar(PCFG["events"])
    now = SEAM                                               # a Wednesday, 04:00 in New York: no fixed window
    live = cal.state(now, [{"ts": now + 3600.0, "title": "CPI m/m", "kind": "CPI"}])
    xin = exit_inputs(swing_store(), SYM, live)
    assert live["source"] == "forexfactory"
    assert xin.minutes_to_event == pytest.approx(live["minutes_to_next"]) and xin.event_kind == "CPI"
    assert exit_inputs(swing_store(), SYM, cal.state(now, None)).minutes_to_event is None
