"""The explained journal (docs/PERPS_SPEC.md 6.22): explain.py's plain-English entries, exits, skips, waiting
orders and roll-ups; journal.py's collector, day files, retention and size guard; the trade alerts that carry
the short explanation; the engine and the backtester writing the journal; and `perps journal`.

Offline and deterministic: every file goes under tmp_path, nothing under the repository's data/. Every
price, setup and trade is made up. The books are the real ones (book.py, paper.py, risk.py, exits.py), so
the numbers explained are the numbers the desk computes.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import math
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ctmc import alerts
from ctmc.perps import backtest, cli, history
from ctmc.perps.backtest import Backtester, load_data, write_report
from ctmc.perps.book import Book
from ctmc.perps.config import PERPS_DEFAULTS, perps_section_config, variant_config
from ctmc.perps.engine import PerpsEngine
from ctmc.perps.explain import (GLOSS_R, TEACH_CAVEAT, explain_entry, explain_order_end, explain_rollup,
                                ladder_steps, telegram_cut)
from ctmc.perps.journal import JOURNAL_DIR, Journal, JournalWriter, StreamWriter, day_file, read_journal
from ctmc.perps.models import (TF_SECONDS, Bar, ClosedTrade, Decision, ExitInputs, FeedStatus, Plan, Setup,
                               Snapshot, Trade)
from ctmc.perps.risk import plan_trade
from ctmc.perps.store import PerpsStore


def utc(y, mo, d, h=0, mi=0, s=0) -> int:
    return int(datetime(y, mo, d, h, mi, s, tzinfo=timezone.utc).timestamp())


LADDER = {"risk": {"leverage_ladder": [25, 20, 10, 5]}}          # as config.yaml ships it
PCFG = perps_section_config(LADDER)
WIDE = perps_section_config({"risk": {"leverage_ladder": [25, 20, 10, 5], "max_loss_usd": 30.0}})
T0 = utc(2026, 12, 16, 17, 35)        # Wednesday 09:35 PST
REASONS = ["Higher timeframes up: 1w ▲ 1d ▲ 4h ▲ 1h ▲ 15m ▲ (bias +0.82)",
           "5m closed above yesterday's high 98,450 on 1.7x volume",
           "Buyers took 58% of taker volume over 15m, CVD agrees",
           "Volume +1.4σ for a Wednesday 09:35 PT; 5m bar 1.7x the 20-bar average",
           "OI +1.2% in 1h with price up: new longs", "Funding +0.004%/8h: not crowded",
           "Trending (ADX 27)", "3.1R of room to 100,350"]
COMPONENTS = {"trend": 0.82, "setup": 0.8, "flow": 0.86, "participation": 0.78, "positioning": 0.7, "context": 1.0}


def mk_setup(symbol="BTC", side="long", price=98620.0, stop_pct=0.0056, *, kind="breakout", score=72.4,
             regime="trend", blockers=None, target_r=3.0, ts=T0, level_kind="prior_day_high", level=None,
             target=None) -> Setup:
    s = 1 if side == "long" else -1
    stop = round(price * (1 - s * stop_pct), 4)
    level = level if level is not None else round(price * (1 - s * stop_pct / 3), 4)
    target = target if target is not None else round(price + s * target_r * price * stop_pct, 4)
    room = abs(target - price) / abs(price - stop)
    return Setup(symbol=symbol, side=side, ts=float(ts), kind=kind, trigger_id=f"{symbol}:{side}:{kind}:{level}",
                 score=score, entry=price, stop=stop, stops={"15m": stop, "5m": stop}, target=target,
                 room_r={"15m": room, "5m": room}, level=level, level_kind=level_kind, atr=price * 0.0018,
                 coverage=1.0, components=dict(COMPONENTS), reasons=list(REASONS), blockers=dict(blockers or {}),
                 features={"bias": 0.82 * s, "coverage": 1.0, "room_r": {"15m": room}, "ext_atr": 0.9,
                           "buy_ratio_15m": 0.58, "cvd_slope_30m": 12.0, "volume_z": 1.4, "oi_change_1h": 0.012,
                           "funding_8h": 0.00004, "regime": regime, "spread_frac": 0.00002,
                           "stop_pct": {"15m": stop_pct, "5m": stop_pct}, "level": level, "level_kind": level_kind,
                           "target_kind": "prior_week_high"})


def snap(setup: Setup) -> Snapshot:
    return Snapshot(symbol=setup.symbol, ts=setup.ts, price=setup.entry, venue="binance")


def mk_book(name="base", pcfg=PCFG) -> Book:
    return Book(variant_config(pcfg, name), pcfg)


def enter(book: Book, setup: Setup, fill_px: float | None = None, journal: Journal | None = None):
    """Queue the setup in the book and fill it at the next trade; feed the journal as the Sequencer would."""
    assert book.consider(setup, snap(setup), setup.ts) is None
    if journal is not None:
        journal.tick(setup.ts)
    res = book.fill_pending(setup.symbol, fill_px or setup.entry, setup.ts + 3.0, spread_frac=0.00002)
    assert res.opened, res.decisions
    notes = []
    if journal is not None:
        for d in res.decisions:
            journal.on_entry((book.name, setup.symbol, "decision", d))
        for pos in res.opened:
            notes.append(journal.on_entry((book.name, setup.symbol, "opened", pos)))
    return res.decisions[0], res.opened[0], notes


def bar(t: int, o: float, h: float, l: float, c: float) -> Bar:
    return Bar(int(t), o, max(o, h, c), min(o, l, c), c, 10.0, 5.0, 100, True, "binance")


XIN = ExitInputs(atr={"5m": 90.0, "15m": 180.0, "1h": 400.0}, trend_1h=1)


# --------------------------------------------------------------------------------------------- #
# entries

def test_an_entry_says_the_score_parts_the_bias_the_reasoning_and_the_size_math():
    book = mk_book()
    d, pos, _ = enter(book, mk_setup(), 98624.0)
    note, info = explain_entry(d, pos, variant_config(PCFG, "base"), PCFG)
    full, short = note.full, note.short
    for part in ("trend 24.6/30", "setup 20.0/25", "flow 12.9/15", "participation 7.8/10", "positioning 7.0/10",
                 "context 10.0/10"):
        assert part in full and part in short
    assert "score 72.4" in full and "bias +0.82" in full and "regime trend" in full and "volume z +1.40" in full
    assert "OI +1.20%/1h" in full and "funding +0.0040%/8h" in full and "extension +0.90 ATR(1h)" in full
    assert "1w ▲ 1d ▲ 4h ▲ 1h ▲ 15m ▲" in full                    # the trend per timeframe, from the setup
    assert "closed above yesterday's high" in full and "a long needs +0.40 or more" in full
    assert "cleared this book's minimum of 60" in full and "this book needs 2R" in full
    assert "0.58% from the fill" in full and "half an ATR(15m) below the broken level" in full
    assert "Liquidation 94,899, 3.80% away at 20x" in full and "the rule allows at most 50%" in full
    assert "25x: skipped, the planned loss would be $18.36, over the $15.00 cap" in full
    assert "20x: chosen, the highest rung" in full
    assert "Margin $100.00, notional $2,000.00" in full and "Planned loss $14.69" in full
    assert GLOSS_R in full and note.kind == "entry" and note.book == "base"
    assert info.leverage == 20 and info.regime == "trend" and info.ignored == []
    assert note.data["ladder"][0].startswith("25x: skipped") and note.data["leverage"] == 20


def test_a_btc_setup_with_a_one_percent_stop_gets_25x_where_the_cap_allows():
    book = mk_book(pcfg=WIDE)
    d, pos, _ = enter(book, mk_setup(stop_pct=0.0099))
    assert pos.leverage == 25
    note, _ = explain_entry(d, pos, variant_config(WIDE, "base"), WIDE)
    assert "25x: chosen, the highest rung where the planned loss" in note.full and "fits the $30.00 cap" in note.full
    assert "Leverage 25x." in note.full and "25x chosen" in note.short


def test_sol_is_capped_at_20x_and_the_journal_says_so():
    book = mk_book(pcfg=WIDE)
    d, pos, _ = enter(book, mk_setup("SOL", price=150.0, stop_pct=0.0099))
    assert pos.leverage == 20
    note, _ = explain_entry(d, pos, variant_config(WIDE, "base"), WIDE)
    assert "25x: skipped, over SOL's 20x venue limit" in note.full
    assert "20x: chosen" in note.full and "25x over the 20x limit" in note.short


def test_a_wide_stop_drops_to_10x_with_the_stated_reason():
    book = mk_book(pcfg=WIDE)
    d, pos, _ = enter(book, mk_setup(stop_pct=0.016))
    assert pos.leverage == 10
    note, _ = explain_entry(d, pos, variant_config(WIDE, "base"), WIDE)
    full = note.full
    assert "25x: skipped, the stop (1.62% away) would sit past half way to liquidation (2.78% away at 25x)" in full
    assert "20x: skipped, the planned loss would be $" in full and "over the $30.00 cap" in full
    assert "10x: chosen" in full
    assert "25x puts the stop past half way to liquidation, 20x would risk $" in note.short


def test_a_stop_past_half_way_to_liquidation_skips_the_rung():
    pcfg = perps_section_config({"risk": {"leverage_ladder": [25, 20, 10, 5], "max_loss_usd": 60.0,
                                          "cluster_risk_usd": 120.0, "daily_loss_usd": 180.0}})
    book = mk_book(pcfg=pcfg)
    d, pos, _ = enter(book, mk_setup(stop_pct=0.015))
    assert pos.leverage == 20
    note, _ = explain_entry(d, pos, variant_config(pcfg, "base"), pcfg)
    assert "25x: skipped, the stop (1.52% away) would sit past half way to liquidation" in note.full


def test_the_ladder_replay_lands_on_plan_trade_for_every_plan():
    """explain never records anything new for the leverage: it replays plan_trade's ladder from the plan, and
    the replay must agree with plan_trade itself across symbols, sides, stops, caps and books."""
    count = 0
    for cap in (15.0, 30.0, 60.0):
        pcfg = perps_section_config({"risk": {"leverage_ladder": [25, 20, 10, 5], "max_loss_usd": cap}})
        for book in ("base", "stop5m", "fixed10"):
            v = variant_config(pcfg, book)
            for sym, px in (("BTC", 90000.0), ("ETH", 3200.0), ("SOL", 150.0)):
                for side in ("long", "short"):
                    for pct in (0.0026, 0.0045, 0.0055, 0.007, 0.01, 0.015, 0.028):
                        for maker in (False, True):
                            s = 1 if side == "long" else -1
                            stop = px * (1 - s * pct)
                            st = Setup(symbol=sym, side=side, ts=0.0, kind="breakout", trigger_id="x", score=70.0,
                                       entry=px, stops={"15m": stop, "5m": stop})
                            plan = plan_trade(st, v["risk"], pcfg["costs"], pcfg["maintenance_margin"][sym],
                                              pcfg["max_leverage"][sym], basis=v["strategy"]["stop_basis"], price=px,
                                              stop=stop, maker_entry=maker, spread_frac=0.0001)
                            if not isinstance(plan, Plan):
                                continue
                            steps, ok = ladder_steps(plan, side, sym, v["risk"], pcfg["costs"],
                                                     pcfg["maintenance_margin"][sym], pcfg["max_leverage"][sym])
                            assert ok, (book, sym, side, pct, maker, steps)
                            count += 1
    assert count > 300


def test_an_ignored_warning_is_named_at_the_entry():
    warn = {"regime": "ranging (ADX 15): breakouts need a trend"}
    book = mk_book("loose")
    d, pos, _ = enter(book, mk_setup(regime="range", blockers=warn))
    note, info = explain_entry(d, pos, variant_config(PCFG, "loose"), PCFG)
    assert "Warning this book ignores (base would refuse): ranging (ADX 15): breakouts need a trend." in note.full
    assert "Ignored warning: ranging (ADX 15)" in note.short and info.ignored == ["regime"]


def test_an_open_sky_short_reads_its_mirror_words():
    book = mk_book()
    st = mk_setup(side="short", price=3200.0, stop_pct=0.006, level_kind="prior_day_low")
    st.target, st.room_r = None, {"15m": math.inf, "5m": math.inf}
    st.features["target_kind"] = None
    d, pos, _ = enter(book, st)
    note, _ = explain_entry(d, pos, variant_config(PCFG, "base"), PCFG)
    assert "closed below yesterday's low" in note.full and "a short needs -0.40 or less" in note.full
    assert "half an ATR(15m) above the broken level" in note.full and "open sky" in note.full
    assert "No level ahead (open sky)." in note.short


def mk_swing(symbol="SOL", side="long", price=150.0, stop_pct=0.08, *, target=None, blockers=None) -> Setup:
    """A 4h breakout as the swing kind builds it: one stop, on the 4h basis, 3 ATR(4h) from the price."""
    s = 1 if side == "long" else -1
    stop = round(price * (1 - s * stop_pct), 4)
    level = round(price * (1 - s * 0.004), 4)
    room = math.inf if target is None else abs(target - price) / abs(price - stop)
    return Setup(symbol=symbol, side=side, ts=float(T0), kind="swing", trigger_id=f"{symbol}:{side}:swing:{level}",
                 score=31.0, entry=price, stop=stop, stops={"4h": stop}, target=target, room_r={"4h": room},
                 level=level, level_kind="donchian_4h", atr=price * 0.0018, coverage=1.0,
                 components=dict(COMPONENTS, setup=0.4), reasons=["4h closed above the 30-bar high 149.40"],
                 blockers=dict(blockers or {}),
                 features={"bias": 0.2 * s, "coverage": 1.0, "room_r": {"4h": room}, "regime": "range",
                           "spread_frac": 0.00002, "stop_pct": {"4h": stop_pct}, "level": level,
                           "level_kind": "donchian_4h", "target_kind": "prior_week_high" if target else None})


def test_a_swing_entry_reads_as_a_4h_breakout_held_by_a_far_trail():
    book = mk_book("swing")
    d, pos, _ = enter(book, mk_swing())
    note, info = explain_entry(d, pos, variant_config(PCFG, "swing"), PCFG)
    full, short = note.full, note.short
    assert "LONG SOL 4h breakout · swing · 2x" in full and "Why: 4h breakout long" in short
    assert ("The 4h bar closed above the highest high of the 30 four-hour bars before it at 149.40: a 4h breakout "
            "long.") in full
    assert "8.02% from the fill: 3 ATR(4h) below the price at the decision (4h basis)" in full
    assert "This book takes every 4h breakout: the score only ranks the coins that signal together." in full
    assert "cleared this book's minimum" not in full and "this book needs" not in full
    assert "No level stands ahead within the history checked (open sky)." in full and "room check" not in full
    assert ("Management: no breakeven, the stop trails 10 ATR(4h) behind the best price from 0.1R, no time "
            "limit.") in full
    assert "10x: skipped, the stop (8.02% away) would sit past half way to liquidation" in full
    assert "2x: chosen, the highest rung" in full and info.leverage == 2
    assert "Margin $100.00, notional $200.00" in full
    # eleven rungs: the short text names how many were passed over, the last of them and the one chosen
    assert "2x (6 higher rungs skipped, 2.5x would risk $20.40, over the $20.00 cap, 2x chosen), margin" in short
    # the book ignores the bias warning, so the bias sentence states no requirement it does not have
    assert "The higher timeframes lean up (bias +0.20; this book trades with or against them)." in full
    assert "a long needs" not in full
    assert "The 4h bar closed above the highest high of the 30 four-hour bars before it" in short


def test_a_swing_short_with_a_level_ahead_says_it_takes_no_profit_there():
    book = mk_book("swing")
    warn = {"bias": "higher timeframes lean up (bias +0.20): no shorts"}
    d, pos, _ = enter(book, mk_swing(side="short", target=141.0, blockers=warn))
    note, info = explain_entry(d, pos, variant_config(PCFG, "swing"), PCFG)
    full = note.full
    assert ("The 4h bar closed below the lowest low of the 30 four-hour bars before it at 150.60: a 4h breakout "
            "short.") in full
    assert "3 ATR(4h) above the price at the decision (4h basis)" in full
    assert "Room to last week's high at 141.00: 0.7R (this book has no room rule)." in full
    assert ("Next level 141.00 (last week's high): this book takes no profit there, only the trailing stop ends "
            "the trade.") in full
    assert "exits follow the book's breakeven and trail rules" not in full
    assert "Warning this book ignores (base would refuse): higher timeframes lean up" in full
    assert info.ignored == ["bias"]


def mk_swing1h(symbol="SOL", side="long", price=150.0, stop_pct=0.04, *, target=None, blockers=None) -> Setup:
    """A 1h breakout as the swing1h kind builds it: one stop, on the 1h basis, 3 ATR(1h) from the price."""
    s = 1 if side == "long" else -1
    stop = round(price * (1 - s * stop_pct), 4)
    level = round(price * (1 - s * 0.004), 4)
    room = math.inf if target is None else abs(target - price) / abs(price - stop)
    return Setup(symbol=symbol, side=side, ts=float(T0), kind="swing1h",
                 trigger_id=f"{symbol}:{side}:swing1h:{level}",
                 score=31.0, entry=price, stop=stop, stops={"1h": stop}, target=target, room_r={"1h": room},
                 level=level, level_kind="donchian_1h", atr=price * 0.0018, coverage=1.0,
                 components=dict(COMPONENTS, setup=0.4), reasons=["1h closed above the 120-bar high 149.40"],
                 blockers=dict(blockers or {}),
                 features={"bias": 0.2 * s, "coverage": 1.0, "room_r": {"1h": room}, "regime": "range",
                           "spread_frac": 0.00002, "stop_pct": {"1h": stop_pct}, "level": level,
                           "level_kind": "donchian_1h", "target_kind": "prior_week_high" if target else None})


def test_a_swing1h_entry_reads_as_a_1h_breakout_held_by_a_far_trail():
    book = mk_book("swing1h")
    d, pos, _ = enter(book, mk_swing1h())
    note, info = explain_entry(d, pos, variant_config(PCFG, "swing1h"), PCFG)
    full, short = note.full, note.short
    assert "LONG SOL 1h breakout · swing1h · 4x" in full and "Why: 1h breakout long" in short
    assert ("The 1h bar closed above the highest high of the 120 one-hour bars before it at 149.40: a 1h breakout "
            "long.") in full
    assert "4.02% from the fill: 3 ATR(1h) below the price at the decision (1h basis)" in full
    assert "This book takes every 1h breakout: the score only ranks the coins that signal together." in full
    assert "cleared this book's minimum" not in full and "this book needs" not in full
    assert "No level stands ahead within the history checked (open sky)." in full and "room check" not in full
    assert ("Management: no breakeven, the stop trails 10 ATR(1h) behind the best price from 0.1R, no time "
            "limit.") in full
    assert "4x: chosen, the highest rung" in full and info.leverage == 4      # $400 x (4.02% + costs) fits $20
    assert "Margin $100.00, notional $400.00" in full
    assert "The 1h bar closed above the highest high of the 120 one-hour bars before it" in short
    assert "4h" not in full.replace("1d ▲ 4h ▲", "")            # nothing of the 4h kind leaks into its text


def test_a_swing1h_short_with_a_level_ahead_says_it_takes_no_profit_there():
    book = mk_book("swing1h")
    warn = {"bias": "higher timeframes lean up (bias +0.20): no shorts"}
    d, pos, _ = enter(book, mk_swing1h(side="short", target=141.0, blockers=warn))
    note, info = explain_entry(d, pos, variant_config(PCFG, "swing1h"), PCFG)
    full = note.full
    assert ("The 1h bar closed below the lowest low of the 120 one-hour bars before it at 150.60: a 1h breakout "
            "short.") in full
    assert "3 ATR(1h) above the price at the decision (1h basis)" in full
    assert "Room to last week's high at 141.00: 1.5R (this book has no room rule)." in full
    assert ("Next level 141.00 (last week's high): this book takes no profit there, only the trailing stop ends "
            "the trade.") in full
    assert info.ignored == ["bias"]


def test_a_retuned_swing1h_stop_and_window_are_named_as_set():
    pcfg = perps_section_config({"strategy": {"swing1h_lookback": 168, "swing1h_stop_atr": 4.0}})
    book = mk_book("swing1h", pcfg)
    d, pos, _ = enter(book, mk_swing1h())
    full = explain_entry(d, pos, variant_config(pcfg, "swing1h"), pcfg)[0].full
    assert "the highest high of the 168 one-hour bars before it" in full
    assert "4 ATR(1h) below the price at the decision (1h basis)" in full


def test_the_management_line_of_the_other_books_is_unchanged():
    book = mk_book()
    d, pos, _ = enter(book, mk_setup(), 98624.0)
    note, _ = explain_entry(d, pos, variant_config(PCFG, "base"), PCFG)
    assert "Management: breakeven at 1.5R, trail from 1R, max hold 4 h (or 12 h once proven)." in note.full
    assert "exits follow the book's breakeven and trail rules" in note.full


# --------------------------------------------------------------------------------------------- #
# exits

def _journal(books, pcfg=PCFG):
    notes: list = []
    return Journal(pcfg, books, emit=notes.append), notes


def _closed_note(journal, book, trades):
    out = [journal.on_entry((book.name, t.symbol, "closed", t)) for t in trades]
    assert out
    return out[-1]


def _common_exit_checks(note, reason_words: str):
    assert note.kind == "exit" and reason_words in note.full and reason_words in note.short
    assert "$" in note.short and "R" in note.short and "Lesson:" in note.short
    assert "**What this teaches**" in note.full and GLOSS_R in note.full
    assert note.data["teaches"]


def test_a_fast_stop_on_a_breakout_in_a_range_names_the_regime_and_the_ignored_warning():
    warn = {"regime": "ranging (ADX 15): breakouts need a trend"}
    book = mk_book("loose")
    j, _ = _journal([book])
    d, pos, _ = enter(book, mk_setup(regime="range", blockers=warn), journal=j)
    t = int(T0 // 60 * 60) + 540
    trades = book.on_bar_1m("BTC", bar(t, pos.entry, pos.entry + 10, pos.stop - 50, pos.stop - 20), XIN)
    assert trades and trades[0].reason == "stop_initial"
    note = _closed_note(j, book, trades)
    _common_exit_checks(note, "the first protective stop was hit")
    assert "Breakouts against a ranging regime failed here (stopped after 10 min)." in note.full
    assert "It lost after a warning this book ignores and base refuses: ranging (ADX 15)" in note.full
    assert TEACH_CAVEAT in note.full and "-1.0" in note.short
    assert "of slippage on this size" in note.full and "Stop path**: " in note.full


def test_a_trailed_winner_says_how_much_the_trail_gave_back():
    book = mk_book()
    j, _ = _journal([book])
    d, pos, _ = enter(book, mk_setup(), 98624.0, journal=j)
    e, prev, out = pos.entry, 98624.0, []
    for i in range(1, 121):
        t = T0 // 60 * 60 + 60 * i
        c = e + 1350 * (i / 80) + 60 * math.sin(i / 3) if i <= 80 else e + 1350 - 22 * (i - 80)
        xin = ExitInputs(atr={"5m": 90.0, "15m": 180.0, "1h": 400.0},
                         swing_low_15m=round(e + max(0.0, c - e - 400), 1) if c - e > 600 else None, trend_1h=1)
        out = book.on_bar_1m("BTC", bar(t, round(prev, 1), round(max(prev, c) + 25, 1), round(min(prev, c) - 25, 1),
                                        round(c, 1)), xin)
        prev = c
        if out:
            break
    assert out and out[0].reason == "stop_trail"
    note = _closed_note(j, book, out)
    _common_exit_checks(note, "the trailing stop was hit")
    assert "The trail let back 1.46R of a +2.49R peak" in note.full
    assert "This book trails 3 ATR(15m) behind the best price" in note.full
    assert "(initial) → trail x" in note.short and "breakeven reached, trail active" in note.full
    assert note.data["r"] == pytest.approx(1.03, abs=0.01)


def test_a_breakeven_stop_says_breakeven_did_its_job():
    book = mk_book()
    j, _ = _journal([book])
    d, pos, _ = enter(book, mk_setup(), journal=j)
    e, r = pos.entry, pos.r_dist
    t = T0 // 60 * 60 + 60
    up = e + 1.7 * r
    # an ATR(15m) of half an R keeps the chandelier trail (3 ATR) behind the breakeven stop
    book.on_bar_1m("BTC", bar(t, e, up, e - 5, up - 5), ExitInputs(atr={"5m": 90.0, "15m": 0.5 * r, "1h": 400.0},
                                                                   swing_low_15m=e + 30, trend_1h=1))
    p = book.broker.positions["BTC"]
    assert p.breakeven_done and p.stop_reason == "stop_breakeven", (p.stop, p.stop_reason)
    out = book.on_bar_1m("BTC", bar(t + 60, up - 5, up, p.stop - 40, p.stop - 30), XIN)
    assert out and out[0].reason == "stop_breakeven"
    note = _closed_note(j, book, out)
    _common_exit_checks(note, "the breakeven stop (entry plus costs) was hit")
    assert "Breakeven did its job" in note.full


def test_a_target_a_time_exit_and_a_liquidation_each_explain_themselves():
    # take profit: a partial that closes everything is recorded take_profit
    book = mk_book()
    j, _ = _journal([book])
    d, pos, _ = enter(book, mk_setup(), journal=j)
    trade = book.broker.close("BTC", pos.entry * 1.015, T0 + 3600, "take_profit")
    note = _closed_note(j, book, [trade])
    _common_exit_checks(note, "the profit target filled in full")
    assert "The target was reached" in note.full and TEACH_CAVEAT in note.full

    # time: the position never proved itself, so it got the short hold
    book = mk_book()
    j, _ = _journal([book])
    d, pos, _ = enter(book, mk_setup(), journal=j)
    trade = book.broker.close("BTC", pos.entry * 0.999, T0 + 4 * 3600 + 60, "time")
    note = _closed_note(j, book, [trade])
    _common_exit_checks(note, "the time limit ran out")
    assert "The time limit (4 h) ran out" in note.full and "never proved itself" in note.full
    assert "held 4h01m" in note.full

    # liquidation: a bar that opens through the liquidation price
    book = mk_book()
    j, _ = _journal([book])
    d, pos, _ = enter(book, mk_setup(), journal=j)
    t = T0 // 60 * 60 + 120
    liq = pos.liq_price
    out = book.on_bar_1m("BTC", bar(t, liq * 0.99, liq * 0.995, liq * 0.98, liq * 0.985), XIN)
    assert out and out[0].reason == "liquidation"
    note = _closed_note(j, book, out)
    _common_exit_checks(note, "the price reached the liquidation price")
    assert "The price reached the liquidation price (3.80% away at 20x) before the stop (0.58% away)" in note.full
    assert "whole margin was lost" in note.full and "-$" in note.short


def test_risk_off_and_end_of_data_say_the_result_teaches_nothing_about_the_setup():
    for reason, words, teach in (
            ("risk_off", "a protection closed it", "this result says nothing about the setup"),
            ("end_of_data", "the backtest ended with it open", "treat it as unfinished")):
        book = mk_book()
        j, _ = _journal([book])
        d, pos, _ = enter(book, mk_setup(), journal=j)
        meta = {"gap_unreplayable": True} if reason == "risk_off" else None
        trades = book.close("BTC", pos.entry * 0.997, T0 + 1800, reason, meta=meta)
        note = _closed_note(j, book, trades)
        _common_exit_checks(note, words)
        assert teach in note.full and TEACH_CAVEAT not in note.full
        assert "$" in note.full and "R" in note.full


def test_a_gap_through_the_stop_says_the_stop_did_not_cap_the_loss():
    book = mk_book()
    j, _ = _journal([book])
    d, pos, _ = enter(book, mk_setup(), journal=j)
    t = T0 // 60 * 60 + 60
    out = book.on_bar_1m("BTC", bar(t, pos.stop * 0.985, pos.stop * 0.99, pos.stop * 0.98, pos.stop * 0.985), XIN)
    assert out and out[0].reason == "stop_initial" and out[0].r_multiple < -1.3
    note = _closed_note(j, book, out)
    assert "The price jumped through the stop" in note.full and "The idea was wrong quickly" in note.full


def test_a_partial_then_the_final_close_use_the_combined_row():
    pcfg = perps_section_config({"risk": {"leverage_ladder": [25, 20, 10, 5]}})
    book = mk_book("scale", pcfg)
    j, _ = _journal([book], pcfg)
    d, pos, _ = enter(book, mk_setup(), journal=j)
    piece = book.broker.close("BTC", pos.entry * 1.01, T0 + 600, "partial", 0.5)
    pnote = j.on_entry(("scale", "BTC", "closed", piece))
    assert pnote.kind == "partial" and "stays open with the stop at" in pnote.short and "scale" in pnote.full
    last = book.broker.close("BTC", pos.entry * 1.002, T0 + 1200, "time")
    note = j.on_entry(("scale", "BTC", "closed", last))
    combined = book.broker.recent_positions(1)[0]
    assert note.data["net"] == pytest.approx(combined.net) and note.data["net"] != pytest.approx(last.net)
    assert "2 pieces" in note.full and "partial taken" in note.full


# --------------------------------------------------------------------------------------------- #
# skips, waiting orders and roll-ups

def _skip(book, setup, code, reason, ts=None):
    return book.note_skip(setup.symbol, ts if ts is not None else setup.ts, code, reason, setup)


def test_a_setup_skipped_by_several_books_is_one_line_with_codes_meanings_and_values():
    books = [mk_book("base"), mk_book("score70"), mk_book("score80")]
    j, notes = _journal(books)
    st = mk_setup(score=64.2)
    for b, code, why in ((books[0], "regime", "ranging (ADX 15): breakouts need a trend"),
                         (books[1], "score", "score 64.2 is below 70"), (books[2], "score", "score 64.2 is below 80")):
        j.on_entry((b.name, "BTC", "decision", _skip(b, st, code, why)))
    j.tick(T0 + 1)
    lines = [n for n in notes if n.kind == "skips"]
    assert len(lines) == 1
    line = lines[0].full
    assert "SKIP BTC long breakout score 64.2" in line and "09:35 PST" in line
    assert "score x2 [score70, score80]: the setup scored below this book's minimum (score 64.2 is below 70)" in line
    assert "regime x1 [base]: the market regime does not suit this kind of setup (ranging (ADX 15)" in line
    assert lines[0].data["books"]["score80"]["code"] == "score"


def test_bookkeeping_skips_are_counted_never_listed_and_a_repeat_within_the_hour_is_counted():
    books = [mk_book("base")]
    j, notes = _journal(books)
    st = mk_setup()
    j.on_entry(("base", "BTC", "decision", _skip(books[0], st, "used", "already traded this level at 09:30")))
    j.on_entry(("base", "BTC", "decision", _skip(books[0], st, "replayed", "decision bar too old: no entries")))
    j.tick(T0 + 1)
    assert [n for n in notes if n.kind == "skips"] == []
    j.on_entry(("base", "BTC", "decision", _skip(books[0], st, "event", "CPI window now")))
    j.tick(T0 + 2)
    j.on_entry(("base", "BTC", "decision", _skip(books[0], st, "event", "CPI window now", ts=T0 + 300)))
    j.tick(T0 + 302)
    assert len([n for n in notes if n.kind == "skips"]) == 1            # the second is a repeat
    j.tick(T0 + 3600)                                                    # the hour ended: its roll-up
    roll = [n for n in notes if n.kind == "rollup"]
    assert len(roll) == 1
    assert "SKIPS this hour, all books: event 2, replayed 1, used 1 (+1 repeated setups not listed)" in roll[0].full
    assert "09:00 PST–10:00 PST" in roll[0].full and roll[0].data["books"]["base"]["event"] == 2


def test_waiting_orders_that_expire_or_are_cancelled_say_why():
    books = [mk_book("base"), mk_book("retest")]
    j, notes = _journal(books)
    st = mk_setup()
    for b in books:
        assert b.consider(st, snap(st), st.ts) is None
    queued_skip = _skip(mk_book("score80"), st, "score", "score 72.4 is below 80")
    j.on_entry(("score80", "BTC", "decision", queued_skip))
    j.tick(T0 + 1)
    skip_line = [n for n in notes if n.kind == "skips"][0].full
    assert "queued an entry: base, retest" in skip_line
    for d in books[0].expire_pending(T0 + 60):                          # the market entry lapses after 60 s
        j.on_entry(("base", "BTC", "decision", d))
    for d in books[1].cancel_entries(T0 + 600):                         # an event window opens on the retest
        j.on_entry(("retest", "BTC", "decision", d))
    ends = [n for n in notes if n.kind == "order"]
    assert len(ends) == 2
    assert "ORDER ENDED BTC long breakout · base: the market entry ended (expired)" in ends[0].full
    assert "no trade within 60 s" in ends[0].full and "after 1 min" in ends[0].full
    assert "the retest limit ended (event)" in ends[1].full and "event window opened: entry cancelled" in ends[1].full
    assert "after 10 min" in ends[1].full and "The level is free again" in ends[1].full
    assert len([n for n in notes if n.kind == "skips"]) == 1     # the two ends were never read as skips


def test_explain_rollup_and_order_end_work_alone():
    note = explain_rollup(T0 // 3600 * 3600, T0 // 3600 * 3600 + 3600, {("base", "score"): 3, ("loose", "score"): 1,
                                                                         ("loose", "room"): 2}, "America/Los_Angeles")
    assert "all books: score 4, room 2 · base: score 3 · loose: room 2, score 1" in note.full
    d = Decision(ts=float(T0), symbol="ETH", variant="base", action="skip", side="short", kind="pullback",
                 code="moved", reason="price moved away")
    end = explain_order_end(d, "America/Los_Angeles", created_at=T0 - 4, retest=False)
    assert "the market entry ended (moved)" in end.full and "Re-planned at the fill price" in end.full


# --------------------------------------------------------------------------------------------- #
# Telegram

def test_the_trade_alert_carries_the_short_explanation_escaped_and_under_4096():
    book = mk_book()
    j, _ = _journal([book])
    d, pos, notes = enter(book, mk_setup(), journal=j)
    text = alerts.trade_alert("open", "base", pos, explain=notes[0].short)
    head, rest = text.split("\n", 1)
    assert head == alerts.trade_alert("open", "base", pos)
    assert rest.startswith("Why: breakout long, score 72.4") and "25x would risk" in rest
    long = ("<b>x</b> & " * 3000) + "\n" + "tail"
    big = alerts.trade_alert("open", "base", pos, explain=long)
    assert len(big) <= alerts.TG_MAX_TEXT and "<b>" not in big and "&lt;b&gt;" in big and big.endswith("\u2026")
    assert alerts.trade_alert("open", "base", pos, explain=None) == head
    assert len(telegram_cut("y" * 5000)) <= 1500


def test_alerts_explain_is_a_validated_setting_off_by_default():
    assert PERPS_DEFAULTS["alerts"]["explain"] is False and PCFG["alerts"]["explain"] is False
    assert perps_section_config({"alerts": {"explain": False}})["alerts"]["explain"] is False
    with pytest.raises(ValueError, match="alerts.explain must be true or false"):
        perps_section_config({"alerts": {"explain": "yes"}})


# --------------------------------------------------------------------------------------------- #
# the day files: retention, size guard, reading back

def _note(kind, ts, text, book="base"):
    from ctmc.perps.explain import Note
    return Note(kind, float(ts), book, "BTC", text, text, {"ts": float(ts), "text": text})


def test_the_writer_appends_md_and_jsonl_per_local_day_newest_at_the_bottom(tmp_path):
    folder = tmp_path / JOURNAL_DIR
    w = JournalWriter(folder, "America/Los_Angeles")
    late = utc(2026, 12, 17, 2, 0)                     # 18:00 PST on Dec 16: the Pacific day
    w.add(_note("entry", T0, "### first block\n\n- detail\n\n"))
    w.add(_note("skips", late, "- a skip line"))
    assert not folder.exists()                         # nothing written before the flush
    assert w.flush(late) == 2
    md = (folder / "2026-12-16.md").read_text()
    assert md.startswith("# Perps paper journal · 2026-12-16 (America/Los_Angeles)") and GLOSS_R in md
    assert md.index("### first block") < md.index("- a skip line")
    rows = [json.loads(x) for x in (folder / "2026-12-16.jsonl").read_text().splitlines()]
    assert [r["type"] for r in rows] == ["entry", "skips"]
    w.add(_note("exit", late + 60, "### later"))
    w.flush(late + 60)
    assert (folder / "2026-12-16.md").read_text().rstrip().endswith("### later")
    assert day_file(late, "America/Los_Angeles") == "2026-12-16" and day_file(late, "UTC") == "2026-12-17"


def test_old_day_files_are_pruned_once_a_day_and_other_files_are_left_alone(tmp_path):
    folder = tmp_path / JOURNAL_DIR
    folder.mkdir()
    for name in ("2026-09-01.md", "2026-09-01.jsonl", "2026-09-17.md", "2026-09-18.md", "notes.txt"):
        (folder / name).write_text("x")
    w = JournalWriter(folder, "UTC", keep_days=90)
    w.add(_note("entry", utc(2026, 12, 17, 12), "### today"))
    w.flush(utc(2026, 12, 17, 12))
    names = sorted(p.name for p in folder.iterdir())  # 90 days before Dec 17 is Sep 18: older files go
    assert names == ["2026-09-18.md", "2026-12-17.jsonl", "2026-12-17.md", "notes.txt"]
    (folder / "2026-09-17.jsonl").write_text("x")
    w.flush(utc(2026, 12, 17, 13))                     # the same day: no second prune
    assert (folder / "2026-09-17.jsonl").exists()
    w.flush(utc(2026, 12, 18, 0, 1))                   # a new day prunes again
    assert not (folder / "2026-09-17.jsonl").exists() and not (folder / "2026-09-18.md").exists()
    assert (folder / "notes.txt").exists() and (folder / "2026-12-17.md").exists()


def test_the_size_guard_stops_skip_lines_first_then_everything(tmp_path):
    folder = tmp_path / JOURNAL_DIR
    w = JournalWriter(folder, "UTC", max_bytes=2000, hard_bytes=4000)
    for i in range(40):
        w.add(_note("skips", T0 + i, "- skip " + "s" * 80))
    w.add(_note("entry", T0 + 50, "### entry kept " + "e" * 200 + "\n\n"))
    for i in range(40):
        w.add(_note("exit", T0 + 60 + i, "### exit " + "x" * 200 + "\n\n"))
    w.flush(T0 + 200)
    md = (folder / f"{day_file(T0, 'UTC')}.md").read_text()
    assert md.count("reached 0 MB") == 1 or md.count("skip lines, waiting-order lines and roll-ups stop") == 1
    assert "### entry kept" in md and md.count("- skip ") < 40
    assert len(md.encode()) < 4000 + 400 and w.dropped > 0


def test_a_write_that_fails_is_logged_and_never_raised(tmp_path):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    w = JournalWriter(blocker / JOURNAL_DIR, "UTC")
    w.add(_note("entry", T0, "### x"))
    assert w.flush(T0) == 0 and w.dropped == 1


def test_read_journal_filters_one_book_and_counts_days(tmp_path):
    folder = tmp_path / JOURNAL_DIR
    w = JournalWriter(folder, "UTC")
    w.add(_note("entry", T0, "### Wed Dec 16 17:35 UTC · ENTRY LONG BTC breakout · base · 20x\n\n- base detail\n\n"))
    w.add(_note("entry", T0 + 1, "### Wed Dec 16 17:35 UTC · ENTRY LONG BTC breakout · loose · 20x\n\n- loose detail\n\n",
                book="loose"))
    w.add(_note("skips", T0 + 2, "- 17:40 UTC · SKIP ETH long pullback · score x1 [score70]: low"))
    w.add(_note("skips", T0 + 3, "- 17:45 UTC · SKIP SOL long pullback · regime x1 [loose]: no trend"))
    w.flush(T0 + 10)
    everything = read_journal(folder, T0 + 10, "UTC", 1)
    assert any("ENTRY LONG BTC breakout · base" in x for x in everything) and len(everything) > 6
    loose = read_journal(folder, T0 + 10, "UTC", 1, book="loose")
    text = "\n".join(loose)
    assert "· loose ·" in text and "- loose detail" in text and "[loose]" in text
    assert "base detail" not in text and "[score70]" not in text
    assert read_journal(folder, T0 + 3 * 86400, "UTC", 1) == []          # three days later, one day asked
    assert read_journal(folder, T0 + 3 * 86400, "UTC", 4) == everything


# --------------------------------------------------------------------------------------------- #
# the engine writes the journal and the alert carries the explanation

NOW = utc(2026, 12, 16, 0, 40)
TELEGRAM = {"TELEGRAM_BOT_TOKEN": "123:fake", "TELEGRAM_OWNER_ID": "42", "TELEGRAM_CHAT_ID": "42"}


def _px(t: float) -> float:
    return round(90000.0 * math.exp(0.004 * math.sin(t / 5400.0) + 0.002 * math.sin(t / 1300.0)), 1)


def _hbar(tf: str, t: int, src: str) -> Bar:
    step = TF_SECONDS[tf]
    o, c, mid = _px(t), _px(t + step), _px(t + step / 2)
    return Bar(t, o, round(max(o, c, mid) * 1.0004, 1), round(min(o, c, mid) * 0.9996, 1), c, step / 60 * 4.0,
               step / 60 * 2.0, step // 60 * 8, True, src)


class Clock:
    def __init__(self, t: float = NOW) -> None:
        self.t = float(t)

    def __call__(self) -> float:
        return self.t


class FakeHub:
    """The parts of the FeedHub the engine reads, with made-up bars."""

    def __init__(self, clock: Clock) -> None:
        self.clock, self.sink, self.venue = clock, None, None

    def bind(self, sink) -> None:
        self.sink = sink

    async def choose_venue(self):
        self.venue = "binance"
        return "binance"

    async def backfill(self, symbol, tf, start, end):
        step = TF_SECONDS[tf]
        t = int(math.ceil(start / step) * step)
        out = []
        while t < end and t + step <= self.clock():
            out.append(_hbar(tf, t, "binance"))
            t += step
        return out

    async def funding_history(self, symbol, start, end):
        return []

    def rest_reach_s(self, venue):
        return 30 * 86400.0

    async def run(self, symbols):
        while True:
            await asyncio.sleep(3600)

    def status(self):
        return [FeedStatus("binance", "trades", True, self.clock(), "streaming", symbol="BTC")]

    def liq_sources(self):
        return {}

    def blocked(self):
        return {}


async def _no_sleep(_s):
    await asyncio.sleep(0)


def _engine(tmp_path, *, explain=True, notify=None, books=("base", "loose")):
    clock = Clock()
    variants = {name: False for name in PERPS_DEFAULTS["variants"] if name not in books}
    pcfg = perps_section_config({"symbols": ["BTC"], "variants": variants, "alerts": {"explain": explain},
                                 "risk": {"leverage_ladder": [25, 20, 10, 5]}})
    store = PerpsStore(tmp_path / "perps.sqlite")
    eng = PerpsEngine(pcfg, store, FakeHub(clock), clock=clock, notify=notify, env=dict(TELEGRAM), sleep=_no_sleep)
    asyncio.run(eng.start(clock()))
    return eng, clock, store


def _drain(eng, clock):
    async def go():
        await eng.step(clock())
        for _ in range(200):
            await asyncio.sleep(0.005)
            if not eng._alerts and (eng._alert_task is None or eng._alert_task.done()):
                break
    asyncio.run(go())


def test_the_engine_writes_the_day_files_and_the_alerts_carry_the_why(tmp_path):
    sent: list[str] = []
    eng, clock, store = _engine(tmp_path, notify=lambda text: sent.append(text) or True)
    b = eng.books[0]
    t = clock()
    price = _px(t)
    st = mk_setup(price=price, ts=t)
    assert b.consider(st, snap(st), t) is None
    clock.t = t + 1
    eng.on_trade("BTC", Trade(t + 1, price, 0.01, "long", "binance"), t + 1)
    assert "BTC" in b.broker.positions
    _drain(eng, clock)
    opens = [s for s in sent if "LONG BTC" in s]
    assert len(opens) == 1 and "\nWhy: breakout long, score 72.4" in opens[0] and "\nSize: stop" in opens[0]
    stop = b.broker.positions["BTC"].stop
    clock.t = t + 30
    eng.on_trade("BTC", Trade(t + 30, round(stop * 0.99, 1), 0.01, "short", "binance"), t + 30)
    _drain(eng, clock)
    closes = [s for s in sent if "CLOSED BTC" in s or "\u274c" in s]
    assert closes and "\nWhy it closed: the first protective stop was hit" in closes[-1]
    folder = tmp_path / JOURNAL_DIR
    md = (folder / f"{day_file(t, eng.pcfg['timezone'])}.md").read_text()
    assert "ENTRY LONG BTC breakout · base" in md and "EXIT BTC long · base" in md
    assert "**What this teaches**" in md and "25x: skipped" in md
    rows = [json.loads(x) for x in (folder / f"{day_file(t, eng.pcfg['timezone'])}.jsonl").read_text().splitlines()]
    assert {"entry", "exit"} <= {r["type"] for r in rows}
    entry = next(r for r in rows if r["type"] == "entry")
    assert entry["book"] == "base" and entry["leverage"] in (20, 25, 10, 5) and entry["liq_pct"] > 0
    asyncio.run(eng.shutdown())


def test_with_alerts_explain_off_the_alert_is_the_bare_line_and_the_journal_still_writes(tmp_path):
    sent: list[str] = []
    eng, clock, store = _engine(tmp_path, explain=False, notify=lambda text: sent.append(text) or True)
    b = eng.books[0]
    t = clock()
    st = mk_setup(price=_px(t), ts=t)
    assert b.consider(st, snap(st), t) is None
    clock.t = t + 1
    eng.on_trade("BTC", Trade(t + 1, _px(t), 0.01, "long", "binance"), t + 1)
    _drain(eng, clock)
    pos = b.broker.positions["BTC"]
    assert [s for s in sent if "LONG BTC" in s] == [alerts.trade_alert("open", "base", pos)]
    assert "ENTRY LONG BTC" in (tmp_path / JOURNAL_DIR / f"{day_file(t, eng.pcfg['timezone'])}.md").read_text()
    asyncio.run(eng.shutdown())


def test_a_journal_failure_never_stops_the_engine(tmp_path, monkeypatch):
    eng, clock, store = _engine(tmp_path, notify=lambda text: True)

    def boom(*a, **k):
        raise RuntimeError("journal broke")

    monkeypatch.setattr(eng.journal, "on_entry", boom)
    monkeypatch.setattr(eng.journal, "tick", boom)
    b = eng.books[0]
    t = clock()
    st = mk_setup(price=_px(t), ts=t)
    assert b.consider(st, snap(st), t) is None
    clock.t = t + 1
    eng.on_trade("BTC", Trade(t + 1, _px(t), 0.01, "long", "binance"), t + 1)
    asyncio.run(eng.step(clock()))
    assert "BTC" in b.broker.positions and eng.health(clock())["errors_1h"] >= 1
    asyncio.run(eng.shutdown())


# --------------------------------------------------------------------------------------------- #
# the backtester streams journal.md and its results do not change

BT_PCFG = perps_section_config({})
BT_SYMS = ("BTC",)
DAY0 = utc(2025, 3, 5)
START, END = DAY0 + 23 * 3600, DAY0 + 25 * 3600
WARMUP = 3


def _bprice(t: float) -> float:
    x = t / 60.0
    return 80000.0 * (1.0 + 0.03 * math.sin(x / 2900.0) + 0.004 * math.sin(x / 37.0) + 0.0012 * math.sin(x / 5.3))


def _bbar(t: int, step: int) -> Bar:
    pts = [_bprice(t + step * i / 4.0) for i in range(5)]
    v = round(step / 60.0 * (20.0 + 8.0 * math.sin(t / 3600.0)), 4)
    return Bar(t, round(pts[0], 2), round(max(pts) * 1.0004, 2), round(min(pts) * 0.9996, 2), round(pts[-1], 2), v,
               round(v * 0.5, 4), int(step / 60) * 7, True, "binance")


def _zip(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(path.name[:-4] + ".csv", "\n".join(lines) + "\n")
    path.with_name(path.name + ".sha256ok").write_text(hashlib.sha256(path.read_bytes()).hexdigest() + "\n")


def _period(rel: str) -> tuple[int, int]:
    parts = rel.rsplit("/", 1)[-1][:-4].split("-")
    if len(parts[-1]) == 2 and len(parts[-2]) == 4:
        y, m = int(parts[-2]), int(parts[-1])
        return (int(datetime(y, m, 1, tzinfo=timezone.utc).timestamp()),
                int(datetime(y + (m == 12), m % 12 + 1, 1, tzinfo=timezone.utc).timestamp()))
    first = int(datetime(int(parts[-3]), int(parts[-2]), int(parts[-1]), tzinfo=timezone.utc).timestamp())
    return first, first + 86400


def _history(root: Path) -> None:
    first = datetime.fromtimestamp(START, tz=timezone.utc).date()
    last = datetime.fromtimestamp(END - 1, tz=timezone.utc).date()
    for _, rel in history.backtest_files("BTC", first, last, WARMUP):
        lo, hi = _period(rel)
        kind = rel.split("/")[1]
        if kind == "klines":
            step = TF_SECONDS[rel.split("/")[3]]
            lines = []
            for t in range(lo, hi, step):
                b = _bbar(t, step)
                lines.append(f"{b.t * 1000},{b.o},{b.h},{b.l},{b.c},{b.v},{(b.t + step) * 1000 - 1},"
                             f"{round(b.v * b.c, 2)},{b.n},{b.buy_v},{round(b.buy_v * b.c, 2)},0")
        elif kind == "metrics":
            lines = ["create_time,symbol,sum_open_interest,sum_open_interest_value"]
            for t in range(lo, hi, 300):
                stamp = datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                lines.append(f"{stamp},{history.pair('BTC')},1000.000,80000000.00")
        else:
            lines = ["calc_time,funding_interval_hours,last_funding_rate"]
            lines += [f"{t * 1000 + 3},8,0.0001" for t in range(lo, hi, 8 * 3600)]
        _zip(root / rel, lines)


class Scripted:
    """One long pullback with no blockers at the first decision of the replay, so every book takes it."""

    def __init__(self, strategy_cfg, risk_cfg, costs, decision_tf="5m", *, tz=None) -> None:
        pass

    def evaluate(self, snap, bars):
        if int(snap.ts) != START + 300 or snap.price is None:
            return []
        px = snap.price
        stop = px * 0.99
        return [Setup(symbol=snap.symbol, side="long", ts=float(snap.ts), kind="pullback",
                      trigger_id=f"{snap.symbol}:long:pullback:{round(px, 2)}", score=90.0, entry=px, stop=stop,
                      stops={"15m": stop, "5m": stop}, target=None, room_r={"15m": math.inf, "5m": math.inf},
                      level=round(px, 2), level_kind="pullback", atr=px * 0.004, coverage=1.0,
                      components=dict.fromkeys(COMPONENTS, 1.0), reasons=["scripted"], blockers={},
                      features={"stop_pct": {"15m": 0.01, "5m": 0.01}, "regime": "trend", "bias": 0.9})]


def test_the_backtest_journal_streams_to_journal_md_and_changes_no_result(tmp_path, monkeypatch):
    _history(tmp_path / "hist")
    monkeypatch.setattr(backtest, "Strategy", Scripted)
    data = load_data(tmp_path / "hist", BT_SYMS, START, END, WARMUP)
    plain = Backtester(BT_PCFG, data, books=["base", "loose"]).run()
    data = load_data(tmp_path / "hist", BT_SYMS, START, END, WARMUP)
    told = Backtester(BT_PCFG, data, books=["base", "loose"], journal=True).run()
    assert plain.journal is None and told.journal is not None
    assert told.trades == plain.trades and told.skips == plain.skips and told.summary == plain.summary
    assert sum(len(v) for v in told.trades.values()) >= 2
    paths = write_report(told, tmp_path / "out")
    assert [p.name for p in paths][-1] == "journal.md"
    md = (tmp_path / "out" / "journal.md").read_text()
    assert md.startswith("# Perps backtest journal 2025-03-05 23:00 UTC to 2025-03-06 01:00 UTC · paper only")
    assert "ENTRY LONG BTC pullback · base" in md and "ENTRY LONG BTC pullback · loose" in md
    assert "EXIT BTC long · base" in md and "**What this teaches**" in md
    assert "## Skips over the whole run, by code" in md
    assert not [p for p in (tmp_path / "out").iterdir() if p.name.endswith(".part")]
    assert [p.name for p in write_report(plain, tmp_path / "plain")] == ["summary.json", "report.md", "equity.png"]


def test_the_stream_writer_caps_skip_lines_and_then_everything():
    fh = io.StringIO()
    w = StreamWriter(fh, title="t", max_bytes=1000, hard_bytes=2000)
    for i in range(50):
        w.add(_note("skips", T0 + i, "- skip " + "s" * 60))
    w.add(_note("entry", T0, "### kept\n\n"))
    for i in range(50):
        w.add(_note("exit", T0, "### exit " + "x" * 100))
    text = fh.getvalue()
    assert "### kept" in text and text.count("stop here; entries and exits go on") == 1
    assert w.size < 2000 + 200 and w.dropped > 0


# --------------------------------------------------------------------------------------------- #
# perps journal

def test_perps_journal_prints_the_recent_days_and_one_book(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_load_dotenv", lambda *a, **k: None)
    cfg = tmp_path / "config.yaml"
    cfg.write_text("perps: {}\n")
    data = tmp_path / "data"
    assert cli.main(["--config", str(cfg), "journal", "--data-dir", str(data)]) == 1
    assert "No journal yet" in capsys.readouterr().out
    now = time.time()
    w = JournalWriter(data / JOURNAL_DIR, PCFG["timezone"])
    w.add(_note("entry", now, "### Today · ENTRY LONG BTC breakout · base · 20x\n\n- why base\n\n"))
    w.add(_note("entry", now, "### Today · ENTRY LONG ETH breakout · loose · 20x\n\n- why loose\n\n", book="loose"))
    w.flush(now)
    assert cli.main(["--config", str(cfg), "journal", "--data-dir", str(data), "--days", "2"]) == 0
    out = capsys.readouterr().out
    assert "ENTRY LONG BTC breakout · base" in out and "ENTRY LONG ETH breakout · loose" in out and GLOSS_R in out
    assert cli.main(["--config", str(cfg), "journal", "--data-dir", str(data), "--book", "loose"]) == 0
    out = capsys.readouterr().out
    assert "why loose" in out and "why base" not in out
    assert cli.main(["--config", str(cfg), "journal", "--data-dir", str(data), "--book", "nope"]) == 2
    assert "unknown book" in capsys.readouterr().out
    assert cli.build_parser().parse_args(["journal"]).days == 1.0


# --------------------------------------------------------------------------------------------- #
# the golden example: a realistic entry and its exit, word for word

GOLDEN_ENTRY_SHORT = (
    'Why: breakout long, score 72.4 (trend 24.6/30, setup 20.0/25, flow 12.9/15, participation 7.8/10, positioning 7.0/10, context 10.0/10).\n'
    "The 5m bar closed above yesterday's high at 98,450 on a rising bar: a breakout long.\n"
    'Size: stop 98,068 (0.58% away), 20x (25x would risk $18.36, over the $15.00 cap, 20x chosen), margin $100.00, notional $2,000.00, risk $14.69 = 1R (costs $3.41).\n'
    'Liq 94,899 (3.80% away). Target 100,350 (3.0R).')
GOLDEN_ENTRY_FULL = (
    '### Wed Dec 16 09:35 PST · ENTRY LONG BTC breakout · base · 20x\n'
    '\n'
    "- **Signals**: score 72.4 (trend 24.6/30, setup 20.0/25, flow 12.9/15, participation 7.8/10, positioning 7.0/10, context 10.0/10); bias +0.82, regime trend, extension +0.90 ATR(1h) past the 24h VWAP in the trade's direction, volume z +1.40, taker buys 58% (15m), OI +1.20%/1h, funding +0.0040%/8h, spread 0.002%.\n"
    "- **Setup reasons**: Higher timeframes up: 1w ▲ 1d ▲ 4h ▲ 1h ▲ 15m ▲ (bias +0.82) · 5m closed above yesterday's high 98,450 on 1.7x volume · Buyers took 58% of taker volume over 15m, CVD agrees · Volume +1.4σ for a Wednesday 09:35 PT; 5m bar 1.7x the 20-bar average · OI +1.2% in 1h with price up: new longs · Funding +0.004%/8h: not crowded · Trending (ADX 27) · 3.1R of room to 100,350.\n"
    "- **Reasoning**: The 5m bar closed above yesterday's high at 98,450 on a rising bar: a breakout long. The higher timeframes lean up (bias +0.82; a long needs +0.40 or more), so the long goes with the trend. The market read as trending at the decision. The score 72.4 cleared this book's minimum of 60. Room to last week's high at 100,350: 3.0R (this book needs 2R). The portfolio checks passed at the fill: open positions, same-direction count, cluster risk, daily loss, cooldown and losing streak.\n"
    "- **Size**: Entry 98,645: a market order at the first trade after the decision, with modelled slippage; it filled 3 s after the decision. Stop 98,068, 0.58% from the fill: the tighter of half an ATR(15m) below the broken level and just below the latest 15m swing low (15m basis). The setup's own stop (0.56% from the decision price) already cleared the book's floor (never closer than 0.25% (min_stop_pct), 1 ATR(15m), 0.55% (where fees and slippage stay under 25% of the loss)). Liquidation 94,899, 3.80% away at 20x: the stop sits 15% of the way there (the rule allows at most 50%). Leverage 20x. 25x: skipped, the planned loss would be $18.36, over the $15.00 cap; 20x: chosen, the highest rung where the planned loss ($14.69) fits the $15.00 cap and the stop is 15% of the way to liquidation. Margin $100.00, notional $2,000.00 (0.0202748 BTC). Planned loss $14.69 if the stop fills = 1R here, fees ($1.99) and stop slippage included; modelled costs $3.41 (23% of R). Target 100,350 (last week's high): about $34.57 before costs if reached; exits follow the book's breakeven and trail rules. Management: breakeven at 1.5R, trail from 1R, max hold 4 h (or 12 h once proven).\n"
    '- R is the planned loss of the trade (fees and slippage included); -1R means the full planned loss.\n'
    '\n'
    '')
GOLDEN_EXIT_SHORT = (
    'Why it closed: the trailing stop was hit at 99,540 (filled 99,490, $1.01 of slippage on this size).\n'
    'In 98,645 → out 99,490 after 1h41m. Net +$15.13 = +1.03R (fees $2.01, funding $0.00).\n'
    'Best +2.49R, worst -0.08R. Path: stop 98,068 (initial) → trail x32, breakeven → 99,540.\n'
    "Lesson: The trail let back 1.46R of a +2.49R peak (the peak is on price, before costs). This book trails 3 ATR(15m) behind the best price, so a pullback that size ends the trade. One trade proves nothing; see the book's record after 100 trades.")
GOLDEN_EXIT_FULL = (
    '### Wed Dec 16 11:16 PST · EXIT BTC long · base · the trailing stop was hit · +$15.13 (+1.03R)\n'
    '\n'
    '- **What happened**: the trailing stop was hit at 99,540 (filled 99,490, $1.01 of slippage on this size). State before the exit: breakeven reached, trail active.\n'
    '- **Stop path**: 09:35 PST 98,068 (initial) → 10:12 PST 98,705 (trail) → … 12 more moves … → 10:30 PST 99,093 (breakeven) → … 15 more moves … → 10:53 PST 99,460 (trail) → 10:54 PST 99,492 (trail) → 10:55 PST 99,519 (trail) → 10:56 PST 99,540 (trail).\n'
    '- **Prices**: in 98,645, out 99,490, held 1h41m.\n'
    '- **Result**: +$15.13 = +1.03R after fees $2.01 and funding $0.00 (price move +$17.14; 1R = $14.69); outcome win.\n'
    '- **Excursion**: best +2.49R, worst -0.08R before the exit (on price, before costs).\n'
    "- **What this teaches**: The trail let back 1.46R of a +2.49R peak (the peak is on price, before costs). This book trails 3 ATR(15m) behind the best price, so a pullback that size ends the trade. One trade proves nothing; see the book's record after 100 trades.\n"
    '- R is the planned loss of the trade (fees and slippage included); -1R means the full planned loss.\n'
    '\n'
    '')


def _golden():
    book = mk_book()
    notes: list = []
    j = Journal(PCFG, [book], emit=notes.append)
    _d, pos, opened = enter(book, mk_setup(level=98450.0, target=100350.0), 98624.0, journal=j)
    e, prev, out = pos.entry, 98624.0, []
    for i in range(1, 121):
        t = T0 // 60 * 60 + 60 * i
        c = e + 1350 * (i / 80) + 60 * math.sin(i / 3) if i <= 80 else e + 1350 - 22 * (i - 80)
        xin = ExitInputs(atr={"5m": 90.0, "15m": 180.0, "1h": 400.0},
                         swing_low_15m=round(e + max(0.0, c - e - 400), 1) if c - e > 600 else None, trend_1h=1)
        out = book.on_bar_1m("BTC", bar(t, round(prev, 1), round(max(prev, c) + 25, 1), round(min(prev, c) - 25, 1),
                                        round(c, 1)), xin)
        prev = c
        if out:
            break
    closed = j.on_entry(("base", "BTC", "closed", out[0]))
    return opened[0], closed


def test_the_golden_example_reads_word_for_word():
    """A BTC breakout long on the base book (25/20/10/5 ladder, as config.yaml ships), filled 3 s after the
    decision, trailed for 1h41m and stopped out by the trail: the Telegram and file texts, word for word."""
    entry, exit_note = _golden()
    assert entry.short == GOLDEN_ENTRY_SHORT
    assert entry.full == GOLDEN_ENTRY_FULL
    assert exit_note.short == GOLDEN_EXIT_SHORT
    assert exit_note.full == GOLDEN_EXIT_FULL


def test_a_note_whose_data_is_not_strict_json_still_writes_a_jsonl_row(tmp_path):
    from ctmc.perps.explain import Note
    w = JournalWriter(tmp_path / JOURNAL_DIR, "UTC")
    w.add(Note("exit", float(T0), "base", "BTC", "short text", "### x\n\n", {"r": float("nan")}))
    assert w.flush(T0) == 1
    row = json.loads((tmp_path / JOURNAL_DIR / f"{day_file(T0, 'UTC')}.jsonl").read_text())
    assert row == {"type": "exit", "ts": float(T0), "book": "base", "symbol": "BTC", "short": "short text"}


def test_missing_values_print_n_a_and_never_raise():
    trade = ClosedTrade(id="x", variant="base", symbol="BTC", side="long", opened_at=float(T0), closed_at=float(T0 + 90),
                        entry=100.0, exit=99.0, qty=1.0, leverage=10.0, margin=10.0, gross=-1.0, fees=0.1,
                        funding=0.0, net=-1.1, r_multiple=None, reason="stop_initial")
    from ctmc.perps.explain import explain_exit
    note = explain_exit(trade, None, {"name": "base"}, {"timezone": "UTC"})
    assert "n/a" in note.full and "Stop path**: not recorded" in note.full and note.data["r"] is None
    assert "-$1.10" in note.short and TEACH_CAVEAT in note.full
