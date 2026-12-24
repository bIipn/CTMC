"""The 1h long-hold book end to end, beside the 4h one: the made-up market of test_perps_swing through the
real backtester, the pipeline the live desk shares (timing.Sequencer -> build_snapshot -> Strategy.evaluate
-> decide_all -> fills -> exits).

SOL drifts sideways for weeks, then climbs 0.75% an hour for 26 hours and gives 15% back in three. The replay
starts five minutes before 08:00, four hours into the climb:

  08:00 day 1  the 1h bar closes above the highest high of the 120 one-hour bars before it, and the first 4h
               bar of the climb closes above the 30 four-hour bars before it: the real Strategy returns both
               long-hold setups. The swing1h book opens the 1h one with the stop 3 ATR(1h) under the price,
               the swing book opens the 4h one with its own, farther stop, and neither takes the other's
  day 1-2      nothing but the trail touches the 1h trade: no breakeven, no time limit, and the stop follows
               10 ATR(1h) behind the best price
  06:00 day 2  the top; on the way down the 1h book's stop is hit first, nearer the top than the 4h book's

Everything asserted is read from the run's own snapshots, decisions and trades.
"""
from __future__ import annotations

import pytest

import test_perps_backtest as BT
import test_perps_swing as S4
from ctmc.perps.backtest import load_data
from ctmc.perps.config import perps_section_config, variant_config
from ctmc.perps.indicators import atr
from ctmc.perps.models import FILTER_BLOCKERS

SYM, H = S4.SYM, S4.H
SIGNAL, START, TOP, END, WARMUP = S4.SIGNAL, S4.START, S4.TOP, S4.END, S4.WARMUP
PCFG = perps_section_config({"symbols": [SYM]})
SWING1H = variant_config(PCFG, "swing1h")
BASE = variant_config(PCFG, "base")
LOOKBACK = PCFG["strategy"]["swing1h_lookback"]


class _Run:
    pass


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    root = tmp_path_factory.mktemp("swing1h_history")
    mp = pytest.MonkeyPatch()
    mp.setattr(BT, "_price", S4.price)
    try:
        BT.write_history(root, (SYM,), START, END, WARMUP)
        out = _Run()
        out.bt = S4.Capture(PCFG, load_data(root, (SYM,), START, END, WARMUP), books=["base", "swing", "swing1h"],
                            calendar=None)
        out.res = out.bt.run()
        out.bars = [BT._bar(SYM, t, 60) for t in range(SIGNAL, END, 60)]
        out.bars_1h = [BT._bar(SYM, t, H) for t in range(SIGNAL - (LOOKBACK + 141) * H, SIGNAL, H)]
    finally:
        mp.undo()
    return out


def skipped(run, now: int, book: str, kind: str):
    """The book's skip of the setup of that kind in the batch decided at `now`."""
    return next(d for d in S4.batch(run, now).decisions if d.variant == book and d.kind == kind)


def atr_1h(run, ts: float) -> float:
    """ATR(1h) as the desk knew it at `ts`: the latest decision snapshot's."""
    return [b.snaps[SYM].atr["1h"] for b in run.bt.batches if b.now <= ts and SYM in b.snaps][-1]


def test_the_strategy_sees_the_1h_breakout_and_puts_the_stop_three_1h_atrs_away(run):
    b = S4.batch(run, SIGNAL)
    assert sorted((s.symbol, s.side, s.kind) for s in b.setups if s.kind.startswith("swing")) == [
        (SYM, "long", "swing"), (SYM, "long", "swing1h")]
    setup, snap = next(s for s in b.setups if s.kind == "swing1h"), b.snaps[SYM]
    # the level is the highest high of the 120 one-hour bars before the bar that just closed, from the market itself
    window = run.bars_1h[-(LOOKBACK + 1):]
    assert setup.level_kind == "donchian_1h" and setup.level == max(x.h for x in window[:-1]) < window[-1].c
    assert setup.stops == {"1h": pytest.approx(snap.price - 3.0 * snap.atr["1h"])}
    # the ATR is the 1h one: the same figure from the market's own 1h bars, between the 15m and the 4h ones
    assert snap.atr["1h"] == pytest.approx(atr(run.bars_1h, 14), rel=0.03)
    assert snap.atr["4h"] > 1.5 * snap.atr["1h"] > 1.5 * snap.atr["15m"]
    # ... so its stop is the nearer of the two long-hold stops
    far = next(s for s in b.setups if s.kind == "swing")
    assert far.stops["4h"] < setup.stops["1h"] < snap.price


