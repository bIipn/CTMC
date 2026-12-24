"""The values shared per bar close (docs/PERPS_SPEC.md section 1 rules 8 and 9, 6.2, 6.6) are exactly the
values the plain indicators give: BarSeries.memo, the shared indicators in features, levels and signals,
and the fast paths inside indicators and paper. Every check compares a store that has served earlier
calls (so its memos answer) with the plain indicators on the same tails and with a fresh copy of the
store whose memos are empty, bar by bar, across a refused late bar, a real gap, a cleared gap that closes
a bar, a late snapshot and a new store for the same times. Synthetic, seeded and offline."""
from __future__ import annotations

import copy
import math
import random
from collections import deque
from datetime import datetime, timezone

import pytest

from ctmc.perps import features, indicators, levels, paper, signals
from ctmc.perps.bars import BarSeries, BarStore
from ctmc.perps.config import PERPS_DEFAULTS, perps_section_config
from ctmc.perps.features import InputState, build_snapshot, exit_inputs, snapshot_inputs
from ctmc.perps.indicators import (atr, rolling_vwap, session_vwap, structure, swing_points,
                                   trend_state)
from ctmc.perps.models import TIMEFRAMES, Bar, ExitInputs
from ctmc.perps.regime import classify

SYM = "BTC"
PCFG = perps_section_config({})
SEAM = int(datetime(2026, 6, 10, 8, tzinfo=timezone.utc).timestamp())   # a Wednesday, 08:00 UTC
STEP = {"1m": 60, "5m": 300, "10m": 600, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "1d": 86400}
SIZES = {"1m": 1500, "5m": 300, "10m": 300, "15m": 300, "30m": 300, "1h": 300, "4h": 300, "1d": 800}


# --- synthetic data ---------------------------------------------------------------------------------

def walk(start: int, step: int, n: int, seed: int, px: float = 100.0) -> list[Bar]:
    rnd = random.Random(seed)
    out, c = [], px
    for i in range(n):
        o = c
        c = o * (1.0 + rnd.uniform(-0.004, 0.0042))
        h = max(o, c) * (1.0 + rnd.uniform(0.0, 0.002))
        lo = min(o, c) * (1.0 - rnd.uniform(0.0, 0.002))
        v = 10.0 * (0.5 + rnd.random())
        out.append(Bar(start + i * step, o, h, lo, c, v, v * rnd.uniform(0.3, 0.7)))
    return out


def seeded(seed: int = 0, venue: str = "binance") -> BarStore:
    """Every timeframe seeded to the seam from its own history (1w and 1M built from the 1d seed)."""
    st = BarStore([SYM], venue=venue)
    for i, (tf, n) in enumerate(SIZES.items()):
        step = STEP[tf]
        st.seed(SYM, tf, walk(SEAM - n * step, step, n, seed=100 * seed + i), until=SEAM)
    return st


def minutes(start: int, n: int, seed: int) -> list[Bar]:
    return walk(start, 60, n, seed=seed + 7, px=100.0)


def fresh(store: BarStore) -> BarStore:
    """A copy of the store with every memo empty: what an uncached computation sees."""
    out = copy.deepcopy(store)
    for state in out._state.values():
        for series in state.series.values():
            series._memo.clear()
    return out


def snap(store: BarStore, now: int):
    kw = snapshot_inputs(InputState(venue="binance"), SYM, now, PCFG)
    return build_snapshot(SYM, now, store, PCFG, None, **kw)


def plain_exit(store: BarStore) -> ExitInputs:
    """exit_inputs as it was written before any value was shared."""
    atrs = {tf: atr(store.closed(SYM, tf, 141), 14) for tf in ("5m", "15m", "1h", "4h")}
    highs, lows = swing_points(store.closed(SYM, "15m", 192), 2, 2)
    fast, slow = features._plan(PCFG).pairs["1h"]
    tr = trend_state(store.closed(SYM, "1h", 5 * slow + 5), "1h", fast, slow)
    return ExitInputs(atr=atrs, swing_low_15m=lows[-1][1] if lows else None,
                      swing_high_15m=highs[-1][1] if highs else None,
                      trend_1h=tr.direction if tr.known else None)


