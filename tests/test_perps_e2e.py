"""End to end: the whole Phase 2 desk over one synthetic market (spec 6.6 to 6.11, 6.18, section 8).

One deterministic replay of BTC, ETH and SOL drives the real pipeline the way the backtest does (6.18),
through the shared timing module (timing.Sequencer in backtest mode, 6.11b): InputState and snapshot_inputs
-> build_snapshot -> Strategy.evaluate -> decide_all over every book in the default config (base and its 15
variants) plus a ShadowBook -> cancel_entries in every blackout minute -> fill_pending at the next 1m open ->
on_bar_1m exits -> closes -> stats.summarize. Two copies of the 16 books see exactly the same inputs, each
through its own Sequencer and BarStore: a "main" desk on a SQLite store that is restarted half way (new
Books on the same file, a new Sequencer) and a store-less "reference" desk that never stops, so any state a
restart loses shows up as a difference.

The market is a seeded random walk per coin (the seeds were picked once so that the setups below
happen; nothing is fitted to the code under test), and the event calendar is scripted around it:

  12:30 UTC  decisions start (Wednesday 10 December 2025, so New York is on standard time)
  13:15      SOL breakout passes most books: positions open into the fixed window; the retest book's
             limit at the broken level is never traded back through and is cancelled at 13:25, when the
             fixed window opens (it would have lapsed at 13:45)
  13:20-13:50 the calendar is unknown, so the fixed window 08:25-08:50 New York (13:25-13:50) applies:
             ETH and BTC setups that the loose book would take are blocked, open positions are left alone;
             the BTC reclaim first seen at 13:50 keeps its level free and the loose book takes it at 13:55
  13:51      the live calendar is back with CPI at 14:30 (window 14:00-15:00): flat_events flattens
  14:00-15:00 the real CPI window: entries blocked
  15:15-15:20 no event state at all: entries fail closed
  15:35      ETH short breakout passes most books (20x and 10x positions); the retest book's limit fills
             at 15:45 as maker, its stop widened to the floor measured from the better fill
  15:46      restart: new Books on the same store file
  15:50      ETH gaps 6% up through every short's stop and through the 20x liquidation prices
  16:00      funding settles on the SOL longs still open (and is replayed)
"""
from __future__ import annotations

import bisect
import copy
import dataclasses
import math
import random
from collections import Counter, defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from ctmc.perps.bars import BarStore, resample, tf_end
from ctmc.perps.book import Book, ShadowBook, decide_all
from ctmc.perps.config import perps_section_config, variant_config
from ctmc.perps.events import REAL_SOURCES, EventCalendar
from ctmc.perps.features import InputState, exit_inputs
from ctmc.perps.indicators import VolumeBaseline, atr, rolling_volume
from ctmc.perps.models import (SAFETY_BLOCKERS, STOP_REASONS, SWING_TFS, TF_SECONDS, Bar, MarketCtx, Plan,
                               Reject, sign)
from ctmc.perps.risk import plan_trade, stop_floor, widen_stop
from ctmc.perps.signals import Strategy, passes_variant
from ctmc.perps.stats import summarize
from ctmc.perps.store import PerpsStore
from ctmc.perps.timing import Sequencer

PCFG = perps_section_config({"symbols": ["BTC", "ETH", "SOL"]})   # the synthetic tape is these three
SYMBOLS = tuple(PCFG["symbols"])
BOOKS = tuple(PCFG["variants"])
VENUE = "binance"
TICK = PCFG["strategy"]["tick"]
H, M = 3600, 60


def _utc(y: int, mo: int, d: int, h: int = 0, mi: int = 0) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp())


def _at(h: int, mi: int = 0) -> int:
    return _utc(2025, 12, 10, h, mi)


U = _utc(2025, 12, 9)              # the 1m tape starts here; the seeded history ends here
S = _at(12, 30)                    # decisions start
E = _at(16, 15)                    # the replay ends (exclusive)
FIXED = (_at(13, 20), _at(13, 50))     # the calendar is unknown: the fixed windows apply
WINDOW = (_at(13, 25), _at(13, 50))    # the fixed window 08:25-08:50 New York, both ends inside
CPI_TS = _at(14, 30)
CPI_WINDOW = (_at(14, 0), _at(15, 0))  # CPI blackout: 30 minutes either side
BLIND = (_at(15, 15), _at(15, 20))     # no event state at all
RESTART_T = _at(15, 46)
FUNDING_T = _at(16, 0)
FUNDING_RATE = 0.0001
GAP_T, GAP_SYMBOL, GAP = _at(15, 50), "ETH", 0.06
CPI_ROW = {"ts": float(CPI_TS), "title": "CPI m/m", "kind": "CPI"}

# The market: per coin a seed and a shape (from, drift in sigmas per minute, vol multiplier, size
# multiplier, taker-buy share). Seeded history before U: a gentle trend on every timeframe.
SEEDS = {"BTC": "t6", "ETH": "t7", "SOL": "t13"}
SHAPES = {
    "BTC": ((U, 0.0, 1.0, 1.0, 0.5), (S - 5 * H, 0.07, 1.0, 1.1, 0.56), (S + 60 * M, 0.0, 0.8, 0.9, 0.5),
            (S + 150 * M, 0.07, 1.0, 1.2, 0.56)),
    "ETH": ((U, 0.0, 1.0, 1.0, 0.5), (S - 5 * H, -0.07, 1.0, 1.1, 0.44), (S + 90 * M, 0.0, 0.8, 0.9, 0.5),
            (S + 150 * M, -0.07, 1.0, 1.2, 0.44)),
    "SOL": ((U, 0.0, 1.0, 1.0, 0.5), (S - 4 * H, 0.07, 1.0, 1.1, 0.56), (S + 120 * M, 0.0, 0.8, 0.9, 0.5)),
}
SEED_COUNTS = {"5m": 3000, "15m": 400, "30m": 300, "1h": 300, "4h": 300, "1d": 800}
START_PX = {"BTC": 90000.0, "ETH": 3200.0, "SOL": 150.0}
VOL = {"BTC": 0.0006, "ETH": 0.0008, "SOL": 0.0010}
HTF_TREND = {"BTC": 0.3, "ETH": -0.3, "SOL": 0.3}
UNIT = {"BTC": 2.0 ** -8, "ETH": 2.0 ** -6, "SOL": 2.0 ** -2}
OPEN_INTEREST = {"BTC": 80000.0, "ETH": 900000.0, "SOL": 4000000.0}

GATE_CODES = frozenset({"symbol_open", "max_open", "same_direction", "cluster", "daily_loss", "cooldown",
                        "streak", "margin"})
RETEST_ATR = 0.25          # 6.11: a retest stop sits 0.25 x ATR(15m) beyond the retest low (high: short)
CANCELLED = "event window opened: entry cancelled"      # Book.cancel_entries' default sentence
EXT_PENALTY_ATR = 1.5      # 6.7: the setup score's extension penalty starts above 1.5 hourly ATRs


# --------------------------------------------------------------------------------------------- #
# the synthetic market

def _px(x: float, sym: str) -> float:
    tick = TICK[sym]
    places = max(0, -math.floor(math.log10(tick) + 1e-9))
    return round(round(x / tick) * tick, places)