def test_each_long_hold_book_opens_its_own_kind_and_the_base_book_neither(run):
    setup = next(s for s in S4.batch(run, SIGNAL).setups if s.kind == "swing1h")
    [took] = S4.entered(run, "swing1h")
    assert (took.kind, took.side, took.trigger_id) == ("swing1h", "long", setup.trigger_id)
    assert took.plan.basis == "1h" and took.plan.stop == pytest.approx(setup.stops["1h"])     # its own stop, not widened
    # $100 of margin at the highest rung whose loss at the stop fits $20: here the top rung, 10x
    assert (took.plan.leverage, took.plan.margin, took.plan.notional) == (10.0, 100.0, 1000.0)
    assert 10.0 < took.plan.planned_loss <= SWING1H["risk"]["max_loss_usd"]
    [other] = S4.entered(run, "swing")
    assert (other.kind, other.plan.basis) == ("swing", "4h") and other.plan.planned_loss > took.plan.planned_loss
    # each long-hold book refuses the other's kind by name, and base refuses both
    assert skipped(run, SIGNAL, "swing", "swing1h").code == "kind"
    assert skipped(run, SIGNAL, "swing1h", "swing").code == "kind"
    left = skipped(run, SIGNAL, "base", "swing1h")
    assert left.action == "skip" and left.code in FILTER_BLOCKERS | {"kind"}
    assert not [t for t in run.res.trades["base"] if t.kind.startswith("swing")] and not S4.entered(run, "base")


def test_the_trade_outlives_every_time_limit_and_ends_on_its_trailed_stop_in_profit(run):
    trades = run.res.trades["swing1h"]
    assert [(t.side, t.kind, t.reason) for t in trades] == [("long", "swing1h", "stop_trail")]
    t = trades[0]
    assert t.opened_at == SIGNAL and t.meta["basis"] == "1h"
    assert t.hold_s > 20 * H > BASE["exits"]["max_hold_trailing_h"] * H       # base: 4 h, or 12 h once proven
    assert TOP < t.closed_at < TOP + 3 * H                                     # stopped on the way down
    assert t.net > 0 and t.r_multiple > 1.0


def test_the_stop_that_ended_it_sat_ten_1h_atrs_behind_the_best_price(run):
    t = run.res.trades["swing1h"][0]
    plan = S4.entered(run, "swing1h")[0].plan
    best, stop = plan.fill, plan.stop
    for b in run.bars:                               # the broker's order: the bar first, then the exit rules
        if b.t + 60 > t.closed_at:
            break
        best = max(best, b.h)
        stop = max(stop, best - 10.0 * atr_1h(run, b.t + 60))
    assert stop > plan.fill                           # the trail had carried the stop past the entry
    slip = PCFG["costs"]["stop_slippage_bps"] / 1e4
    assert t.exit == pytest.approx(stop * (1.0 - slip), rel=2e-4)
    assert best - stop == pytest.approx(10.0 * atr_1h(run, TOP), rel=0.02)


def test_the_1h_books_stop_sits_closer_so_it_leaves_the_fall_first_and_higher(run):
    [fast], [slow] = run.res.trades["swing1h"], run.res.trades["swing"]
    assert fast.opened_at == slow.opened_at == SIGNAL and fast.reason == slow.reason == "stop_trail"
    assert fast.closed_at < slow.closed_at and fast.exit > slow.exit > slow.entry
    # the same notional and a nearer stop: more R for the same move, and more of the climb kept
    assert fast.r_multiple > slow.r_multiple and fast.net > slow.net > 0