def check_snapshot(store: BarStore, now: int):
    """The snapshot of a store whose memos have answered before equals the plain indicators on the same
    tails and the snapshot of a fresh copy."""
    got = snap(store, now)
    assert got == snap(fresh(store), now)
    plan = features._plan(PCFG)
    tails = features._tails(store, SYM, now, plan)
    for tf in TIMEFRAMES:
        assert got.trends[tf] == trend_state(tails[tf], tf, *plan.pairs[tf]), tf
    for tf in plan.atr_tfs:
        assert got.atr[tf] == atr(tails[tf], 14), tf
    assert got.vwap_24h == rolling_vwap(tails["1m"], 1440, 10)
    assert got.session_vwap == session_vwap(tails["1m"], now, 240)
    assert got.structure_15m == structure(tails["15m"], *plan.pairs["15m"])
    assert got.regime == classify(tails["15m"], tails["1h"], plan.regime)
    return got


def check_signals(store: BarStore, snapshot, now: int) -> None:
    """The pieces signals and levels keep per tail equal those of a fresh copy."""
    other = fresh(store)
    strat = signals.Strategy(PCFG["strategy"], PCFG["risk"], PCFG["costs"], "5m", tz="America/Los_Angeles")
    a = signals._Ctx(strat, snapshot, store, now)
    b = signals._Ctx(strat, snapshot, other, now)
    assert a.m15 == b.m15 and a.ema(20) == b.ema(20) and a.adx_1h == b.adx_1h
    for side in ("long", "short"):
        assert a.swing(side, a.bt) == b.swing(side, b.bt) and a.swing(side, now) == b.swing(side, now)
        assert a.reclaim_levels(side) == b.reclaim_levels(side)
        assert a.blevels(side) == b.blevels(side)
        assert (levels.target_levels(store, SYM, now, side) == levels.target_levels(other, SYM, now, side))
    assert strat.evaluate(snapshot, store) == strat.evaluate(snapshot, other)


# --- BarSeries.memo ---------------------------------------------------------------------------------

def test_the_memo_answers_only_for_the_same_window_and_extra():
    s = BarSeries("5m", 10)
    for b in walk(SEAM, 300, 6, seed=1):
        s.add(b)
    calls = []

    def f():
        calls.append(1)
        return len(calls)

    w = s.last(4)
    assert s.memo("x", w, f) == 1 and s.memo("x", s.last(4), f) == 1        # same window: one compute
    assert s.memo("x", s.last(3), f) == 2                                    # shorter window
    assert s.memo("x", s.last(4), f, extra=5) == 3 and s.memo("x", s.last(4), f, extra=5) == 3
    assert s.memo("x", s.last(4), f, extra=6) == 4                           # another extra
    assert s.memo_last("x", 4, lambda win: f(), extra=6) == 4                # memo_last reads the same entry
    assert not s.add(walk(SEAM, 300, 1, seed=2)[0])                          # a late bar is refused...
    assert s.memo_last("x", 4, lambda win: f(), extra=6) == 4                # ...and changes nothing
    s.add(walk(SEAM + 6 * 300, 300, 1, seed=3)[0])                            # a new bar: a new window
    assert s.memo_last("x", 4, lambda win: f(), extra=6) == 5
    assert s.memo("x", [], f) == 6 and s.memo("x", [], f) == 6               # the empty window too
    other = BarSeries("5m", 10)                                              # a new series shares nothing
    for b in walk(SEAM, 300, 6, seed=1):
        other.add(b)
    assert other.memo("x", other.last(4), f) == 7
    assert len(s._memo) == 1                                                 # one entry per name


def test_memo_last_hands_compute_the_newest_bars():
    s = BarSeries("1h", 50)
    for b in walk(SEAM, 3600, 30, seed=4):
        s.add(b)
    seen = []
    s.memo_last("w", 10, lambda win: seen.append(win) or 0)
    assert seen == [s.last(10)]
    s.memo_last("all", 100, lambda win: seen.append(win) or 0)
    assert seen[-1] == list(s.closed) and s.memo_last("none", 0, lambda win: win) == []


