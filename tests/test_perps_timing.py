"""The shared timing module (docs/PERPS_SPEC.md 6.11b): boundaries per decision timeframe, freshness, the
order of a minute's steps, the boundary and late batches, book state and inputs as of the boundary, the
`replayed` skip, the restart replay, funding on the hour and the end of data.

The books, the shadow run and the strategy are spies that log every call into one list, so a test reads
the order the Sequencer made them in; the BarStore, the features and decide_all are the real ones. No
network, no clock: every time is passed in.
"""
from __future__ import annotations

import math
from collections import deque
from datetime import datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from ctmc.perps import timing
from ctmc.perps.bars import BarStore
from ctmc.perps.book import FillResult
from ctmc.perps.config import perps_section_config
from ctmc.perps.events import EventCalendar
from ctmc.perps.features import InputState, snapshot_inputs
from ctmc.perps.models import Bar, BookSnapshot, Decision, MarketCtx, Setup, Trade
from ctmc.perps.timing import (REPLAYED, Sequencer, decision_boundary, is_blackout, is_boundary, is_fresh,
                               is_real_event, next_boundary, on_the_hour)

PCFG = perps_section_config({"symbols": ["BTC", "ETH", "SOL"]})
SYMBOLS = tuple(PCFG["symbols"])                 # BTC, ETH, SOL
VENUE = "binance"
GRACE = float(PCFG["grace_s"])
MAX_DELAY = float(PCFG["decision_max_delay_s"])


def _utc(y: int, mo: int, d: int, h: int = 0, mi: int = 0) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp())


T0 = _utc(2025, 11, 12, 13)          # a 5m (and 15m) boundary, on the hour: 13:00 UTC on a Wednesday
CLEAR = {"blackout": False, "next_title": None, "next_ts": None, "minutes_to_next": None, "kind": None,
         "source": "forexfactory"}
CPI = {"blackout": True, "next_title": "CPI m/m", "next_ts": None, "minutes_to_next": 0, "kind": "CPI",
       "source": "forexfactory"}
FIXED = {"blackout": True, "next_title": None, "next_ts": None, "minutes_to_next": 0, "kind": None,
         "source": "fixed_windows"}


# --- spies --------------------------------------------------------------------------------------------

class SpyBook:
    """Every Book method the Sequencer calls, logged as (name, call, ...)."""

    def __init__(self, name: str, log: list) -> None:
        self.name, self.log = name, log
        self.opens = True
        self.pending = {"_": object()}                   # never empty, so expiries and cancels are asked for
        self.broker = SimpleNamespace(positions={})
        self._basis = "15m"

    def _d(self, symbol: str, now: float, code: str, reason: str = "") -> Decision:
        return Decision(ts=now, symbol=symbol, variant=self.name, action="skip", code=code, reason=reason)

    def reentry(self, snap, now, build):
        return []

    def expire_pending(self, now):
        self.log.append((self.name, "expire", now))
        return []

    def cancel_entries(self, now):
        self.log.append((self.name, "cancel", now))
        return []

    def fill_pending(self, symbol, px, ts, *, bar=None, spread_frac=None, in_event=False):
        self.log.append((self.name, "fill", symbol, ts, in_event, bar is not None))
        return FillResult()

    def on_tick(self, symbol, lo, hi, ts, in_event=False):
        self.log.append((self.name, "tick", symbol, ts, in_event))
        return []

    def on_mark(self, symbol, mark, ts):
        self.log.append((self.name, "mark", symbol, ts))
        return []

    def on_bar_1m(self, symbol, bar, xin, in_event=False):
        self.log.append((self.name, "bar", symbol, bar.t, in_event))
        return []

    def on_late_bar(self, symbol, bar, ts):
        self.log.append((self.name, "late", symbol, bar.t, ts))
        return []

    def settle_funding(self, symbol, rate, interval_h, mark, ts):
        self.log.append((self.name, "funding", symbol, ts, rate))
        return []

    def rearm(self, symbol, close, atr_15m, now):
        self.log.append((self.name, "rearm", symbol, now))

    def consider(self, setup, snap, now):
        self.log.append((self.name, "consider", setup.symbol, now))
        return None

    def note_skip(self, symbol, now, code, reason, setup=None):
        self.log.append((self.name, "skip", symbol, now, code))
        return self._d(symbol, now, code, reason)

    def close(self, symbol, px, ts, reason, *, meta=None, spread_frac=None):
        self.log.append((self.name, "close", symbol, px, ts, reason, meta))
        return []

    def drop_pending(self, now, code="shutdown"):
        self.log.append((self.name, "drop", now))
        return []


