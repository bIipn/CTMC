"""The long-hold book end to end: one made-up market through the real backtester, the pipeline the live desk
shares (timing.Sequencer -> build_snapshot -> Strategy.evaluate -> decide_all -> fills -> exits).

SOL drifts sideways for weeks, then climbs 0.75% an hour for 26 hours and gives 15% back in three. The replay
starts five minutes before the first 4h bar of the climb closes:

  08:00 day 1  the 4h bar closes above the highest high of the 30 bars before it: the real Strategy returns
               a swing long, the swing book opens it with the stop 3 ATR(4h) under the price, the base book
               leaves it alone
  day 1-2      nothing but the trail touches the trade: no breakeven, no time limit (base would have closed
               it after 4 hours, or 12 once proven), and the stop follows 10 ATR(4h) behind the best price
  06:00 day 2  the top; on the way down the trailed stop is hit and the trade ends in profit

Everything asserted is read from the run's own snapshots, decisions and trades.
"""
from __future__ import annotations

import math

import pytest

import test_perps_backtest as BT
from ctmc.perps.backtest import load_data
from ctmc.perps.config import perps_section_config, variant_config
from ctmc.perps.indicators import atr
from ctmc.perps.models import FILTER_BLOCKERS

SYM = "SOL"
H = 3600
DAY1 = BT._utc(2025, 3, 10)             # a Monday; the fixed event windows sit at 12:25 and 17:55 UTC
CLIMB = DAY1 + 4 * H                    # 04:00: the climb starts with a new 4h bar
SIGNAL = DAY1 + 8 * H                   # 08:00: that bar closes
START = SIGNAL - 300
TOP = CLIMB + 26 * H                    # 06:00 the next day
END = TOP + 4 * H
WARMUP = 45                             # days of 4h history: the 4h trend reads 255 bars
PCFG = perps_section_config({"symbols": [SYM]})
SWING = variant_config(PCFG, "swing")
BASE = variant_config(PCFG, "base")


def price(sym: str, t: float) -> float:
    wiggle = 0.0008 * math.sin(t / 60.0 / 37.0) + 0.0004 * math.sin(t / 60.0 / 5.3)
    flat = 0.006 * math.sin(min(t, CLIMB) / (4 * H * 1.3))
    if t < CLIMB:
        return 140.0 * (1.0 + flat + wiggle)
    up = 0.0075 * (min(t, TOP) - CLIMB) / H
    down = 0.15 * min(1.0, max(0.0, t - TOP) / (3 * H))
    return 140.0 * (1.0 + flat) * (1.0 + up + wiggle) * (1.0 - down)


class Capture(BT.Capture):
    """Also keeps what the books reported: (book, symbol, kind, object), an entry's Decision among them."""

    def _absorb(self, rep):
        self.entries = getattr(self, "entries", [])
        self.entries.extend(rep.entries)
        super()._absorb(rep)


class _Run:
    pass


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    root = tmp_path_factory.mktemp("swing_history")
    mp = pytest.MonkeyPatch()
    mp.setattr(BT, "_price", price)
    try:
        BT.write_history(root, (SYM,), START, END, WARMUP)
        out = _Run()
        out.bt = Capture(PCFG, load_data(root, (SYM,), START, END, WARMUP), books=["base", "swing"], calendar=None)
        out.res = out.bt.run()
        out.bars = [BT._bar(SYM, t, 60) for t in range(SIGNAL, END, 60)]
        out.bars_4h = [BT._bar(SYM, t, 4 * H) for t in range(SIGNAL - 141 * 4 * H, SIGNAL, 4 * H)]
    finally:
        mp.undo()
    return out


def batch(run, now: int):
    return next(b for b in run.bt.batches if b.now == now)


def skipped(run, now: int, book: str):
    """The book's skip of the swing setup in the batch decided at `now`."""
    return next(d for d in batch(run, now).decisions if d.variant == book and d.kind == "swing")