# --- the snapshot, the exit inputs and signals, bar by bar -------------------------------------------

def test_shared_values_equal_the_plain_indicators_bar_by_bar_through_gaps_and_late_bars():
    store = seeded()
    rows = minutes(SEAM, 150, seed=1)
    real_gap = {SEAM + 40 * 60, SEAM + 41 * 60}                  # minutes nobody saw: an unfilled gap
    cleared = SEAM + 64 * 60                                     # the last minute of a 5m bar: confirmed empty
    checked = 0
    for b in rows:
        if b.t in real_gap:
            continue
        if b.t == cleared:
            out = store.clear_gap(SYM, b.t, b.t + 60)
            assert "5m" in out                                   # the empty minute closes its 5m bar now
            assert exit_inputs(store, SYM, pcfg=PCFG) == plain_exit(store)
            continue
        store.on_bar_1m(SYM, b)
        if b.t == SEAM + 90 * 60:
            late = store.late_bars
            store.on_bar_1m(SYM, rows[80])                       # a late bar: refused, nothing changes
            assert store.late_bars == late + 1
        assert exit_inputs(store, SYM, pcfg=PCFG) == plain_exit(store)
        now = b.t + 60
        if now % 600 == 0:
            assert exit_inputs(store, SYM, pcfg=PCFG) == exit_inputs(fresh(store), SYM, pcfg=PCFG)
        if now % 300 == 0 and (now // 300) % 3 != 1:             # most boundaries (fresh copies cost time)
            got = check_snapshot(store, now)
            if (now // 300) % 4 == 0:
                check_signals(store, got, now)
            checked += 1
    assert checked >= 15
    assert store.gaps(SYM, SEAM) == [(SEAM + 40 * 60, SEAM + 42 * 60)]


def test_a_late_snapshot_equals_the_one_taken_on_time():
    store = seeded()
    rows = minutes(SEAM, 100, seed=2)
    for b in rows[:60]:
        store.on_bar_1m(SYM, b)
    t = SEAM + 3600
    on_time = check_snapshot(store, t)
    for b in rows[60:]:          # 40 minutes stored after t (inside the 1m series' room past a day's 1451)
        store.on_bar_1m(SYM, b)
        exit_inputs(store, SYM, pcfg=PCFG)
        snap(store, b.t + 60)
    assert snap(store, t) == on_time == snap(fresh(store), t)
    assert exit_inputs(store, SYM, pcfg=PCFG) == plain_exit(store)


def test_a_new_store_for_the_same_times_never_sees_the_old_values():
    """A venue switch (or a restart) builds a new BarStore: its series start with empty memos, so the same
    times with other prices give that store's own values."""
    a, b = seeded(seed=0), seeded(seed=1, venue="bybit")
    for bar in minutes(SEAM, 30, seed=3):
        a.on_bar_1m(SYM, bar)
    for bar in minutes(SEAM, 30, seed=4):
        b.on_bar_1m(SYM, Bar(bar.t, bar.o * 1.5, bar.h * 1.5, bar.l * 1.5, bar.c * 1.5, bar.v, bar.buy_v,
                             src="bybit"))
    now = SEAM + 1800
    sa, sb = check_snapshot(a, now), check_snapshot(b, now)
    assert sa.trends != sb.trends and sa.atr != sb.atr and sa.vwap_24h != sb.vwap_24h
    assert exit_inputs(a, SYM, pcfg=PCFG) == plain_exit(a) and exit_inputs(b, SYM, pcfg=PCFG) == plain_exit(b)


def test_a_custom_trend_pair_and_bad_settings_behave_as_before():
    store = seeded()
    for bar in minutes(SEAM, 20, seed=5):
        store.on_bar_1m(SYM, bar)
    cfg = perps_section_config({"strategy": {"trend_ema": {"1h": [10, 30]}}})
    now = SEAM + 1200
    got = build_snapshot(SYM, now, store, cfg, None)
    assert got.trends["1h"] == trend_state(store.closed(SYM, "1h", 155, until=now), "1h", 10, 30)
    assert exit_inputs(store, SYM, pcfg=cfg).trend_1h == trend_state(store.closed(SYM, "1h", 155), "1h", 10,
                                                                     30).direction
    bad = copy.deepcopy(cfg)
    bad["strategy"]["trend_ema"]["1h"] = [30, 10]                # fast >= slow: refused as it always was
    with pytest.raises(ValueError):
        build_snapshot(SYM, now, store, bad, None)
    with pytest.raises(ValueError):
        exit_inputs(store, SYM, pcfg=bad)


def test_the_plan_reads_the_settings_as_the_full_merge_does():
    cases = [{}, PCFG, {"strategy": {"ema_fast": 9}}, {"strategy": {"trend_ema": None}},
             {"strategy": {"trend_ema": {"1h": [5, 15]}, "trend_weights": {"1h": 3.0}}},
             {"strategy": {"liq_climax_floor_usd": None}}, {"volume_baseline": {"min_samples": 3}},
             {"strategy": "not a map"}]
    for cfg in cases:
        merged = features._merged(cfg if isinstance(cfg, dict) else {}, "strategy")
        some = features._merged_some(cfg, "strategy", features._PLAN_STRATEGY)
        assert some == {k: merged[k] for k in features._PLAN_STRATEGY if k in merged}
        assert features._merged_some(cfg, "volume_baseline", ("min_samples",))["min_samples"] == \
            features._merged(cfg, "volume_baseline")["min_samples"]
    assert set(PERPS_DEFAULTS["strategy"]) >= set(features._PLAN_STRATEGY)


# --- the fast paths inside the indicators, against the code they replace -----------------------------

def _ref_num(x) -> bool:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return False
    try:
        return math.isfinite(x)
    except OverflowError:
        return False


def _ref_tail(bars, k=None):
    out = []
    for b in reversed(indicators._seq(bars)):
        if getattr(b, "closed", True) is False:
            continue
        out.append(b)
        if k is not None and len(out) >= k:
            break
    out.reverse()
    return out


def _ref_true_range(prev, bar):
    pc, h, lo = getattr(prev, "c", None), getattr(bar, "h", None), getattr(bar, "l", None)
    if not (_ref_num(pc) and _ref_num(h) and _ref_num(lo)) or h < lo:
        return math.nan
    return max(h - lo, abs(h - pc), abs(lo - pc))


def _ref_atr(bars, period=14):
    w = _ref_tail(bars, 10 * period + 1)
    if len(w) < 10 * period + 1:
        return None
    trs = [_ref_true_range(a, b) for a, b in zip(w, w[1:])]
    if not all(math.isfinite(x) for x in trs):
        return None
    return indicators._rma(trs, period)[-1]


def _ref_swings(bars, left=2, right=2):
    bs = list(indicators._seq(bars))
    end = len(bs)
    while end and getattr(bs[end - 1], "closed", True) is False:
        end -= 1
    highs, lows = [], []
    for i in range(left, end - right):
        around = [*range(i - left, i), *range(i + 1, i + right + 1)]
        h, lo = getattr(bs[i], "h", None), getattr(bs[i], "l", None)
        if _ref_num(h) and all(_ref_num(getattr(bs[j], "h", None)) and bs[j].h < h for j in around):
            highs.append((i, float(h)))
        if _ref_num(lo) and all(_ref_num(getattr(bs[j], "l", None)) and bs[j].l > lo for j in around):
            lows.append((i, float(lo)))
    return highs, lows


def _ref_priced(b):
    return all(_ref_num(getattr(b, k, None)) for k in ("t", "h", "l", "c", "v")) and b.v >= 0


ODD = [None, math.nan, math.inf, -math.inf, True, 10 ** 400, "1.0", 7, -3.0]


def _odd_bars(seed: int, n: int) -> list:
    rnd = random.Random(seed)
    out = []
    for b in walk(SEAM, 60, n, seed=seed):
        if rnd.random() < 0.08:
            setattr(b, rnd.choice(("o", "h", "l", "c", "v", "t")), rnd.choice(ODD))
        if rnd.random() < 0.04:
            b.closed = False
        if rnd.random() < 0.03:
            b.h, b.l = b.l, b.h                                  # high below low
        out.append(b)
    return out


@pytest.mark.parametrize("seed", range(40))
def test_the_rewritten_indicators_equal_the_code_they_replace(seed):
    rnd = random.Random(seed)
    clean = walk(SEAM, 60, 400, seed=seed)
    for bars in (clean, _odd_bars(seed, 400), _odd_bars(seed + 1000, 60)):
        for period in (1, 3, 14):
            assert atr(bars, period) == _ref_atr(bars, period)
            assert atr(deque(bars, maxlen=300), period) == _ref_atr(deque(bars, maxlen=300), period)
            assert atr(iter(bars), period) == _ref_atr(list(bars), period)
        for k in (None, 1, 5, 141, 1000):
            assert indicators._tail(bars, k) == _ref_tail(bars, k)
            assert indicators._tail(deque(bars), k) == _ref_tail(deque(bars), k)
            assert indicators._tail(iter(bars), k) == _ref_tail(list(bars), k)
        for left, right in ((1, 1), (2, 2), (3, 3), (2, 4)):
            assert swing_points(bars, left, right) == _ref_swings(bars, left, right)
        assert all(indicators._priced(b) == _ref_priced(b) for b in bars)
        for x in ODD + [rnd.random(), 0.0, -0.0, 5]:
            assert indicators._num(x) == _ref_num(x)
            assert levels._num(x) == _ref_num(x)
        closes = [b.c for b in clean]
        for p in (1, 5, 20, 50):
            assert indicators._ema_last_of(closes, p) == indicators.ema_last(closes, p)
        assert trend_state(bars, "1m") == trend_state(list(bars), "1m")


def test_the_number_checks_of_signals_book_and_paper_keep_their_answers():
    from ctmc.perps import book
    for x in ODD + [0.5, -2.0, 0.0, 3]:
        want = None
        if not isinstance(x, bool) and isinstance(x, (int, float)):
            try:
                want = float(x) if math.isfinite(x) else None
            except OverflowError:
                want = None
        assert signals._num(x) == want and book._num(x) == want and paper._num(x) == want


def test_closed_by_cuts_the_tail_like_the_loop_it_replaces():
    store = seeded()
    for bar in minutes(SEAM, 45, seed=6):
        store.on_bar_1m(SYM, bar)

    def ref(tf, now, n):
        out = []
        if n <= 0:
            return out
        for b in reversed(store.series(SYM, tf).closed):
            if not out and features._closes_at(b, tf) > now:
                continue
            out.append(b)
            if len(out) >= n:
                break
        out.reverse()
        return out

    for tf in TIMEFRAMES:
        for now in (SEAM - 7200, SEAM, SEAM + 1, SEAM + 600, SEAM + 2700, SEAM + 10 ** 6):
            for n in (0, 1, 5, 255, 5000):
                assert features._closed_by(store, SYM, tf, now, n) == ref(tf, now, n), (tf, now, n)


def test_the_position_snapshot_copies_meta_as_deepcopy_does():
    shared = [1, 2]
    metas = [{}, {"a": 1, "b": [1.5, {"c": None, "d": True}], "e": "x"}, {"n": math.nan, "i": math.inf},
             {"s": shared, "t": shared}, {(1, 2): "tuple key"}, {"x": (1, 2)}, {"set": {1}},
             {"deep": [[[{"k": [0]}]]]}]
    for meta in metas:
        try:
            got = paper._plain_copy(meta, set())
        except paper._NotPlain:
            got = copy.deepcopy(meta)
        want = copy.deepcopy(meta)
        assert repr(got) == repr(want)
        if meta:
            assert got is not meta
    with pytest.raises(paper._NotPlain):
        paper._plain_copy({"s": shared, "t": shared}, set())     # a share deepcopy keeps: deepcopy copies it
    with pytest.raises(paper._NotPlain):
        paper._plain_copy({"x": (1, 2)}, set())