class SpyShadow:
    def __init__(self, log: list) -> None:
        self.log = log

    def fill_pending(self, symbol, px, ts, bar=None, spread_frac=None, *, in_event=False):
        self.log.append(("shadow", "fill", symbol, ts, in_event, bar is not None))
        return []

    def on_bar_1m(self, symbol, bar, xin, in_event=False):
        self.log.append(("shadow", "bar", symbol, bar.t, in_event))
        return []

    def on_late_bar(self, symbol, bar, ts):
        self.log.append(("shadow", "late", symbol, bar.t, ts))
        return []

    def settle_funding(self, symbol, rate, interval_h, mark, ts):
        self.log.append(("shadow", "funding", symbol, ts, rate))
        return []

    def consider(self, setup, snap, now):
        self.log.append(("shadow", "consider", setup.symbol, now))


class SpyStrategy:
    """evaluate logs the snapshot it was given and returns the setups scripted for (symbol, ts)."""

    def __init__(self, log: list, setups: dict | None = None) -> None:
        self.log, self.setups = log, setups or {}
        self.snaps: list = []

    def evaluate(self, snap, bars):
        self.log.append(("strategy", "evaluate", snap.symbol, snap.ts))
        self.snaps.append(snap)
        return list(self.setups.get((snap.symbol, snap.ts), ()))


def _setup(symbol: str, now: int) -> Setup:
    return Setup(symbol=symbol, side="long", ts=float(now), kind="breakout", trigger_id=f"{symbol}:long:breakout:1",
                 score=70.0)


def _bar(t: int, px: float = 100.0) -> Bar:
    return Bar(t, px, px + 1.0, px - 1.0, px, 8.0, 4.0, 4, True, VENUE)


def _trade(ts: float, px: float = 100.0) -> Trade:
    return Trade(ts, px, 1.0, "long", VENUE)


def _desk(mode: str = "backtest", events=None, setups=None, since: float | None = T0 - 300, pcfg=PCFG,
          books: tuple[str, ...] = ("a", "b")):
    log: list = []
    states = events or {}

    def event_state(t: float):
        return states.get(t, CLEAR) if isinstance(states, dict) else states(t)

    store = BarStore(SYMBOLS, venue=VENUE)
    state = InputState(venue=VENUE)
    state.settled = {sym: (float(T0 - 8 * 3600), 0.0001, 8.0) for sym in SYMBOLS}
    spies = [SpyBook(name, log) for name in books]
    strategy = SpyStrategy(log, setups)
    seq = Sequencer(pcfg, spies, SpyShadow(log), store, {}, state, strategy, event_state, mode=mode, since=since)
    return SimpleNamespace(seq=seq, log=log, store=store, state=state, books=spies, strategy=strategy)


def _warm(d, start: int, end: int, symbols=SYMBOLS, live: bool = False) -> None:
    """Venue bars for every minute in [start, end), minute by minute (a backtest closes each minute)."""
    for t in range(start, end, 60):
        if not live:
            d.seq.begin_minute(t)
        for sym in symbols:
            d.seq.bar_1m(sym, _bar(t), now=t + 61 if live else None)
        if not live:
            d.seq.close_minute(t)


def _calls(log: list, who: str = "a") -> list:
    return [row[1:] for row in log if row[0] == who]


# --- boundaries, freshness, event states ------------------------------------------------------------

@pytest.mark.parametrize("tf,step", [("1m", 60), ("5m", 300), ("15m", 900)])
def test_the_minute_that_closes_a_decision_bar_and_the_boundary_it_decides(tf, step):
    for minute in range(T0 - 1800, T0 + 1800, 60):
        b = decision_boundary(minute, tf)
        assert b == (minute + 60 if (minute + 60) % step == 0 else None)
        assert is_boundary(minute + 60, tf) == (b is not None)
    assert next_boundary(T0, tf) == T0 + step                 # strictly after: T0 itself is a boundary
    assert next_boundary(T0 - 0.5, tf) == T0
    with pytest.raises(ValueError):
        decision_boundary(T0 + 30, tf)
    with pytest.raises(ValueError):
        decision_boundary(T0, "1h")