def entered(run, book: str):
    """The book's entry decisions, written when the order filled; each carries its plan."""
    return [obj for name, _, kind, obj in run.bt.entries if name == book and kind == "decision" and obj.action == "enter"]


def atr_4h(run, ts: float) -> float:
    """ATR(4h) as the desk knew it at `ts`: the latest decision snapshot's."""
    return [b.snaps[SYM].atr["4h"] for b in run.bt.batches if b.now <= ts and SYM in b.snaps][-1]


def test_the_strategy_sees_the_4h_breakout_and_puts_the_stop_three_4h_atrs_away(run):
    b = batch(run, SIGNAL)
    setups = [s for s in b.setups if s.kind == "swing"]
    assert [(s.symbol, s.side) for s in setups] == [(SYM, "long")]
    setup, snap = setups[0], b.snaps[SYM]
    assert setup.level_kind == "donchian_4h" and setup.level < snap.price
    assert setup.stops == {"4h": pytest.approx(snap.price - 3.0 * snap.atr["4h"])}
    # the ATR is the 4h one: the same figure from the market's own 4h bars, well above the faster timeframes'
    assert snap.atr["4h"] == pytest.approx(atr(run.bars_4h, 14), rel=0.03)
    assert snap.atr["4h"] > 1.5 * snap.atr["1h"] > 1.5 * snap.atr["15m"]


def test_the_swing_book_opens_it_and_the_base_book_leaves_it_alone(run):
    setup = next(s for s in batch(run, SIGNAL).setups if s.kind == "swing")
    [took] = entered(run, "swing")
    assert (took.kind, took.side, took.trigger_id) == ("swing", "long", setup.trigger_id)
    assert took.plan.basis == "4h" and took.plan.stop == pytest.approx(setup.stops["4h"])     # its own stop, not widened
    # $100 of margin at the highest rung whose loss at the stop fits $20: here the top rung, 10x
    assert (took.plan.leverage, took.plan.margin, took.plan.notional) == (10.0, 100.0, 1000.0)
    assert 15.0 < took.plan.planned_loss <= SWING["risk"]["max_loss_usd"]
    left = skipped(run, SIGNAL, "base")
    assert left.action == "skip" and left.code in FILTER_BLOCKERS | {"kind"}
    assert not [t for t in run.res.trades["base"] if t.kind == "swing"] and not entered(run, "base")


def test_the_trade_outlives_every_time_limit_and_ends_on_its_trailed_stop_in_profit(run):
    trades = run.res.trades["swing"]
    assert [(t.side, t.kind, t.reason) for t in trades] == [("long", "swing", "stop_trail")]
    t = trades[0]
    assert t.opened_at == SIGNAL and t.meta["basis"] == "4h"
    assert t.hold_s > 24 * H > BASE["exits"]["max_hold_trailing_h"] * H       # base: 4 h, or 12 h once proven
    assert TOP < t.closed_at < TOP + 3 * H                                     # stopped on the way down
    assert t.net > 0 and t.r_multiple > 1.0


def test_the_stop_that_ended_it_sat_ten_4h_atrs_behind_the_best_price(run):
    t = run.res.trades["swing"][0]
    plan = entered(run, "swing")[0].plan
    best, stop = plan.fill, plan.stop
    for b in run.bars:                               # the broker's order: the bar first, then the exit rules
        if b.t + 60 > t.closed_at:
            break
        best = max(best, b.h)
        stop = max(stop, best - 10.0 * atr_4h(run, b.t + 60))
    assert stop > plan.fill                           # the trail had carried the stop past the entry
    slip = PCFG["costs"]["stop_slippage_bps"] / 1e4
    assert t.exit == pytest.approx(stop * (1.0 - slip), rel=2e-4)
    assert best - stop == pytest.approx(10.0 * atr_4h(run, TOP - 2 * H), rel=0.02)