def _seed_series(sym: str, tf: str, n: int, rng: random.Random) -> list[Bar]:
    """n closed bars of tf ending at U, walking back from the start price with a gentle trend."""
    step = TF_SECONDS[tf]
    minutes = step // 60
    vol = VOL[sym] * math.sqrt(minutes)
    closes = [START_PX[sym]]
    for _ in range(n):
        closes.append(closes[-1] * math.exp(-HTF_TREND[sym] * vol - vol * rng.gauss(0.0, 1.0)))
    closes.reverse()
    out = []
    for i in range(n):
        o, c = _px(closes[i], sym), _px(closes[i + 1], sym)
        h = _px(max(o, c) * math.exp(0.5 * vol * abs(rng.gauss(0.0, 1.0))), sym)
        lo = _px(min(o, c) * math.exp(-0.5 * vol * abs(rng.gauss(0.0, 1.0))), sym)
        units = minutes * (120 + int(rng.random() * 160))
        buy = int(units * (0.4 + 0.2 * rng.random()))
        out.append(Bar(U - (n - i) * step, o, h, lo, c, units * UNIT[sym], buy * UNIT[sym], None, True, VENUE))
    return out


def _tape(sym: str) -> dict[int, Bar]:
    """The 1m bars from U to E, by open time; the ETH gap jumps the open at GAP_T. The minute after each
    5-minute boundary opens one tick away from the close the decision saw, so a market entry fills at a
    price of its own (the walk itself goes on from the close)."""
    rng = random.Random(f"{SEEDS[sym]}:{sym}:tape")
    shape = SHAPES[sym]
    starts = [seg[0] for seg in shape]
    out: dict[int, Bar] = {}
    o = START_PX[sym]
    for t in range(U, E, 60):
        drift, vmult, smult, pbuy = shape[max(bisect.bisect_right(starts, t) - 1, 0)][1:]
        if sym == GAP_SYMBOL and t == GAP_T:
            o = _px(o * (1.0 + GAP), sym)
        vol = VOL[sym] * vmult
        c = _px(o * math.exp(drift * vol + vol * rng.gauss(0.0, 1.0)), sym)
        hi = _px(max(o, c) * math.exp(0.4 * vol * abs(rng.gauss(0.0, 1.0))), sym)
        lo = _px(min(o, c) * math.exp(-0.4 * vol * abs(rng.gauss(0.0, 1.0))), sym)
        units = 8 * (1 + int(rng.random() * 40 * smult))
        buy = int(units * min(1.0, max(0.0, pbuy + 0.1 * rng.gauss(0.0, 1.0))))
        first = o
        if t % 300 == 0:
            first = _px(o + (TICK[sym] if (t // 300) % 2 == 0 else -TICK[sym]), sym)
            hi, lo = max(hi, first), min(lo, first)
        out[t] = Bar(t, first, hi, lo, c, units * UNIT[sym], buy * UNIT[sym], 8, True, VENUE)
        o = c
    return out


def _seed_history(store: BarStore, sym: str, baseline: VolumeBaseline) -> None:
    rng = random.Random(f"{SEEDS[sym]}:{sym}:seeds")
    seeds = {tf: _seed_series(sym, tf, SEED_COUNTS[tf], rng) for tf in SEED_COUNTS}
    for tf in SEED_COUNTS:
        store.seed(sym, tf, seeds[tf], until=U)
    store.seed(sym, "10m", resample(seeds["5m"], "10m", until=U), until=U)
    bars = seeds["5m"]
    for i in range(2, len(bars)):
        found = rolling_volume(bars[i - 2:i + 1])
        if found is not None:
            baseline.add(*found)


def _events_at(cal: EventCalendar, now: float) -> dict | None:
    """The scripted calendar: fresh and empty, unknown (fixed windows), live with CPI, or no state."""
    if BLIND[0] <= now <= BLIND[1]:
        return None
    if FIXED[0] <= now <= FIXED[1]:
        return cal.state(now, None)
    if now < FIXED[0]:
        return cal.state(now, [])
    return cal.state(now, [dict(CPI_ROW)])


def _in_event(ev) -> bool:
    return isinstance(ev, dict) and ev.get("blackout") is True and ev.get("source") in REAL_SOURCES


# --------------------------------------------------------------------------------------------- #
# the replay

def _positions(book: Book) -> dict:
    return {s: dataclasses.asdict(p) for s, p in sorted(book.broker.positions.items())}


def _desk(store: PerpsStore | None, clock) -> list[Book]:
    return [Book(variant_config(PCFG, name), PCFG, store=store, clock=clock) for name in BOOKS]


@dataclasses.dataclass
class _Run:
    path: str
    shadow_path: str               # the ShadowBook's own store: every outcome it recorded
    tapes: dict
    log: list                      # ("rearm", sym, close, atr, now) | ("decide", now) in time order
    boundaries: dict               # now -> (setups, snaps, events)
    immediate: dict                # (desk, now) -> {book: [Decision]} from decide_all
    queued: dict                   # (desk, now) -> {book: {symbol: trigger id}} waiting after decide_all
    journal: dict                  # desk -> book -> [Decision] in order
    closes: dict                   # desk -> book -> [ClosedTrade] in order
    outcomes: list                 # ShadowOutcome
    books: dict                    # desk -> final [Book]
    restart: dict
    replays: dict
    funding: dict
    gap: dict
    twins: dict
    seen_ids: set
    volume: dict                   # (now, symbol) -> (snapshot volume_z, z of the 15 tape minutes ending at
                                   # now, z of the 15 minutes ending one 5m bar earlier)
    blackout: dict                 # t -> the event state's blackout at the start of each trading minute
    marks: dict                    # (desk, now) -> {book: journal length before decide_all's Decisions}


class _Twins(Sequencer):
    """The twins of the fixed-window check: their exits and bar checks read a calendar with nothing on it,
    so they see no event at all, where the reference desk sees the fixed windows."""

    def __init__(self, *args, cal: EventCalendar, **kw) -> None:
        super().__init__(*args, **kw)
        self._cal = cal

    def _bar_event(self, end: float) -> dict | None:
        return self._cal.state(end, [])


def _replay(path: str) -> _Run:
    clock_now = [float(U)]

    def clock() -> float:
        return clock_now[0]

    tapes = {sym: _tape(sym) for sym in SYMBOLS}
    vb = PCFG["volume_baseline"]

    def store_and_baselines() -> tuple[BarStore, dict]:
        bars = BarStore(SYMBOLS, venue=VENUE)
        base = {sym: VolumeBaseline(vb["tz"] or PCFG["timezone"], vb["weekday_samples"], vb["weekend_samples"],
                                    vb["min_samples"]) for sym in SYMBOLS}
        for sym in SYMBOLS:
            _seed_history(bars, sym, base[sym])
        return bars, base

    strategy = Strategy(PCFG["strategy"], PCFG["risk"], PCFG["costs"], "5m")
    cal = EventCalendar(PCFG["events"])
    state = InputState(venue=VENUE)
    state.settled = {sym: (float(S - 4 * H), FUNDING_RATE, 8.0) for sym in SYMBOLS}
    state.ctx = {sym: deque(maxlen=25) for sym in SYMBOLS}

    def events(t: float) -> dict | None:
        return _events_at(cal, t)

    store = PerpsStore(path)
    shadow_path = str(Path(path).with_name("shadow.db"))
    shadow_store = PerpsStore(shadow_path)
    run = _Run(path=path, shadow_path=shadow_path, tapes=tapes, log=[], boundaries={}, immediate={}, queued={},
               journal={"main": defaultdict(list), "ref": defaultdict(list), "twins": defaultdict(list)},
               closes={"main": defaultdict(list), "ref": defaultdict(list), "twins": defaultdict(list)},
               outcomes=[], books={},
               restart={}, replays={"bars": 0, "with_positions": 0, "failures": []}, funding={}, gap={},
               twins={}, seen_ids=set(), volume={}, blackout={}, marks={})

    def sink(desk: str):
        def record(entry: tuple) -> None:
            book, _sym, kind, obj = entry
            if kind == "decision":
                run.journal[desk][book].append(obj)
            elif kind == "closed":
                run.closes[desk][book].append(obj)
            elif kind == "shadow":
                run.outcomes.append(obj)
        return record

    def record(desk: str, decisions=(), closed=()) -> None:
        for d in decisions:
            run.journal[desk][d.variant].append(d)
        for c in closed:
            run.closes[desk][c.variant].append(c)

    # two desks fed the same bars, each through its own Sequencer (6.11b) and BarStore: "main" on the store
    # file (restarted half way), "ref" store-less with the shadow run; the twins join for the fixed window
    ref_books = _desk(None, clock)
    shadow = ShadowBook(PCFG, ref_books, store=shadow_store)
    bars_main, base_main = store_and_baselines()
    bars_ref, base_ref = store_and_baselines()
    seqs = {"main": Sequencer(PCFG, _desk(store, clock), None, bars_main, base_main, state, strategy, events,
                              sink=sink("main")),
            "ref": Sequencer(PCFG, ref_books, shadow, bars_ref, base_ref, state, strategy, events, sink=sink("ref"))}

    def books_of() -> dict:
        return {desk: seq.books for desk, seq in seqs.items()}

    def add_ctx(now: int) -> None:
        if now >= S - H and now % 300 == 0:
            for sym in SYMBOLS:
                oi = OPEN_INTEREST[sym] * (1 + 0.001 * (now - S) / 300)
                state.ctx[sym].append(MarketCtx(sym, float(now), VENUE, open_interest=oi))

    for seq in seqs.values():                   # before S: the store, the baselines and the trade times only
        seq.begin_replay({sym: S - 60 for sym in SYMBOLS})
    for t in range(U, S, 60):
        clock_now[0] = float(t)
        for sym in SYMBOLS:
            for seq in seqs.values():
                seq.bar_1m(sym, tapes[sym][t])
        add_ctx(t + 60)
    for seq in seqs.values():
        seq.end_replay(S)                       # decisions from the first boundary after S

    last_bar: dict[str, Bar] = {}
    last_xin: dict[str, tuple] = {}
    for t in range(S, E, 60):
        clock_now[0] = float(t)
        if t == RESTART_T:
            store = _restart(run, seqs, store, clock, last_bar, last_xin)
            old = seqs["main"]
            seqs["main"] = Sequencer(PCFG, run.restart.pop("fresh"), None, old.bars, old.baselines, state,
                                     strategy, events, since=RESTART_T, sink=sink("main"))
        if t == WINDOW[0] - 60:                        # exits for this minute already see the window
            ref = seqs["ref"]
            seqs["twins"] = _Twins(PCFG, copy.deepcopy(ref.books), None, copy.deepcopy(ref.bars),
                                   copy.deepcopy(ref.baselines), state, strategy, events, since=t, cal=cal,
                                   sink=sink("twins"))
            run.twins["open_at_start"] = {b.name: sorted(b.broker.positions) for b in ref.books
                                          if b.broker.positions}
        if t == FUNDING_T:
            marks = {sym: bars_ref.closed(sym, "1m", 1)[-1].c for sym in SYMBOLS}
            run.funding["held"] = sum(len(b.broker.positions) for b in seqs["main"].books)
            run.funding["before"] = {desk: {b.name: _positions(b) for b in books} for desk, books in books_of().items()}
            for seq in seqs.values():
                for sym in SYMBOLS:
                    seq.funding(sym, float(t), FUNDING_RATE, 8.0, marks[sym])
        ev_t = _events_at(cal, t)
        run.blackout[t] = ev_t is None or ev_t.get("blackout") is True     # no state at all fails closed
        turns = {desk: seq.begin_minute(t) for desk, seq in seqs.items()}  # funding, expiries, cancels
        if t == FUNDING_T:
            _settled(run, seqs, turns, marks, t)
        for sym in SYMBOLS:
            bar = tapes[sym][t]
            gap = sym == GAP_SYMBOL and t == GAP_T
            if gap:
                run.gap["before"] = {desk: {b.name: copy.deepcopy(b.broker.positions.get(sym)) for b in books}
                                     for desk, books in books_of().items()}
            reps = {desk: seq.bar_1m(sym, bar) for desk, seq in seqs.items()}
            if gap:                                    # no entry filled at the gap's open in this run
                assert not any(kind == "opened" for rep in reps.values() for _, _, kind, _ in rep.entries)
                run.gap["after_fills"] = run.gap["before"]
            for symbol, out in reps["ref"].bars:
                for b15 in out.get("15m", ()):
                    run.log.append(("rearm", symbol, b15.c, atr(bars_ref.closed(symbol, "15m", 141), 14),
                                    tf_end(b15.t, "15m")))
            ev = _events_at(cal, bar.t + 60)
            xin, in_ev = exit_inputs(seqs["main"].bars, sym, ev), _in_event(ev)
            _replay_bar(run, seqs["main"].books, sym, bar, xin, in_ev)
            last_bar[sym], last_xin[sym] = bar, (xin, in_ev)
        now = t + 60
        add_ctx(now)
        if now < E:
            clock_now[0] = float(now)
            reps = {desk: seq.close_minute(t) for desk, seq in seqs.items()}
            batches = reps["ref"].batches
            if batches:
                (batch,) = batches
                snaps, setups = batch.snaps, batch.setups
                run.boundaries[now] = (setups, snaps, seqs["ref"].event_state(now))
                run.log.append(("decide", now))
                run.seen_ids.update(st.trigger_id for st in setups)
                for sym in SYMBOLS:
                    last15 = math.fsum(tapes[sym][m].v for m in range(now - 900, now, 60))
                    older15 = math.fsum(tapes[sym][m].v for m in range(now - 1200, now - 300, 60))
                    run.volume[(now, sym)] = (snaps[sym].volume_z, base_ref[sym].z(now, last15),
                                              base_ref[sym].z(now - 300, older15))
            for desk, rep in reps.items():
                if not rep.batches:
                    continue
                (made,) = [b.decisions for b in rep.batches]
                by_book = defaultdict(list)
                for d in made:
                    by_book[d.variant].append(d)
                books = seqs[desk].books
                run.marks[(desk, now)] = {b.name: len(run.journal[desk][b.name]) - len(by_book[b.name]) for b in books}
                run.immediate[(desk, now)] = by_book
                run.queued[(desk, now)] = {b.name: {s: po.setup.trigger_id for s, po in b.pending.items()
                                                    if po.kind == "entry"} for b in books}
        if now == WINDOW[1] and "twins" in seqs:
            twins = seqs.pop("twins").books
            run.twins.update({
                "ref": {b.name: _positions(b) for b in seqs["ref"].books},
                "twins": {b.name: _positions(b) for b in twins},
                "ref_closes": {name: list(rows) for name, rows in run.closes["ref"].items()},
                "twin_closes": {name: list(rows) for name, rows in run.closes["twins"].items()},
                "ref_journal": {name: list(rows) for name, rows in run.journal["ref"].items()},
                "twin_journal": {name: list(rows) for name, rows in run.journal["twins"].items()},
            })
    clock_now[0] = float(E + 24 * H)
    for desk, seq in seqs.items():              # whatever still waits lapses: every setup gets its Decision
        for b in seq.books:
            record(desk, b.expire_pending(E + 24 * H))
    store.close()
    shadow_store.close()
    run.books = books_of()
    return run


def _settled(run: _Run, seqs: dict, turns: dict, marks: dict, t: int) -> None:
    """The settlement at t was paid in the minute's turn, before its fills; the same settlement again,
    straight to the books, pays nothing (funding_ts)."""
    run.funding["closed"] = [obj for desk, rep in turns.items() if desk != "twins"
                             for _, _, kind, obj in rep.entries if kind == "closed"]
    run.funding["replay_closed"] = []
    books = {desk: seq.books for desk, seq in seqs.items()}
    run.funding["paid"] = {desk: {b.name: _positions(b) for b in bs} for desk, bs in books.items()}
    run.funding["realized"] = {desk: {b.name: b.broker.realized for b in bs} for desk, bs in books.items()}
    for desk, bs in books.items():
        for b in bs:
            for sym in SYMBOLS:
                run.funding["replay_closed"].extend(b.settle_funding(sym, FUNDING_RATE, 8.0, marks[sym], float(t)))
    run.funding["replayed"] = {desk: {b.name: _positions(b) for b in bs} for desk, bs in books.items()}
    run.funding["realized_after"] = {desk: {b.name: b.broker.realized for b in bs} for desk, bs in books.items()}


def _replay_bar(run: _Run, books: list[Book], sym: str, bar: Bar, xin, in_ev: bool) -> None:
    """The same closed 1m bar again changes nothing (checked_t), with or without positions."""
    held = any(sym in b.broker.positions for b in books)
    before = [_positions(b) for b in books]
    again = [b.on_bar_1m(sym, bar, xin, in_ev) for b in books]
    after = [_positions(b) for b in books]
    run.replays["bars"] += 1
    run.replays["with_positions"] += int(held)
    if any(again) or before != after:
        run.replays["failures"].append((bar.t, sym))


def _restart(run: _Run, seqs: dict, store: PerpsStore, clock, last_bar: dict, last_xin: dict) -> PerpsStore:
    """New Books on the same store file, as after a process restart, then the last bar replayed. The new
    books are left in run.restart["fresh"] for the new main Sequencer."""
    old, ref = seqs["main"].books, seqs["ref"].books
    run.restart["pending"] = {b.name: dict(b.pending) for b in old if b.pending}
    run.restart["old_positions"] = {b.name: _positions(b) for b in old}
    store.close()
    store = PerpsStore(run.path)
    fresh = _desk(store, clock)
    now = float(RESTART_T)
    run.restart["positions"] = {b.name: _positions(b) for b in fresh}
    run.restart["ref_positions"] = {b.name: _positions(b) for b in ref}
    run.restart["used"] = {b.name: {tid: b.used(tid, now) for tid in sorted(run.seen_ids)} for b in fresh}
    run.restart["ref_used"] = {b.name: {tid: b.used(tid, now) for tid in sorted(run.seen_ids)} for b in ref}
    run.restart["realized"] = {b.name: b.broker.realized for b in fresh}
    run.restart["ref_realized"] = {b.name: b.broker.realized for b in ref}
    replayed = []
    for sym, bar in last_bar.items():
        xin, in_ev = last_xin[sym]
        for b in fresh:
            replayed.extend(b.fill_pending(sym, bar.o, bar.t, bar=bar).decisions)
            replayed.extend(b.on_bar_1m(sym, bar, xin, in_ev))
    run.restart["replayed"] = replayed
    run.restart["after_replay"] = {b.name: _positions(b) for b in fresh}
    run.restart["fresh"] = fresh
    return store


# --------------------------------------------------------------------------------------------- #
# helpers for the checks

VCFG = {name: variant_config(PCFG, name) for name in BOOKS}


@pytest.fixture(scope="module")
def run(tmp_path_factory) -> _Run:
    return _replay(str(tmp_path_factory.mktemp("e2e") / "perps.db"))


def _dkey(d) -> tuple:
    plan = tuple(sorted(dataclasses.asdict(d.plan).items())) if d.plan is not None else None
    return (d.ts, d.variant, d.symbol, d.action, d.code, d.reason, d.trigger_id, plan)


def _ckey(c) -> dict:
    return dataclasses.asdict(c)


def _setup(run: _Run, now: float, trigger_id: str):
    setups, snaps, _ = run.boundaries[now]
    st = next(st for st in setups if st.trigger_id == trigger_id)
    return st, snaps[st.symbol]


def _verdict(name: str, st, snap) -> tuple[str, Plan | None]:
    """A book's verdict rebuilt from the public pieces (6.11): passes_variant, the stop widened from the
    decision price (unknown: "stop"), the signed room from a widened stop, then plan_trade sized from that
    same decision price."""
    v = VCFG[name]
    basis = v["strategy"].get("stop_basis", "15m")
    refused = passes_variant(st, snap, v["strategy"], PCFG["timezone"])
    raw = st.stops.get(basis)
    stop = widen_stop(st.side, snap.price, raw, st.atr, basis, v["strategy"], v["risk"], PCFG["costs"],
                      snap.spread_frac)
    if stop is None:
        return (refused.code if refused else "stop"), None
    if refused is None and stop != raw and st.target is not None:
        dist = abs(snap.price - stop)
        room = sign(st.side) * (st.target - snap.price) / dist if dist > 0 else -math.inf
        if not room >= v["strategy"]["min_rr"]:
            refused = Reject("room", "")
    plan = plan_trade(st, v["risk"], PCFG["costs"], PCFG["maintenance_margin"][st.symbol],
                      PCFG["max_leverage"][st.symbol], basis=basis, spread_frac=snap.spread_frac, price=snap.price,
                      stop=stop)
    if refused is None and isinstance(plan, Reject):
        refused = plan
    return (refused.code if refused else ""), (plan if isinstance(plan, Plan) else None)


def _would_pass(st, snap) -> list[str]:
    """The books that would take the setup if the event blocker were not there."""
    bare = dataclasses.replace(st, blockers={k: v for k, v in st.blockers.items() if k != "event"})
    return [name for name in BOOKS
            if passes_variant(bare, snap, VCFG[name]["strategy"], PCFG["timezone"]) is None]


def _new_queues(run: _Run, desk: str) -> dict:
    """(book, trigger id) -> the boundaries at which that book newly queued an entry for the id."""
    out: dict = defaultdict(list)
    before: dict = {}
    for (d, now), queued in sorted(run.queued.items(), key=lambda kv: kv[0][1]):
        if d != desk:
            continue
        for name, waiting in queued.items():
            tids = set(waiting.values())
            for tid in sorted(tids - before.get(name, set())):
                out[(name, tid)].append(now)
            before[name] = tids
    return out


def _queued_at(queues: dict, name: str, d) -> int:
    """The boundary at which the book queued the entry that this Decision finished."""
    return max(t for t in queues[(name, d.trigger_id)] if t <= d.ts)


# --------------------------------------------------------------------------------------------- #
# the checks

def test_every_book_gives_exactly_one_decision_per_setup(run):
    setups = [st for setups, _, _ in run.boundaries.values() for st in setups]
    want = Counter(st.trigger_id for st in setups)
    assert len(setups) >= 50 and len(want) >= 25
    for desk in ("main", "ref"):
        for name in BOOKS:
            got = Counter(d.trigger_id for d in run.journal[desk][name])
            assert got == want, (desk, name)
    store = PerpsStore(run.path)                 # each final Decision is journaled once
    try:
        stored = Counter(_dkey(d) for d in store.decisions(limit=None))
    finally:
        store.close()
    assert stored == Counter(_dkey(d) for name in BOOKS for d in run.journal["main"][name])


def test_each_setup_gets_an_immediate_decision_or_a_waiting_order_in_every_book(run):
    queues = {desk: _new_queues(run, desk) for desk in ("main", "ref")}
    for (desk, now), by_book in run.immediate.items():
        if desk not in queues:                   # the twins of the fixed-window check have their own test
            continue
        setups = run.boundaries[now][0]
        for name in BOOKS:
            decided = {d.trigger_id: d for d in by_book.get(name, [])}
            assert len(decided) == len(by_book.get(name, [])), (desk, now, name)
            for st in setups:                    # exactly one of the two, never both, never neither
                waiting = now in queues[desk].get((name, st.trigger_id), ())
                assert (st.trigger_id in decided) != waiting, (desk, now, name, st.trigger_id)


def test_no_entry_is_planned_inside_an_event_window_and_a_missing_state_fails_closed(run):
    windows = {"fixed": WINDOW, "cpi": CPI_WINDOW, "blind": BLIND}
    sentences = {"fixed": "08:25-08:50 New York time (no calendar): no new entries around high-impact releases",
                 "cpi": "CPI window now: no new entries around high-impact releases",
                 "blind": "event calendar unknown: no new entries until it is known"}
    would = Counter()
    event_skips = Counter()
    queues = {desk: _new_queues(run, desk) for desk in ("main", "ref")}
    for now, (setups, snaps, ev) in sorted(run.boundaries.items()):
        inside = [k for k, (lo, hi) in windows.items() if lo <= now <= hi]
        if not inside:
            assert all("event" not in st.blockers for st in setups), now
            continue
        (kind,) = inside
        if kind == "blind":
            assert ev is None
            for snap in snaps.values():
                assert "calendar" in snap.stale and snap.events.get("blackout") is True
        else:
            assert ev["blackout"] is True and (ev["source"] in REAL_SOURCES) == (kind == "cpi")
        for st in setups:
            assert sentences[kind] in st.blockers["event"], (now, st.trigger_id)
            if _would_pass(st, snaps[st.symbol]):
                would[kind] += 1
        for desk in ("main", "ref"):
            assert not [key for key, ts in queues[desk].items() if now in ts], (desk, now)   # nothing queued
            for name in BOOKS:
                decided = {d.trigger_id: d for d in run.immediate[(desk, now)].get(name, [])}
                for st in setups:
                    d = decided[st.trigger_id]
                    assert d.action == "skip" and d.code in ("event", "used"), (desk, now, name, d.code)
                    if d.code == "event":
                        assert d.reason == st.blockers["event"]
                        event_skips[kind] += 1
    # each kind of window blocked at least one setup that some book would otherwise have taken
    assert would["fixed"] >= 2 and would["cpi"] >= 1 and would["blind"] >= 1, would
    assert all(event_skips[k] for k in windows), event_skips
    entries = 0
    for desk in ("main", "ref"):                 # every entry that did open was planned outside the windows
        for name in BOOKS:
            for d in run.journal[desk][name]:
                if d.action == "enter":
                    q = _queued_at(queues[desk], name, d)
                    assert not any(lo <= q <= hi for lo, hi in windows.values()), (desk, name, d)
                    entries += 1
    assert entries >= 20


def test_one_decision_per_trigger_id_until_its_ttl_or_the_rearm_rule_frees_it(run):
    """Every outcome uses the id up except a safety skip (or a safety cancel), which leaves the level free; a
    used id is skipped as `used` with what happened at the level and when (local time): queued, traded at
    the fill, or the skip that ended it with its code (a queued entry that never filled names the code and
    the time that ended it)."""
    ttl = float(PCFG["strategy"]["trigger_ttl_h"]) * 3600.0
    zone = ZoneInfo(PCFG["timezone"])
    left_free = Counter()
    said = Counter()
    for desk in ("main", "ref"):
        for name in BOOKS:
            journal = run.journal[desk][name]
            at = {id(d): i for i, d in enumerate(journal)}
            used_at: dict[str, tuple[float, object]] = {}    # id -> (time used, skip code or the queue's index)
            fresh = Counter()
            for entry in run.log:
                if entry[0] == "rearm":
                    _, sym, close, a, now = entry
                    if a is None:
                        continue
                    for tid in list(used_at):
                        coin, side, _kind, level = tid.split(":")
                        level = float(level)
                        if coin == sym and (close < level - 0.5 * a if side == "long" else close > level + 0.5 * a):
                            del used_at[tid]
                    continue
                now = entry[1]
                decided = {d.trigger_id: d for d in run.immediate[(desk, now)].get(name, [])}
                queued = set(run.queued[(desk, now)][name].values())
                for st in run.boundaries[now][0]:
                    tid = st.trigger_id
                    d = decided.get(tid)
                    row = used_at.get(tid)
                    if row is not None and now - row[0] < ttl:
                        t0, outcome = row
                        t_at = t0
                        if isinstance(outcome, int):         # a queued entry: what has ended it so far
                            upto = journal[outcome:at[id(d)]] if d is not None else \
                                [x for x in journal[outcome:] if x.ts < now]
                            ended = next((x for x in upto if x.trigger_id == tid and x.code != "used"), None)
                            if ended is None:
                                outcome = "queued"
                            else:
                                outcome, t_at = (ended.code if ended.action == "skip" else "enter"), ended.ts
                        if outcome in SAFETY_BLOCKERS:       # a safety cancel freed the level
                            del used_at[tid]
                            row = None
                    if row is not None and now - row[0] < ttl:
                        local = datetime.fromtimestamp(t_at, zone).strftime("%H:%M")
                        if outcome == "queued":
                            want = f"already queued an entry at this level at {local}"
                        elif outcome == "enter":
                            want = f"already traded this level at {local}"
                        else:
                            want = f"already skipped this level at {local} ({outcome})"
                        assert d is not None and (d.code, d.reason) == ("used", want), (desk, name, now, tid)
                        said[outcome if outcome in ("queued", "enter") else "skip"] += 1
                        continue
                    assert (d is not None and d.code != "used") or (d is None and tid in queued), \
                        (desk, name, now, tid)
                    fresh[tid] += 1
                    if d is None:
                        used_at[tid] = (now, run.marks[(desk, now)][name])
                    elif d.code in SAFETY_BLOCKERS:
                        left_free[d.code] += 1               # nothing decided on the merits: still free
                    else:
                        used_at[tid] = (now, d.code)
            enters = Counter(d.trigger_id for d in journal if d.action == "enter")
            assert all(n <= fresh[tid] for tid, n in enters.items()), (desk, name)
            assert all(n == 1 for n in enters.values())
    assert left_free["event"] >= 100 and len(left_free) >= 2, left_free
    assert said["enter"] >= 4 and said["skip"] >= 100, said
    # a level first seen inside an event window gets a real decision once the window is over (the BTC
    # reclaims first seen at 13:50 in the fixed window and at 15:20 with no event state): never "used"
    windows = (WINDOW, CPI_WINDOW, BLIND)

    def inside(t: float) -> bool:
        return any(lo <= t <= hi for lo, hi in windows)

    seen: dict[str, list] = defaultdict(list)
    for now in sorted(run.boundaries):
        for st in run.boundaries[now][0]:
            seen[st.trigger_id].append(now)
    freed = {tid: next(t for t in times if not inside(t)) for tid, times in seen.items()
             if inside(times[0]) and not all(inside(t) for t in times)}
    assert len(freed) >= 2, freed
    for tid, later in freed.items():
        for desk in ("main", "ref"):
            for name in BOOKS:
                for now in seen[tid]:
                    if now > later:
                        break
                    d = {x.trigger_id: x for x in run.immediate[(desk, now)].get(name, [])}.get(tid)
                    if now < later:
                        assert d is not None and d.code in SAFETY_BLOCKERS, (desk, name, tid, now)
                    else:
                        assert d is None or d.code != "used", (desk, name, tid, now)
    # the TTL and the rearm rule on the ids base traded (the reference books, after the replay)
    base = {b.name: b for b in run.books["ref"]}["base"]
    entered = {d.symbol: d for d in run.journal["ref"]["base"] if d.action == "enter"}
    assert set(entered) == {"SOL", "ETH"}
    t_sol, t_eth = (max(now for now, (setups, _, _) in run.boundaries.items()
                        if now <= entered[sym].ts and any(st.trigger_id == entered[sym].trigger_id for st in setups))
                    for sym in ("SOL", "ETH"))
    # the ETH short's level was re-armed by the gap: the first 15m close half an ATR back above it
    eth = entered["ETH"].trigger_id
    level = float(eth.split(":")[3])
    rearmed = [(now, close, a) for kind, *rest in run.log if kind == "rearm"
               for sym, close, a, now in [rest] if sym == "ETH" and now > t_eth and close > level + 0.5 * a]
    assert rearmed and rearmed[0][0] == tf_end(GAP_T, "15m")
    assert not base.used(eth, rearmed[0][0]) and not base.used(eth, t_eth + 60)
    # the SOL long's level was not: it stays used for exactly trigger_ttl_h
    sol = entered["SOL"].trigger_id
    assert base.used(sol, t_sol + ttl - 1) and not base.used(sol, t_sol + ttl)
    st, snap = _setup(run, t_sol, sol)
    twin = copy.deepcopy(base)
    assert [x.code for x in decide_all([twin], [st], {"SOL": snap}, t_sol + ttl - 60, SYMBOLS)] == ["used"]
    assert all(x.code != "used" for x in decide_all([twin], [st], {"SOL": snap}, t_sol + ttl, SYMBOLS))
    a = st.atr
    twin = copy.deepcopy(base)
    twin.rearm("SOL", st.level - 0.5 * a + TICK["SOL"], a, t_sol + 900)
    assert twin.used(sol, t_sol + 900)                    # not half an ATR back below the level yet
    twin.rearm("SOL", st.level - 0.5 * a - TICK["SOL"], a, t_sol + 900)
    assert not twin.used(sol, t_sol + 900)                # re-armed: the level can trade again
    assert all(x.code != "used" for x in decide_all([twin], [st], {"SOL": snap}, t_sol + 900, SYMBOLS))


def test_shadow_verdicts_agree_with_passes_variant_and_plan_trade(run):
    assert len(run.outcomes) >= 10
    store = PerpsStore(run.shadow_path)          # every outcome recorded came back from the call that ended it
    try:
        recorded = Counter((o.trigger_id, o.opened_at, o.closed_at, o.reason, o.net_r) for o in store.shadow())
    finally:
        store.close()
    assert recorded == Counter((o.trigger_id, o.opened_at, o.closed_at, o.reason, o.net_r) for o in run.outcomes)
    checked = Counter()
    for o in run.outcomes:
        st, snap = _setup(run, o.ts, o.trigger_id)
        want_v, want_b = {}, {}
        for name in BOOKS:
            code, plan = _verdict(name, st, snap)
            want_v[name] = code
            if plan is not None:
                want_b[name] = {"cost_r": plan.cost_r, "leverage": plan.leverage, "cap": plan.cap,
                                "stop_pct": abs(plan.fill - plan.stop) / plan.fill}
        assert o.verdicts == want_v, o.trigger_id
        assert o.features["books"] == want_b, o.trigger_id
        for name in BOOKS:                       # the books themselves decided the same at that boundary
            d = {x.trigger_id: x for x in run.immediate[("ref", o.ts)].get(name, [])}.get(o.trigger_id)
            if d is not None and d.code == "used":
                continue
            if d is None or d.code in GATE_CODES:
                assert o.verdicts[name] == "", (o.trigger_id, name)
            else:
                assert o.verdicts[name] == d.code, (o.trigger_id, name)
            checked[o.verdicts[name] or "pass"] += 1
    assert checked["pass"] >= 10 and len(checked) >= 4, checked
    for setups, _, _ in run.boundaries.values():  # the setup digest: |entry - stop| / entry per basis
        for st in setups:
            want = {basis: abs(st.entry - stop) / st.entry if stop is not None else None
                    for basis, stop in st.stops.items()}
            assert st.features["stop_pct"] == want


def test_a_restart_on_the_same_store_keeps_used_ids_and_open_positions(run):
    r = run.restart
    assert r["pending"] == {}                    # nothing waits at the restart, so nothing is lost
    open_books = {name for name, pos in r["old_positions"].items() if pos}
    assert len(open_books) >= 10 and sum(len(p) for p in r["old_positions"].values()) >= 18
    assert r["positions"] == r["old_positions"] == r["ref_positions"]
    assert r["used"] == r["ref_used"] and sum(sum(v.values()) for v in r["used"].values()) >= 30
    assert r["realized"] == r["ref_realized"]
    assert r["replayed"] == [] and r["after_replay"] == r["positions"]
    assert run.replays["failures"] == [] and run.replays["with_positions"] >= 100
    for name in BOOKS:                           # from there on the restarted desk acts exactly the same
        assert [_dkey(d) for d in run.journal["main"][name]] == [_dkey(d) for d in run.journal["ref"][name]]
        assert [_ckey(c) for c in run.closes["main"][name]] == [_ckey(c) for c in run.closes["ref"][name]]
    final = {b.name: _positions(b) for b in run.books["main"]}
    assert final == {b.name: _positions(b) for b in run.books["ref"]}
    store = PerpsStore(run.path)
    try:
        stored = {}
        for pos in store.positions():
            stored.setdefault(pos.variant, {})[pos.symbol] = dataclasses.asdict(pos)
    finally:
        store.close()
    assert stored == {name: p for name, p in final.items() if p}


def test_a_replayed_funding_settlement_pays_nothing(run):
    f = run.funding
    assert f["held"] >= 5 and f["closed"] == [] and f["replay_closed"] == []
    for desk, books in f["paid"].items():
        for name, positions in books.items():
            for sym, pos in positions.items():
                was = f["before"][desk][name][sym]
                assert pos["funding_ts"] == FUNDING_T and was["funding_ts"] < FUNDING_T
                assert pos["funding_paid"] != was["funding_paid"]
    assert f["replayed"] == f["paid"] and f["realized_after"] == f["realized"]


def test_a_gap_through_stop_and_liquidation_closes_in_the_6_10_order(run):
    slip = PCFG["costs"]["stop_slippage_bps"] / 1e4
    bar, prev = run.tapes[GAP_SYMBOL][GAP_T], run.tapes[GAP_SYMBOL][GAP_T - 60]
    assert bar.o >= prev.c * (1 + GAP) * 0.999
    seen = Counter()
    for desk in ("main", "ref"):
        for name in BOOKS:
            pos = run.gap["after_fills"][desk][name]
            closes = [c for c in run.closes[desk][name] if c.symbol == GAP_SYMBOL and c.closed_at == GAP_T + 60]
            if pos is None:
                assert closes == []
                continue
            s = sign(pos.side)
            (c,) = closes
            assert s * (bar.o - pos.stop) <= 0                # the open is through every stop
            if s * (bar.o - pos.liq_price) <= 0:              # 1. opens through liquidation: filled there
                assert (c.reason, c.exit) == ("liquidation", pos.liq_price), (desk, name)
            elif s * (bar.o * (1 - s * slip) - pos.liq_price) <= 0:   # 4. the stop fill would be past it
                assert (c.reason, c.exit) == ("liquidation", pos.liq_price), (desk, name)
            else:                                             # 2. opens through the stop: the open less slip
                assert c.reason == pos.stop_reason and c.reason in STOP_REASONS, (desk, name)
                assert c.exit == pytest.approx(bar.o * (1 - s * slip), rel=1e-12)
            seen[(c.reason, pos.leverage)] += 1
            assert c.qty == pos.qty and not c.partial
    assert seen[("liquidation", 20.0)] >= 10 and seen[("stop_initial", 10.0)] >= 4, seen
    assert not any(r == "liquidation" and lev < 20 for r, lev in seen)


def test_fixed_windows_block_entries_but_never_move_or_close_a_position(run):
    tw = run.twins
    assert len(tw["open_at_start"]) >= 8                 # positions were open all through the window
    assert tw["twins"] == tw["ref"]
    lo, hi = WINDOW[0] - 60, WINDOW[1]
    ref_closes = {name: [_ckey(c) for c in rows if lo <= c.closed_at <= hi] for name, rows in tw["ref_closes"].items()}
    twin_closes = {name: [_ckey(c) for c in rows] for name, rows in tw["twin_closes"].items()}
    assert {k: v for k, v in ref_closes.items() if v} == {k: v for k, v in twin_closes.items() if v}
    ref_dec = {name: [_dkey(d) for d in rows if lo <= d.ts <= hi] for name, rows in tw["ref_journal"].items()}
    twin_dec = {name: [_dkey(d) for d in rows] for name, rows in tw["twin_journal"].items()}
    assert {k: v for k, v in ref_dec.items() if v} == {k: v for k, v in twin_dec.items() if v}
    # a real calendar acts at once: flat_events flattens when CPI becomes known 9 minutes before its window
    flat = [c for c in run.closes["ref"]["flat_events"] if c.reason == "event"]
    assert [(c.symbol, c.closed_at) for c in flat] == [("SOL", FIXED[1] + 60)]
    assert all(not any(c.reason == "event" for c in rows) for name, rows in run.closes["ref"].items()
               if name != "flat_events")


def test_a_retest_limit_fills_before_its_expiry_or_lapses_exactly_at_it(run):
    """In the run the retest book's limits either fill before their expiry or, the SOL one queued at 13:15,
    are cancelled in the first minute of the fixed window (13:25), well before the 13:45 expiry. The same
    order on fresh books outside any window fills on a bar one minute before the expiry, never on the
    expiry minute itself, and expire_pending then ends it."""
    retest_min = int(VCFG["retest"]["strategy"].get("retest_minutes", 30))
    queues = _new_queues(run, "ref")
    outcomes = Counter()
    for d in run.journal["ref"]["retest"]:
        cancelled = d.code == "event" and d.reason == CANCELLED
        if d.code != "expired" and d.action != "enter" and not cancelled:
            continue
        q = _queued_at(queues, "retest", d)
        expires = q + retest_min * 60
        if d.code == "expired":
            assert d.ts == expires and d.reason == f"no retest within {retest_min} min"
            outcomes["expired"] += 1
        elif cancelled:                          # the first blackout minute after the decision
            assert q < d.ts < expires and run.blackout[d.ts], d
            assert not any(run.blackout[t] for t in range(q, int(d.ts), 60)), d
            outcomes["cancelled"] += 1
        else:
            assert d.ts < expires and d.plan.maker is True
            outcomes["filled"] += 1
    assert outcomes["cancelled"] >= 1 and outcomes["filled"] >= 1, outcomes
    # the order that never filled again on fresh books: a bar through the limit one minute before the
    # expiry fills it, the same bar at the expiry minute itself never does (expires_at <= T), and
    # expire_pending ends it
    lapsed = next(d for d in run.journal["ref"]["retest"]
                  if d.code == "expired" or (d.code == "event" and d.reason == CANCELLED))
    q = _queued_at(queues, "retest", lapsed)
    st, snap = _setup(run, q, lapsed.trigger_id)
    s, tick, expiry = sign(st.side), TICK[st.symbol], q + retest_min * 60
    for at, fills in ((expiry - 60, True), (expiry, False)):
        twin = Book(VCFG["retest"], PCFG, clock=lambda at=at: float(at))
        assert twin.consider(st, snap, q) is None
        assert (twin.pending[st.symbol].limit, twin.pending[st.symbol].expires_at) == (st.level, expiry)
        o, through = st.level + s * tick, st.level - s * tick
        bar = Bar(at, o, max(o, through), min(o, through), st.level, 1.0, 0.5, 1, True, VENUE)
        r = twin.fill_pending(st.symbol, bar.o, at, bar=bar)
        if fills:
            assert [d.action for d in r.decisions] == ["enter"] and len(r.opened) == 1
            assert r.decisions[0].plan.fill == st.level and r.decisions[0].plan.maker is True
        else:
            assert (r.decisions, r.opened, r.closed) == ([], [], []) and st.symbol in twin.pending
            (d,) = twin.expire_pending(at)
            assert (d.code, d.reason) == ("expired", f"no retest within {retest_min} min")


def test_an_event_window_that_opens_after_the_decision_cancels_the_waiting_entries(run):
    """Each minute the event state is in blackout (any source, and no state at all) every waiting entry
    is journaled as a final `event` skip before the fills, so no entry ever opens in a blackout minute;
    open positions are left alone, and the cancelled order's id is freed (`event` is a safety code)."""
    cancels = Counter()
    for desk in ("main", "ref"):
        for name in BOOKS:
            for d in run.journal[desk][name]:
                if d.code == "event" and d.reason == CANCELLED:
                    assert d.action == "skip" and run.blackout[d.ts] is True, (desk, name, d)
                    made = run.immediate.get((desk, d.ts), {}).get(name, [])
                    assert all(x is not d for x in made), (desk, name, d)      # not a decision on a setup
                    cancels[(desk, name)] += 1
                elif d.action == "enter":
                    assert run.blackout[d.ts] is False, (desk, name, d)
    assert cancels == {("main", "retest"): 1, ("ref", "retest"): 1}, cancels
    assert sum(run.blackout.values()) >= 60 and not all(run.blackout.values())
    # the cancelled order on a fresh book: cancel_entries ends it at once and frees its id, so the same
    # setup is queued again once the window is over (this replay never sees the id again by itself)
    d = next(x for x in run.journal["ref"]["retest"] if x.reason == CANCELLED)
    q = _queued_at(_new_queues(run, "ref"), "retest", d)
    st, snap = _setup(run, q, d.trigger_id)
    twin = Book(VCFG["retest"], PCFG, clock=lambda: float(q))
    assert twin.consider(st, snap, q) is None
    assert twin.consider(st, snap, q + 1).code == "used"                  # used while it waits
    (c,) = twin.cancel_entries(d.ts)
    assert (c.code, c.reason, c.trigger_id, twin.pending) == ("event", CANCELLED, st.trigger_id, {})
    assert not twin.used(st.trigger_id, d.ts)
    assert twin.consider(st, snap, d.ts + 240) is None and st.symbol in twin.pending


def test_every_entry_is_planned_again_at_its_fill_price(run):
    """6.11 fill_pending: a market entry is re-planned at the next 1m open with its stop widened from
    there; a retest limit fills only on the first bar that trades through it, at the limit (or at an open
    already beyond it), its stop the wider of the setup's and the fill bar's extreme 0.25 x ATR(15m) further
    out, widened from the fill and planned as maker. Either way the room is checked from the fill."""
    costs = PCFG["costs"]
    retest_min = int(VCFG["retest"]["strategy"].get("retest_minutes", 30))
    seen = Counter()
    for desk in ("main", "ref"):
        queues = _new_queues(run, desk)
        for name in BOOKS:
            v = VCFG[name]
            basis = v["strategy"].get("stop_basis", "15m")
            for d in run.journal[desk][name]:
                if d.action != "enter":
                    continue
                q = _queued_at(queues, name, d)
                st, _snap = _setup(run, q, d.trigger_id)
                s, raw, tape = sign(st.side), st.stops[basis], run.tapes[st.symbol]
                bar = tape[d.ts]
                if not d.plan.maker:                         # market: the very next 1m open
                    assert d.ts == q, (desk, name, d.trigger_id)
                    fill, wider, kind = bar.o, raw, "market"
                else:                                        # retest: the first bar through the limit
                    limit = st.level

                    def probe(b: Bar) -> float:
                        return b.l if s > 0 else b.h

                    assert q < d.ts < q + retest_min * 60, (desk, name, d.trigger_id)
                    assert not any(s * (limit - probe(tape[t])) > 0 for t in range(q, int(d.ts), 60))
                    assert s * (limit - probe(bar)) > 0
                    fill = bar.o if s * (limit - bar.o) > 0 else limit
                    beyond = probe(bar) - s * RETEST_ATR * st.atr
                    wider, kind = (min(raw, beyond) if s > 0 else max(raw, beyond)), "retest"
                stop = widen_stop(st.side, fill, wider, st.atr, basis, v["strategy"], v["risk"], costs, None)
                want = plan_trade(st, v["risk"], costs, PCFG["maintenance_margin"][st.symbol],
                                  PCFG["max_leverage"][st.symbol], basis=basis, spread_frac=None, price=fill,
                                  stop=stop, maker_entry=d.plan.maker)
                assert d.plan == want, (desk, name, d.trigger_id)
                if st.target is not None:
                    assert s * (st.target - want.fill) / abs(want.fill - want.stop) >= v["strategy"]["min_rr"]
                seen[kind] += 1
                seen["stop moved at the fill"] += s * (raw - want.stop) > 0
    assert seen["market"] >= 20 and seen["retest"] >= 2 and seen["stop moved at the fill"] >= 2, seen


def test_the_cost_floor_widens_a_tight_15m_stop_and_plan_trade_then_passes(run):
    """Revision 2.1: a 15m stop the noise floors alone would allow is too tight for the costs; the cost
    floor moves it out instead of rejecting it, and plan_trade then passes at the default costs."""
    v, costs = VCFG["base"], PCFG["costs"]
    seen = Counter()
    for now, (setups, snaps, _) in sorted(run.boundaries.items()):
        for st in setups:
            if st.kind in SWING_TFS:
                continue                         # a long-hold setup has its own stop and no 15m one
            snap = snaps[st.symbol]
            s, price, stop = sign(st.side), snap.price, st.stops["15m"]
            floor = stop_floor(price, st.atr, "15m", v["strategy"], v["risk"], costs, snap.spread_frac)
            noise = max(v["risk"]["min_stop_pct"] * price, v["strategy"]["stop_min_atr"] * st.atr)
            assert s * (price - stop) >= floor * (1 - 1e-12), (now, st.trigger_id)     # never inside it
            if not (floor > noise * (1 + 1e-9) and s * (price - stop) <= floor * (1 + 1e-9)):
                continue                         # a structural stop, or one the noise floor set
            mmr, lev = PCFG["maintenance_margin"][st.symbol], PCFG["max_leverage"][st.symbol]
            tight = price - s * noise
            refused = plan_trade(st, v["risk"], costs, mmr, lev, basis="15m", spread_frac=snap.spread_frac,
                                 stop=tight)
            assert isinstance(refused, Reject) and refused.code == "cost", (now, st.trigger_id, refused)
            wide = widen_stop(st.side, price, tight, st.atr, "15m", v["strategy"], v["risk"], costs,
                              snap.spread_frac)
            assert wide == pytest.approx(stop, rel=1e-12), (now, st.trigger_id)
            plan = plan_trade(st, v["risk"], costs, mmr, lev, basis="15m", spread_frac=snap.spread_frac, stop=wide)
            assert isinstance(plan, Plan) and plan.cost_r <= v["risk"]["max_cost_share"], (now, st.trigger_id)
            seen[st.symbol] += 1
    assert sum(seen.values()) >= 10 and {"BTC", "ETH"} <= set(seen), seen
    assert not any(d.code == "cost" for desk in ("main", "ref") for d in run.journal[desk]["base"])


def test_volume_z_scores_the_15_minutes_that_end_at_the_decision(run):
    differs = 0
    for (now, sym), (got, want, older) in sorted(run.volume.items()):
        assert got is not None and want is not None, (now, sym)
        assert got == pytest.approx(want, rel=1e-9, abs=1e-9), (now, sym)
        differs += older is None or abs(older - got) > 1e-6
    assert len(run.volume) >= 100
    assert differs >= 0.9 * len(run.volume)      # an older window would show: the check can tell them apart


def test_the_extension_is_signed_in_hourly_atrs_from_the_24h_vwap(run):
    """ext_atr = s x (price - vwap_24h) / ATR(1h): only a run in the trade's own direction is extended. Its
    score penalty starts above 1.5, its blocker above max_extension_atr; the far side of the VWAP is neither."""
    cap = float(PCFG["strategy"].get("max_extension_atr", 2.5))
    seen = Counter()
    for now, (setups, snaps, _) in sorted(run.boundaries.items()):
        for st in setups:
            snap = snaps[st.symbol]
            ext = st.features["ext_atr"]
            assert ext == pytest.approx(sign(st.side) * (snap.price - snap.vwap_24h) / snap.atr["1h"], rel=1e-12)
            where = "above" if st.side == "long" else "below"
            penalised = any(f"already {ext:.1f} hourly ATRs {where} the 24h VWAP" in r for r in st.reasons)
            assert penalised == (ext > EXT_PENALTY_ATR), (now, st.trigger_id, ext)
            assert ("extension" in st.blockers) == (ext > cap), (now, st.trigger_id, ext)
            if ext > cap:
                assert st.blockers["extension"] == f"too extended: {ext:.1f} hourly ATRs {where} the 24h VWAP"
                seen["blocked"] += 1
            if ext < 0:
                seen["far side"] += 1
                seen["an unsigned rule would penalise"] += abs(ext) > EXT_PENALTY_ATR
            seen["penalised"] += penalised
    assert seen["far side"] >= 5 and seen["an unsigned rule would penalise"] >= 1, seen
    assert seen["blocked"] >= 1 and seen["penalised"] > seen["blocked"], seen


def test_stats_summarize_reads_the_closed_trades_from_the_store(run):
    store = PerpsStore(run.path)
    totals = Counter()
    try:
        for name in BOOKS:
            rows = store.trades(variant=name)
            mem = sorted(run.closes["main"][name], key=lambda c: (c.closed_at, c.piece, c.id))
            assert [(c.id, c.piece, c.reason, c.net) for c in rows] == [(c.id, c.piece, c.reason, c.net) for c in mem]
            summary = summarize(rows, PCFG["risk"]["starting_equity"], PCFG["timezone"])
            last = {}
            for c in rows:
                last[c.id] = c
            done = {pid: c for pid, c in last.items() if not c.partial}
            assert summary["trades"] == len(done)
            assert summary["liquidations"] == sum(1 for c in done.values() if c.reason == "liquidation")
            assert summary["net"] == pytest.approx(math.fsum(c.net for c in rows if c.id in done), abs=1e-9)
            for code, n in Counter(c.reason for c in rows if c.id in done).items():
                assert summary["by_reason"][code]["n"] == n
            totals["trades"] += summary["trades"]
            totals["liquidations"] += summary["liquidations"]
            totals["stops"] += sum(1 for c in done.values() if c.reason in STOP_REASONS)
            totals["open"] += len({c.id for c in rows} - set(done))
    finally:
        store.close()
    assert totals["trades"] >= 12 and totals["liquidations"] >= 6 and totals["stops"] >= 3, totals