def test_boundaries_are_utc_and_never_move_on_a_dst_day():
    """America/Los_Angeles fell back on Sunday 2 November 2025: the local day had 25 hours. Decision bars
    are epoch-aligned, so the UTC day still has 288 5m boundaries and the local day 300, five minutes apart."""
    zone = ZoneInfo(PCFG["timezone"])
    local = datetime(2025, 11, 2, tzinfo=zone)
    start, end = int(local.timestamp()), int(datetime(2025, 11, 3, tzinfo=zone).timestamp())
    assert end - start == 25 * 3600
    for tf, per_hour in (("1m", 60), ("5m", 12), ("15m", 4)):
        local_b = [t for t in range(start, end, 60) if is_boundary(t, tf)]
        assert len(local_b) == 25 * per_hour
        assert all(b - a == 3600 // per_hour for a, b in zip(local_b, local_b[1:]))
        utc_day = _utc(2025, 11, 2)
        assert sum(is_boundary(t, tf) for t in range(utc_day, utc_day + 86400, 60)) == 24 * per_hour


def test_freshness_and_settlements_on_the_hour():
    assert is_fresh(T0, T0 + MAX_DELAY, MAX_DELAY) and not is_fresh(T0, T0 + MAX_DELAY + 0.001, MAX_DELAY)
    assert is_fresh(T0, T0 - 0.4, MAX_DELAY)                     # our clock a little behind the venue's
    assert not is_fresh(T0, math.nan, MAX_DELAY)
    assert on_the_hour(T0 + 0.004) == T0 and on_the_hour(T0 - 0.003) == T0     # Hyperliquid's late rows
    assert on_the_hour(T0 + 59.9) == T0 and on_the_hour(T0 + 61.4) == T0 + 61.0
    with pytest.raises(ValueError):
        on_the_hour(math.inf)


def test_blackout_and_in_event():
    assert is_blackout(None) and is_blackout({}) and is_blackout(FIXED) and is_blackout(CPI)
    assert not is_blackout(CLEAR)
    assert is_real_event(CPI) and not is_real_event(FIXED) and not is_real_event(None) and not is_real_event(CLEAR)


# --- the order within a minute ------------------------------------------------------------------------

def test_a_backtest_minute_runs_funding_expiries_cancels_fills_then_bars_in_that_order():
    """Minute 13:00 is a real event window: the settlement placed on the hour comes first, then every book's
    expiry, then the cancel, then each coin's fills (every book, then the shadow with the same in_event), then
    its bar (every book, then the shadow) with the state at the bar's end. The 15m bar 12:45-13:00 closed by
    the 12:59 bar re-arms every book before that bar's exits."""
    d = _desk(events={T0: CPI})
    _warm(d, T0 - 900, T0)
    d.log.clear()
    d.seq.funding("BTC", T0 + 0.004, 0.0002, 1.0, 100.0)
    d.seq.begin_minute(T0)
    d.seq.bar_1m("BTC", _bar(T0))
    assert _calls(d.log) == [("funding", "BTC", T0, 0.0002), ("expire", T0), ("cancel", T0),
                             ("fill", "BTC", T0, True, True), ("bar", "BTC", T0, False)]
    shadow_fill = [i for i, row in enumerate(d.log) if row[:2] == ("shadow", "fill")]
    books_fill = [i for i, row in enumerate(d.log) if row[1] == "fill" and row[0] != "shadow"]
    assert shadow_fill and max(books_fill) < shadow_fill[0]                     # books first, same in_event
    assert d.log[shadow_fill[0]][4] is True
    assert d.state.settled["BTC"] == (T0, 0.0002, 1.0)
    d.seq.funding("BTC", T0, 0.0002, 1.0, 100.0)                               # the same one again
    d.seq.begin_minute(T0 + 60)
    assert ("funding", "BTC", T0, 0.0002) not in _calls(d.log)[5:]


def test_a_15m_bar_rearms_before_the_exits_of_the_bar_that_closed_it():
    d = _desk()
    _warm(d, T0 - 900, T0 - 60)
    d.log.clear()
    d.seq.begin_minute(T0 - 60)
    d.seq.bar_1m("BTC", _bar(T0 - 60))
    assert _calls(d.log) == [("expire", T0 - 60), ("fill", "BTC", T0 - 60, False, True), ("rearm", "BTC", T0),
                             ("bar", "BTC", T0 - 60, False)]


def test_waiting_entries_are_cancelled_in_every_blackout_minute_before_any_fill_and_a_missing_state_counts():
    states = {T0: FIXED, T0 + 60: None, T0 + 120: CLEAR}
    d = _desk(events=lambda t: states.get(t, CLEAR))
    for t in (T0, T0 + 60, T0 + 120):
        d.seq.begin_minute(t)
        d.seq.bar_1m("ETH", _bar(t))
        d.seq.close_minute(t)
    calls = [c for c in _calls(d.log) if c[0] in ("cancel", "fill")]
    assert calls == [("cancel", T0), ("fill", "ETH", T0, False, True), ("cancel", T0 + 60),
                     ("fill", "ETH", T0 + 60, False, True), ("fill", "ETH", T0 + 120, False, True)]


def test_the_cancel_follows_new_york_time_across_dst():
    """The fixed window 08:25-08:50 New York is 12:25 UTC on Friday 31 October 2025 (EDT) and 13:25 UTC on
    Monday 3 November (EST): the minute turn cancels at that UTC minute, not an hour off."""
    cal = EventCalendar(PCFG["events"])
    for day, first in ((_utc(2025, 10, 31, 12, 20), _utc(2025, 10, 31, 12, 25)),
                       (_utc(2025, 11, 3, 13, 20), _utc(2025, 11, 3, 13, 25))):
        d = _desk(events=lambda t: cal.state(t, None), since=day - 60)
        for t in range(day, day + 600, 60):
            d.seq.begin_minute(t)
            d.seq.close_minute(t)
        cancels = [c[1] for c in _calls(d.log) if c[0] == "cancel"]
        assert cancels and cancels[0] == first and first - 3600 not in cancels


# --- live: the boundary batch, the late batch, book state as of the boundary --------------------------

def _live_to_boundary(setups=None, sol_trades: bool = False):
    """Live: bars to 12:58 for every coin, trades in 12:59 for BTC and ETH (SOL silent unless asked)."""
    d = _desk("live", setups=setups)
    _warm(d, T0 - 900, T0 - 60, live=True)
    for sym in ("BTC", "ETH") + (("SOL",) if sol_trades else ()):
        d.seq.trade(sym, _trade(T0 - 50), T0 - 50)          # no skew: the flush at 13:00 + grace closes it
    return d


def test_a_late_batch_decides_against_the_book_state_as_of_the_boundary():
    """BTC's first 13:00 trade comes before the boundary's run and closes its 12:59 bar (the exits of that bar
    run at once, it ended by the boundary); its fill, a mark, the 13:00 settlement and the 13:00 minute's turn
    all wait. At 13:00 + grace the tick flushes ETH and decides BTC and ETH; SOL, silent in 12:59, waits. The
    backfill confirms SOL's minute empty at 13:00:05: SOL is decided in a batch of its own, as of 13:00, with
    nothing of minute 13:00 applied yet; only then do the funding, the turn, the fill and the mark run, in the
    order they came."""
    d = _live_to_boundary(setups={("SOL", T0): [_setup("SOL", T0)], ("BTC", T0): [_setup("BTC", T0)]})
    d.log.clear()
    rep = d.seq.trade("BTC", _trade(T0 + 0.3), T0 + 0.4)
    assert ("a", "bar", "BTC", T0 - 60, False) in d.log                         # ended by the boundary: now
    assert not [r for r in d.log if r[1] == "fill"] and d.seq.deferred() >= 2
    assert rep.checked == [("BTC", T0 - 60)]
    d.seq.funding("BTC", T0 + 0.004, 0.0003, 1.0, 100.0)
    d.seq.mark("BTC", 100.0, T0 + 1.0, now=T0 + 1.0)
    rep = d.seq.tick(T0 + GRACE, flush=SYMBOLS)
    (batch,) = rep.batches
    assert (batch.now, batch.symbols, batch.late) == (T0, ["BTC", "ETH"], False)
    assert d.seq.pending_boundary() == T0 and not rep.skipped
    d.log.clear()
    rep = d.seq.empty("SOL", T0 - 60, T0, now=T0 + 5)
    (late,) = rep.batches
    assert (late.now, late.at, late.symbols, late.late) == (T0, T0 + 5, ["SOL"], True)
    order = [r for r in d.log if r[0] in ("a", "strategy")]
    # the clear also closed SOL's 15m bar, which re-arms before the decision (it ended by the boundary)
    assert order[:3] == [("a", "rearm", "SOL", T0), ("strategy", "evaluate", "SOL", T0), ("a", "consider", "SOL", T0)]
    assert order[3:] == [("a", "funding", "BTC", T0, 0.0003), ("a", "expire", T0), ("a", "fill", "BTC", T0 + 0.3,
                                                                                    False, False),
                         ("a", "tick", "BTC", T0 + 0.3, False), ("a", "mark", "BTC", T0 + 1.0)]
    assert d.seq.pending_boundary() == T0 + 300 and d.seq.deferred() == 0
    assert d.state.settled["BTC"] == (T0, 0.0003, 1.0)


def test_a_late_batch_reads_its_inputs_as_of_the_boundary():
    """features.py accepts a sample stamped up to 300 s ahead (clock skew); a batch as of 13:00 reads the
    ctx, the book, the last trade and the liquidation sources as they stood at 13:00, nothing later."""
    d = _live_to_boundary()
    d.state.ctx = {"SOL": deque([MarketCtx("SOL", T0 - 30.0, VENUE, open_interest=10.0),
                                 MarketCtx("SOL", T0 + 5.0, VENUE, open_interest=11.0)])}
    d.seq.note_book(BookSnapshot("SOL", T0 - 10.0, VENUE, [(99.0, 1.0)], [(101.0, 1.0)]))
    d.seq.note_book(BookSnapshot("SOL", T0 + 3.0, VENUE, [(99.5, 1.0)], [(100.5, 1.0)]))
    d.state.liq_since = {"okx": T0 + 1.0, "bybit": T0 - 30000.0}
    d.seq.trade("SOL", _trade(T0 - 8.0), T0 - 8.0)               # SOL traded at 12:59:52 ...
    d.seq.trade("SOL", _trade(T0 + 0.5), T0 + 0.5)               # ... and at 13:00:00.5
    view = d.seq.inputs_as_of(T0)
    assert [c.ts for c in view.ctx["SOL"]] == [T0 - 30.0]
    assert view.book["SOL"].ts == T0 - 10.0 and view.last_trade_ts["SOL"] == T0 - 8.0
    assert view.liq_since == {"bybit": T0 - 30000.0}
    assert view.events == CLEAR
    raw = snapshot_inputs(d.state, "SOL", T0, PCFG)                # without the view: tomorrow's sample leaks in
    assert raw["ctx"].ts == T0 + 5.0 and raw["book"].ts == T0 + 3.0
    asof = snapshot_inputs(view, "SOL", T0, PCFG)
    assert asof["ctx"].ts == T0 - 30.0 and asof["book"].ts == T0 - 10.0
    rep = d.seq.tick(T0 + GRACE, flush=SYMBOLS)
    for batch in rep.batches:
        for kw in batch.inputs.values():
            assert kw["ctx"] is None or kw["ctx"].ts <= T0
            assert kw["book"] is None or kw["book"].ts <= T0


def test_a_decision_bar_not_closed_while_fresh_is_journaled_replayed_and_never_decided_later():
    d = _live_to_boundary(setups={("SOL", T0): [_setup("SOL", T0)]})
    d.seq.trade("BTC", _trade(T0 + 0.3), T0 + 0.4)
    d.seq.tick(T0 + GRACE, flush=SYMBOLS)
    d.log.clear()
    rep = d.seq.tick(T0 + MAX_DELAY, flush=SYMBOLS)                 # still fresh: SOL waits
    assert not rep.skipped and d.seq.pending_boundary() == T0
    rep = d.seq.tick(T0 + MAX_DELAY + 1, flush=SYMBOLS)
    assert rep.skipped == [(T0, "SOL")]
    skips = [d for d in rep.decisions if d.code == "replayed"]
    assert [(d.variant, d.symbol, d.ts, d.reason) for d in skips] == [("a", "SOL", T0, REPLAYED),
                                                                    ("b", "SOL", T0, REPLAYED)]
    assert ("a", "fill", "BTC", T0 + 0.3, False, False) in d.log                # the waiting events ran
    d.log.clear()
    rep = d.seq.empty("SOL", T0 - 60, T0, now=T0 + 12)                          # the bar closes too late
    assert not rep.batches and not [r for r in d.log if r[1] in ("evaluate", "consider")]


def test_a_book_that_opens_no_trades_misses_no_decision_but_still_gets_every_price():
    d = _live_to_boundary(setups={("BTC", T0): [_setup("BTC", T0)]})
    d.books[1].opens = False                                      # perps.open_books names the other one
    d.log.clear()
    d.seq.trade("BTC", _trade(T0 + 0.3), T0 + 0.4)
    d.seq.tick(T0 + GRACE, flush=SYMBOLS)
    rep = d.seq.tick(T0 + MAX_DELAY + 1, flush=SYMBOLS)            # SOL's bar never closed: replayed
    assert [(d.variant, d.symbol, d.code) for d in rep.decisions if d.code == "replayed"] == [("a", "SOL", "replayed")]
    asked = {who: {row[1] for row in d.log if row[0] == who} for who in ("a", "b")}
    assert "consider" in asked["a"] and not asked["b"] & {"consider", "skip"}
    assert {"bar", "fill", "tick"} <= asked["b"]                  # its open trades are managed as before


def test_a_backtest_decides_a_cleared_bar_in_its_own_batch_and_journals_a_lost_one_at_the_boundary():
    d = _desk(setups={("ETH", T0): [_setup("ETH", T0)]})
    _warm(d, T0 - 900, T0 - 60)
    d.seq.begin_minute(T0 - 60)
    d.seq.bar_1m("BTC", _bar(T0 - 60))
    d.seq.empty("ETH", T0 - 60, T0)                              # a complete file without this minute
    # SOL's file is missing: no bar, no clear
    rep = d.seq.close_minute(T0 - 60)
    assert [(b.now, b.at, b.symbols, b.late) for b in rep.batches] == [(T0, T0, ["BTC"], False),
                                                                       (T0, T0, ["ETH"], True)]
    assert rep.skipped == [(T0, "SOL")]
    assert [r for r in d.log if r[0] == "a" and r[1] in ("expire", "consider", "skip")][-3:] == [
        ("a", "expire", T0), ("a", "consider", "ETH", T0), ("a", "skip", "SOL", T0, "replayed")]


def test_when_every_bar_is_in_the_boundary_is_decided_at_once_and_nothing_waits():
    d = _live_to_boundary(sol_trades=True)
    for sym in SYMBOLS:
        rep = d.seq.trade(sym, _trade(T0 + 0.2), T0 + 0.3)
    (batch,) = rep.batches                                        # the last coin's bar completed the boundary
    assert batch.symbols == list(SYMBOLS) and batch.at == T0 + 0.3
    assert d.seq.pending_boundary() == T0 + 300 and d.seq.deferred() == 0
    assert [r[2] for r in d.log if r[:2] == ("a", "fill") and r[3] == T0 + 0.2] == list(SYMBOLS)


@pytest.mark.parametrize("tf,step", [("1m", 60), ("15m", 900)])
def test_each_decision_timeframe_decides_only_at_its_own_boundaries(tf, step):
    pcfg = perps_section_config({"decision_tf": tf})
    d = _desk(pcfg=pcfg, since=T0 - 60)
    _warm(d, T0 - 1800, T0 - 120)
    d.log.clear()
    seen = []
    for t in range(T0 - 60, T0 + 1800, 60):
        d.seq.begin_minute(t)
        for sym in SYMBOLS:
            d.seq.bar_1m(sym, _bar(t))
        seen.extend(b.now for b in d.seq.close_minute(t).batches)
    assert seen == [b for b in range(T0, T0 + 1801, 60) if b % step == 0]


def test_the_deferred_queue_is_bounded(monkeypatch):
    monkeypatch.setattr(timing, "_DEFER_MAX", 3)
    d = _live_to_boundary()
    d.seq.trade("BTC", _trade(T0 + 0.1), T0 + 0.2)
    d.seq.tick(T0 + GRACE, flush=SYMBOLS)                         # BTC and ETH decided, SOL waits
    rep = None
    for i in range(4):
        rep = d.seq.mark("BTC", 100.0, T0 + 3 + i, now=T0 + 3 + i)
        if rep.skipped:
            break
    assert rep.skipped == [(T0, "SOL")] and d.seq.deferred() == 0


# --- late bars, the restart replay, the end -----------------------------------------------------------

def test_a_late_bar_goes_to_every_book_and_the_shadow_at_the_time_it_came():
    d = _desk("live")
    _warm(d, T0 - 900, T0 - 60, live=True)
    d.log.clear()
    d.seq.bar_1m("BTC", _bar(T0 - 300, 90.0), now=T0 - 50)
    assert [r for r in d.log if r[1] == "late"] == [("a", "late", "BTC", T0 - 300, T0 - 50),
                                                   ("b", "late", "BTC", T0 - 300, T0 - 50),
                                                   ("shadow", "late", "BTC", T0 - 300, T0 - 50)]
    assert not [r for r in d.log if r[1] in ("fill", "bar")]


def test_a_restart_replay_manages_exits_after_the_last_bar_only_and_decides_nothing():
    d = _desk("live", since=None)
    last = T0 - 600
    d.seq.begin_replay({"BTC": last, "ETH": last, "SOL": None})
    for t in range(T0 - 900, T0 + 300, 60):
        for sym in SYMBOLS:
            d.seq.bar_1m(sym, _bar(t), now=T0 + 400)
    rep = d.seq.end_replay(T0 + 300)
    assert not rep.batches and not [r for r in d.log if r[1] in ("evaluate", "consider", "skip")]
    btc_bars = sorted({r[3] for r in d.log if r[:3] == ("a", "bar", "BTC")})
    sol_bars = sorted({r[3] for r in d.log if r[:3] == ("a", "bar", "SOL")})
    assert btc_bars == list(range(last + 60, T0 + 300, 60))                    # after its last processed bar
    assert sol_bars == list(range(T0 - 900, T0 + 300, 60))                     # nothing known: every bar
    assert d.seq.pending_boundary() == T0 + 600                                # the first decision after it


def test_risk_off_closes_at_the_worse_of_the_stop_and_the_price():
    d = _desk("live")
    a, b = d.books
    a.broker.positions["BTC"] = SimpleNamespace(side="long", stop=95.0, opened_at=T0 - 600)
    b.broker.positions["BTC"] = SimpleNamespace(side="short", stop=105.0, opened_at=T0 - 600)
    d.seq.risk_off("BTC", 97.0, T0 - 100)
    closes = [r for r in d.log if r[1] == "close"]
    assert closes == [("a", "close", "BTC", 95.0, T0 - 100, "risk_off", {"gap_unreplayable": True}),
                      ("b", "close", "BTC", 105.0, T0 - 100, "risk_off", {"gap_unreplayable": True})]
    d.log.clear()
    d.seq.risk_off("BTC", 97.0, T0 - 100, opened_before=T0 - 900)              # both opened after the hole
    assert not [r for r in d.log if r[1] == "close"]


def test_end_of_data_closes_every_position_and_a_shutdown_drops_the_waiting_orders():
    d = _desk()
    d.seq.finish({"BTC": (101.0, float(T0)), "SOL": (55.0, float(T0))})
    assert [r for r in d.log if r[1] == "close"] == [
        ("a", "close", "BTC", 101.0, T0, "end_of_data", None), ("b", "close", "BTC", 101.0, T0, "end_of_data", None),
        ("a", "close", "SOL", 55.0, T0, "end_of_data", None), ("b", "close", "SOL", 55.0, T0, "end_of_data", None)]
    d = _live_to_boundary()
    d.seq.trade("BTC", _trade(T0 + 0.3), T0 + 0.4)
    d.seq.tick(T0 + GRACE, flush=SYMBOLS)
    rep = d.seq.shutdown(T0 + 3)
    assert rep.skipped == [(T0, "SOL")] and d.seq.deferred() == 0
    assert [r for r in d.log if r[1] == "drop"] == [("a", "drop", T0 + 3), ("b", "drop", T0 + 3)]
    assert d.log.index(("a", "fill", "BTC", T0 + 0.3, False, False)) < d.log.index(("a", "drop", T0 + 3))


def test_the_sequencer_refuses_a_mode_or_timeframe_it_does_not_know():
    with pytest.raises(ValueError):
        _desk(mode="paper")
    with pytest.raises(ValueError):
        next_boundary(T0, "4h")
    with pytest.raises(ValueError):
        _desk().seq.funding("BTC", T0, 0.0001, 0.0, 100.0)          # an interval of 0 h cannot be paid
