"""Live and backtest parity across the perps modules (docs/PERPS_SPEC.md section 8).

One synthetic market is fed to the desk two ways:

* live (6.21): every timeframe seeded from the candles REST returns at the start (later candles, an
  overlapping page and the forming candle included: the seam keeps them out), the 1m bars from the seam to
  the start replayed, then every trade streamed through BarStore.on_trade with a flush at minute end +
  grace, expiries every second, the waiting entries cancelled at the start of every blackout minute
  (before its trades fill) and one decision run per boundary after the flush. A trade that comes a
  whole minute or more after the last minute with trades is held, as the hub holds it (6.14): SETTLE_S
  after its minute began the venue's bars are replayed, the silent minutes go to clear_gap (on_empty) and
  only then do the held trades go out;
* backtest (6.18): every timeframe seeded from its own history, the warm-up 1m bars, then the 1m bars
  replayed minute by minute (steps 1b to 5), a minute the file shows empty going to clear_gap.

From the seam on, both must build the same closed bars on every timeframe and the same readiness, and give
the same Snapshots, Setups and Decisions for the same books. A decision is made as of the end of its
decision bar however late it is computed: a bar whose last minute traded nothing closes when clear_gap
confirms that minute empty (live, after the boundary's run) and is decided then, as of its end, in a batch
of its own, which the backtest mirrors. Later data never changes an earlier result, the same input twice
gives the same journal, and the order the coins are fed in never changes decide_all.

The market is deterministic (seeded random, no network, no clock): each minute trades only at its open,
its two extremes and its close, with sizes that are whole multiples of a power of two, so the bar built
from the trades is bit for bit the bar the backtest replays, and a tick sees the extremes a bar check sees.
Where the spec leaves the live timing open, the drivers follow the reading that keeps parity; the report
of this build lists those readings as deviations.
"""
from __future__ import annotations

import bisect
import copy
import math
import random
from collections import deque
from dataclasses import dataclass, fields, replace
from datetime import datetime, timedelta, timezone
from functools import cache

from ctmc.perps.bars import BarStore, align, resample, tf_end
from ctmc.perps.book import Book, ShadowBook, decide_all
from ctmc.perps.config import perps_section_config, variant_config
from ctmc.perps.events import REAL_SOURCES, EventCalendar
from ctmc.perps.features import InputState, build_snapshot, exit_inputs, readiness, snapshot_inputs
from ctmc.perps.feeds.hub import SETTLE_S
from ctmc.perps.indicators import VolumeBaseline, atr, rolling_volume, trend_state
from ctmc.perps.models import TF_SECONDS, TIMEFRAMES, Bar, ExitInputs, MarketCtx, Trade
from ctmc.perps.signals import Strategy

PCFG = perps_section_config({})
SYMBOLS = tuple(PCFG["symbols"])                 # config order: BTC, ETH, SOL
BOOKS = tuple(PCFG["variants"])                  # all 15 books
VENUE = "binance"
GRACE = float(PCFG["grace_s"])
DECISION_TF = PCFG["decision_tf"]
STEP = TF_SECONDS[DECISION_TF]
MAX_DELAY = float(PCFG["decision_max_delay_s"])
TICK = PCFG["strategy"]["tick"]
SEEDED = ("5m", "15m", "30m", "1h", "4h", "1d")  # 6.18: each from its own history; 10m from 5m; 1w, 1M from 1d
CANCELLED = "event window opened: entry cancelled"      # Book.cancel_entries' default sentence (6.11)
# How many decision bars later a boundary is recomputed from the store of that moment, snapshots and setups
# alike. features, signals and levels cut every read at the decision time before they take a tail, so bars
# stored after it never shorten a window. One bar later is the closest call; the larger lags run every third
# boundary to keep the run short, and 11 bars (55 minutes) is as late as the 1500 1m bars the store keeps
# allow: the 24h change reads the bar from 24 hours before the decision, which a later store has forgotten.
RECHECK_LAGS = (1, 6, 11)
TZ = PCFG["volume_baseline"]["tz"] or PCFG["timezone"]   # the zone of the volume baseline's slots (6.7)


def _utc(y: int, mo: int, d: int, h: int = 0, mi: int = 0) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp())


U = _utc(2025, 11, 11)              # the seam: 00:00 UTC on the day before the first replayed day (Tuesday)
S = _utc(2025, 11, 12, 13)          # Wednesday 13:00 UTC (08:00 New York): the hub starts, the replay starts
E = S + 90 * 60                     # 14:30 UTC: the last decision boundary
BOUNDARIES = tuple(range(S + STEP, E + 1, STEP))   # 13:05 ... 14:30; 13:25-13:50 is a fixed event window
LAST_BAR = S - 3600                 # live: the engine had handled every minute before 12:00 and held nothing
CUT = S + 60 * 60                   # 14:00: the other run draws every minute from here from another seed
FALL_BACK = _utc(2025, 11, 2, 9)    # 02:00 PDT became 01:00 PST: the volume baseline's slots are local
FLIPPED = tuple(reversed(SYMBOLS))  # ... and is fed the coins in the opposite order
FEW = tuple(b for b in BOOKS if b in {"base", "loose", "retest", "fixed10", "scale", "flat_events"})
THIN_BOOKS = ("base", "loose")

# --- the synthetic market ----------------------------------------------------------------------------

SEED_COUNTS = {"5m": 3000, "15m": 400, "30m": 300, "1h": 300, "4h": 300, "1d": 800}
THIN_COUNTS = {"5m": 400, "15m": 120, "30m": 60, "1h": 100, "4h": 40, "1d": 60}   # too little history
P_U = {"BTC": 90000.0, "ETH": 3200.0, "SOL": 150.0}          # placeholder prices at the seam
VOL = {"BTC": 0.0006, "ETH": 0.0008, "SOL": 0.0010}          # log volatility per minute
TREND = {"BTC": 0.12, "ETH": -0.10, "SOL": 0.04}             # seed drift per bar, as a share of its volatility
UNIT = {"BTC": 2.0 ** -8, "ETH": 2.0 ** -6, "SOL": 2.0 ** -2}   # every size is a whole number of units
OFFSETS = (0, 6, 14, 21, 29, 37, 44, 52)                     # seconds into its minute of each of 8 trades
# (start, drift per minute as a share of volatility, volatility x, size x, share of taker buys)
SHAPE = {
    "BTC": ((U, 0.06, 1.0, 1.0, 0.5),                # the seam day: an uptrend
            (S - 14 * 3600, -0.03, 0.9, 0.9, 0.48),  # a night pullback toward the 24h VWAP
            (S - 5 * 3600, 0.07, 1.0, 1.1, 0.56),    # the trend resumes
            (S - 3600, 0.0, 0.7, 0.8, 0.5),          # a quiet hour under the highs
            (S + 55 * 60, 0.7, 1.2, 2.5, 0.68),      # 13:55-14:20: the breakout, on volume and taker buying
            (S + 80 * 60, -2.0, 1.2, 1.5, 0.35)),    # 14:20: a flush through the trailing stops
    "ETH": ((U, -0.06, 1.0, 1.0, 0.5),
            (S - 14 * 3600, 0.03, 0.9, 0.9, 0.52),
            (S - 5 * 3600, -0.07, 1.0, 1.1, 0.44),
            (S - 3600, 0.0, 0.7, 0.8, 0.5),
            (S + 55 * 60, -0.7, 1.3, 2.5, 0.32),     # the breakdown
            (S + 75 * 60, 0.1, 1.0, 1.0, 0.5)),
    "SOL": ((U, 0.03, 1.0, 1.0, 0.5),
            (S - 14 * 3600, -0.02, 1.0, 1.0, 0.5),
            (S - 5 * 3600, 0.05, 1.0, 1.0, 0.55),
            (S + 20 * 60, 0.6, 1.2, 2.0, 0.65),      # a pop inside the 08:25-08:50 New York window
            (S + 40 * 60, 0.0, 1.0, 1.0, 0.5)),
}
# Minutes the venue confirmed had no trades (clear_gap) and minutes lost without a word (a real gap).
EMPTY = {"BTC": frozenset({U + 6 * 3600 + 17 * 60, S + 42 * 60}),   # 06:17 in the warm-up, 13:42
         "ETH": frozenset(),
         "SOL": frozenset({S + 69 * 60})}                          # 14:09: the last minute of a decision bar
LOST = {"BTC": frozenset(),
        "ETH": frozenset({S + 81 * 60}),                           # 14:21: stale "gap" at 14:25 and 14:30
        "SOL": frozenset({U + 18 * 3600 + 30 * 60})}               # 18:30 in the warm-up
SETTLED = {sym: (float(S - 5 * 3600), 0.0001, 8.0) for sym in SYMBOLS}   # the 08:00 UTC settlement
OI_BASE = {"BTC": 80000.0, "ETH": 900000.0, "SOL": 4000000.0}
OI_DRIFT = {"BTC": 0.0015, "ETH": 0.0010, "SOL": -0.0005}


def _places(tick: float) -> int:
    return max(0, -math.floor(math.log10(tick) + 1e-9))


def _px(x: float, sym: str) -> float:
    """A price on the symbol's tick, printed the way a trader writes it."""
    tick = TICK[sym]
    return round(round(x / tick) * tick, _places(tick))


def _oi(sym: str, ts: int) -> float:
    return round(OI_BASE[sym] * (1.0 + OI_DRIFT[sym] * ((ts - S) // STEP)), 2)


@dataclass(frozen=True)
class Market:
    seeds: dict          # symbol -> tf -> closed bars ending at or before U (the backtest's history files)
    candles: dict        # symbol -> tf -> what REST returns at S: seeds, overlap, later bars, forming bar
    minutes: dict        # symbol -> minute -> (1m bar, its 8 trades)
    empty: dict
    lost: dict


def _seed_series(sym: str, tf: str, n: int, rng: random.Random) -> list[Bar]:
    """n closed bars ending exactly at the seam, drawn backwards from the seam price so every timeframe
    agrees on the price at U."""
    step = TF_SECONDS[tf]
    minutes = step // 60
    vol = VOL[sym] * math.sqrt(minutes)
    closes = [P_U[sym]]
    for _ in range(n):
        closes.append(closes[-1] * math.exp(-TREND[sym] * vol - vol * rng.gauss(0.0, 1.0)))
    closes.reverse()                                  # closes[0] opens the first bar
    out = []
    for i in range(n):
        o, c = _px(closes[i], sym), _px(closes[i + 1], sym)
        h = _px(max(o, c) * math.exp(0.5 * vol * abs(rng.gauss(0.0, 1.0))), sym)
        lo = _px(min(o, c) * math.exp(-0.5 * vol * abs(rng.gauss(0.0, 1.0))), sym)
        units = minutes * (120 + int(rng.random() * 160))
        v = units * UNIT[sym]
        buy = int(units * (0.4 + 0.2 * rng.random())) * UNIT[sym]
        out.append(Bar(U - (n - i) * step, o, h, lo, c, v, buy, None, True, VENUE))
    return out


def _segment(sym: str, t: int) -> tuple:
    shape = SHAPE[sym]
    i = bisect.bisect_right([seg[0] for seg in shape], t) - 1
    return shape[max(i, 0)][1:]


def _bar_of(t: int, trades: list[Trade]) -> Bar:
    """The 1m bar these trades make, summed in the order BarStore.on_trade sums them."""
    v = trades[0].sz
    buy = trades[0].sz if trades[0].side == "long" else 0.0
    for tr in trades[1:]:
        v += tr.sz
        buy += tr.sz if tr.side == "long" else 0.0
    return Bar(t, trades[0].px, max(tr.px for tr in trades), min(tr.px for tr in trades), trades[-1].px,
               v, buy, len(trades), True, VENUE)


def _minute(sym: str, t: int, o: float, rng: random.Random) -> tuple[Bar, tuple[Trade, ...]]:
    """One minute that opens at the previous close and trades at its open, both extremes (down first on
    a green bar, up first on a red one) and its close."""
    drift, vmult, smult, pbuy = _segment(sym, t)
    vol = VOL[sym] * vmult
    c = _px(o * math.exp(drift * vol + vol * rng.gauss(0.0, 1.0)), sym)
    hi = _px(max(o, c) * math.exp(0.4 * vol * abs(rng.gauss(0.0, 1.0))), sym)
    lo = _px(min(o, c) * math.exp(-0.4 * vol * abs(rng.gauss(0.0, 1.0))), sym)
    first, second = (lo, hi) if c >= o else (hi, lo)
    trades = []
    for off, px in zip(OFFSETS, (o, o, first, first, second, second, c, c), strict=True):
        units = 1 + int(rng.random() * 48 * smult)
        side = "long" if rng.random() < pbuy else "short"
        trades.append(Trade(float(t + off), px, units * UNIT[sym], side, VENUE))
    return _bar_of(t, trades), tuple(trades)


def market(tag: str = "main", cut: int | None = None) -> Market:
    """The deterministic market, built once per (tag, cut). With `cut`, every minute from `cut` on is
    drawn from another seed: the same past, a different future."""
    return _market(tag, cut)


@cache
def _market(tag: str, cut: int | None) -> Market:
    minutes = {sym: _tape(sym, cut) for sym in SYMBOLS}
    return Market(_seeds(tag), _candles(tag), minutes, EMPTY, LOST)


@cache
def _seeds(tag: str) -> dict:
    counts = THIN_COUNTS if tag == "thin" else SEED_COUNTS
    out = {}
    for sym in SYMBOLS:
        rng = random.Random(f"parity:{tag}:{sym}:seeds")
        out[sym] = {tf: _seed_series(sym, tf, counts[tf], rng) for tf in SEEDED}
    return out


@cache
def _tape(sym: str, cut: int | None) -> dict:
    """One coin's minutes from the seam to the end, {minute: (1m bar, its trades)}; with `cut`, the same
    minutes before it and every one from it drawn from another seed. Every scenario trades this tape."""
    if cut is None:
        rows, start, rng = {}, U, random.Random(f"parity:main:{sym}:chain")
    else:
        rows = {t: item for t, item in _tape(sym, None).items() if t < cut}
        start, rng = cut, random.Random(f"parity:future:{sym}")
    o = rows[max(rows)][0].c if rows else P_U[sym]
    for t in range(start, E, 60):
        if t in EMPTY[sym] or t in LOST[sym]:
            continue
        rows[t] = _minute(sym, t, o, rng)
        o = rows[t][0].c
    return rows


@cache
def _candles(tag: str) -> dict:
    """What REST returns at S: the seeds, a page that overlaps them (1h), the bars since the seam and the
    forming bar."""
    out = {}
    for sym in SYMBOLS:
        tape = _tape(sym, None)
        warm = [tape[t][0] for t in sorted(tape) if t < S]
        last = warm[-1].c
        out[sym] = {}
        for tf in SEEDED:
            seeds = _seeds(tag)[sym][tf]
            overlap = seeds[-2:] if tf == "1h" else []
            forming = Bar(align(S, tf), last, last, last, last, 0.0, 0.0, 0, False, VENUE)
            out[sym][tf] = seeds + overlap + resample(warm, tf) + [forming]
    return out


# --- one desk ----------------------------------------------------------------------------------------

def _no_clock():
    raise AssertionError("pure code read the wall clock")


def _baseline() -> VolumeBaseline:
    vb = PCFG["volume_baseline"]
    return VolumeBaseline(vb["tz"] or PCFG["timezone"], vb["weekday_samples"], vb["weekend_samples"],
                          vb["min_samples"])


def _last_end(store: BarStore, sym: str, tf: str) -> int | None:
    last = store.closed(sym, tf, 1)
    return tf_end(last[0].t, tf) if last else None


class Desk:
    """One desk: the BarStore, the volume baselines, the input state, the books, the shadow run and the
    strategy, plus a journal of everything they did in the order it happened."""

    def __init__(self, ctx_source: str, books: tuple[str, ...] = BOOKS) -> None:
        self.store = BarStore(SYMBOLS, venue=VENUE)
        self.baseline = {sym: _baseline() for sym in SYMBOLS}
        self.state = InputState(venue=VENUE)
        self.state.settled = dict(SETTLED)
        self.state.ctx = {sym: deque(maxlen=25) for sym in SYMBOLS}     # 2 hours of 5-minute samples
        self.ctx_source = ctx_source
        self.books = [Book(variant_config(PCFG, name), PCFG, store=None, clock=_no_clock) for name in books]
        self.shadow = ShadowBook(PCFG, self.books)
        self.strategy = Strategy(PCFG["strategy"], PCFG["risk"], PCFG["costs"], DECISION_TF, tz=TZ)
        self.calendar = EventCalendar(PCFG["events"])
        self.journal: list[tuple] = []          # (book, symbol, kind, object)
        self.shadow_out: list = []
        self.minute_states: dict[int, dict] = {}    # minute -> the event state as of its start
        self.points: dict[int, dict] = {}       # boundary -> what its decision runs saw and did
        self.rechecks: dict[int, dict] = {lag: {} for lag in RECHECK_LAGS}   # lag -> boundary -> (snaps, setups)
        self.rechecked: set[int] = set()        # the times the rechecks ran
        self.waiting: dict[str, int] = {}       # symbol -> the boundary whose decision waits for its bar
        self.gap_closed: dict[str, int] = {}    # symbol -> the end of the last decision bar clear_gap closed
        self.late_runs: list[tuple] = []        # (when, boundary, symbol): decisions run after the boundary's
        self.at_open: dict[tuple, tuple] = {}   # (boundary, symbol) -> (snapshot, setups) once its minute began
        self.seeded: dict = {}

    # -- seeding --

    def seed(self, sym: str, by_tf: dict, order: tuple[str, ...]) -> None:
        for tf in order:
            self.store.seed(sym, tf, by_tf[tf], until=U)
        self.store.seed(sym, "10m", resample(by_tf["5m"], "10m", until=U), until=U)
        # the seeded 5m bars feed the volume baseline in order, as every closed 5m bar does later
        bars = [b for b in by_tf["5m"] if b.closed and tf_end(b.t, "5m") <= U]
        for i in range(2, len(bars)):
            found = rolling_volume(bars[i - 2:i + 1])
            if found is not None:
                self.baseline[sym].add(*found)

    def note_seeded(self) -> None:
        for sym in SYMBOLS:
            snap = build_snapshot(sym, U, self.store, PCFG, self.baseline[sym])
            self.seeded[sym] = {"bars": {tf: tuple(self.store.closed(sym, tf)) for tf in TIMEFRAMES},
                                "ready": readiness(self.store, sym, PCFG, self.baseline[sym], now=U),
                                "trend_1w": snap.trends["1w"], "seam": self.store.series(sym, "1w").current}

    def prefill_ctx(self) -> None:
        for t in range(S - 3600, S + 1, STEP):
            self.add_ctx(t)

    def add_ctx(self, t: int) -> None:
        for sym in SYMBOLS:
            self.state.ctx[sym].append(MarketCtx(sym, float(t), self.ctx_source, open_interest=_oi(sym, t)))

    # -- the steps shared by live and the backtest --

    def warm(self, sym: str, t: int, mk: Market, books: bool) -> None:
        """A replayed 1m bar before the start: the BarStore and the baseline (and, live, the books, which
        hold nothing yet)."""
        item = mk.minutes[sym].get(t)
        if item is None:
            if t in mk.empty[sym]:
                self.clear(sym, t, t + 60, books=books)
            return
        bar = item[0]
        if books:
            self.fill(sym, bar.o, t, bar)
        self.closed(sym, self.store.on_bar_1m(sym, bar), books=books, exits=False)

    def clear(self, sym: str, start: int, end: int, books: bool = True) -> None:
        """The venue confirmed [start, end) had no trades (live: on_empty after the hub's backfill; a
        backtest: a complete file without those minutes). clear_gap closes the periods those minutes
        completed (6.1), and what it closed is routed like any other closed bar."""
        out = self.store.clear_gap(sym, start, end)
        for b in out.get(DECISION_TF, ()):
            self.gap_closed[sym] = tf_end(b.t, DECISION_TF)
        self.closed(sym, out, books=books)

    def closed(self, sym: str, out: dict, books: bool = True, exits: bool = True) -> None:
        """Bars a BarStore call closed: 5m feeds the baseline, 15m re-arms ids (6.18 step 3); then every
        book and the shadow run see each 1m bar with its exit inputs (step 4)."""
        for b in out.get("5m", ()):
            tail = self.store.closed(sym, "5m", 3)
            assert tail[-1].t == b.t
            found = rolling_volume(tail)
            if found is not None:
                self.baseline[sym].add(*found)
        if not books:
            return
        for b in out.get("15m", ()):
            atr_15m = atr(self.store.closed(sym, "15m", 141), 14)
            for book in self.books:
                book.rearm(sym, b.c, atr_15m, tf_end(b.t, "15m"))
        for bar in out.get("1m", ()):
            if exits:
                event = self.calendar.state(bar.t + 60, None)
                in_event = event["blackout"] is True and event["source"] in REAL_SOURCES
                xin = exit_inputs(self.store, sym, event, pcfg=PCFG)
            else:                                   # the warm-up: no book holds anything yet
                assert all(not b.broker.positions and not b.pending for b in self.books)
                in_event, xin = False, ExitInputs()
            for book in self.books:
                for trade in book.on_bar_1m(sym, bar, xin, in_event):
                    self.journal.append((book.name, sym, "closed", copy.deepcopy(trade)))
            self.shadow_out.extend(copy.deepcopy(self.shadow.on_bar_1m(sym, bar, xin, in_event)))

    def minute_state(self, minute: int) -> dict:
        """The event state as of a minute's start: its blackout cancels the waiting entries and its real
        window sets the fills' in_event (6.18 steps 1b and 2, 6.21)."""
        state = self.minute_states.get(minute)
        if state is None:
            state = self.minute_states[minute] = self.calendar.state(minute, None)
        return state

    def cancel(self, minute: int) -> None:
        """While the event state is a blackout (any source; an unknown state counts as one, 6.6), every
        book's cancel_entries runs before the minute's fills, so an entry queued before a window opened
        never fills inside it (6.11)."""
        if self.minute_state(minute).get("blackout") is False:
            return
        for book in self.books:
            for d in book.cancel_entries(minute):
                self.journal.append((book.name, d.symbol, "decision", copy.deepcopy(d)))

    def fill(self, sym: str, px: float, ts: float, bar: Bar | None = None) -> None:
        state = self.minute_state(int(ts) // 60 * 60)
        in_event = state["blackout"] is True and state["source"] in REAL_SOURCES
        for book in self.books:
            res = book.fill_pending(sym, px, ts, bar=bar, in_event=in_event)
            for d in res.decisions:
                self.journal.append((book.name, sym, "decision", copy.deepcopy(d)))
            for pos in res.opened:
                self.journal.append((book.name, sym, "opened", copy.deepcopy(pos)))
            for trade in res.closed:
                self.journal.append((book.name, sym, "closed", copy.deepcopy(trade)))
        self.shadow_out.extend(copy.deepcopy(self.shadow.fill_pending(sym, px, ts, bar=bar, in_event=in_event)))

    def tick(self, sym: str, px: float, ts: float) -> None:
        for book in self.books:
            for trade in book.on_tick(sym, px, px, ts, False):
                self.journal.append((book.name, sym, "closed", copy.deepcopy(trade)))

    def expire(self, now: float) -> None:
        for book in self.books:
            if book.pending:
                for d in book.expire_pending(now):
                    self.journal.append((book.name, d.symbol, "decision", copy.deepcopy(d)))

    def decide(self, now: int, order: tuple[str, ...]) -> None:
        """The decision run of the boundary `now` (6.21): one batch of the symbols whose decision bar closed
        at `now`. Every other symbol waits for its bar: one may still close within decision_max_delay_s
        (live, when the hub's backfill confirms its last minutes empty) and is then decided in a batch of
        its own, as of `now`. A bar that clear_gap closed waits for that batch in a backtest as well, so
        both paths batch it alike."""
        self.add_ctx(now)
        self.points[now] = {"snaps": {}, "inputs": {}, "setups": [], "skips": [], "decide": [], "ready": {},
                            "tails": {}, "gaps": {}}
        batch = []
        for sym in order:
            if _last_end(self.store, sym, DECISION_TF) == now and self.gap_closed.get(sym) != now:
                batch.append(sym)
            else:
                self.waiting[sym] = now
        self._run(now, batch)

    def late(self, at: float, sym: str) -> None:
        """Decide a waiting symbol whose decision bar has closed since its boundary's run, as of that bar's
        end however late this is, in a batch of its own."""
        then = self.waiting.get(sym)
        if then is None or _last_end(self.store, sym, DECISION_TF) != then:
            return
        assert at - then <= MAX_DELAY, "a decision bar that closed too late was decided"
        del self.waiting[sym]
        self.late_runs.append((at, then, sym))
        self._run(then, [sym])

    def give_up(self, then: int) -> None:
        """decision_max_delay_s after the boundary `then`: every book journals each symbol whose decision
        bar has still not closed as replayed (6.21)."""
        point = self.points.get(then)
        for sym, b in list(self.waiting.items()):
            if b != then:
                continue
            del self.waiting[sym]
            self._note(point, sym, then)
            for book in self.books:
                d = book.note_skip(sym, then, "replayed", "decision bar too old: no entries")
                point["skips"].append(copy.deepcopy(d))
                self.journal.append((book.name, sym, "decision", copy.deepcopy(d)))

    def _note(self, point: dict, sym: str, now: int) -> None:
        """What the store says about `sym` when it is decided or skipped: readiness as of `now`, the last
        closed bars and the recent gaps as they stand (no bar from after `now` may be among them)."""
        point["ready"][sym] = readiness(self.store, sym, PCFG, self.baseline[sym], now=now)
        point["tails"][sym] = {tf: tuple(self.store.closed(sym, tf, 3)) for tf in TIMEFRAMES}
        point["gaps"][sym] = self.store.gaps(sym, now - 3 * 3600)

    def _run(self, now: int, batch: list[str]) -> None:
        """One batch as of the boundary `now`: snapshots, evaluate, decide_all and the shadow run."""
        point = self.points[now]
        self.state.events = self.calendar.state(now, None)
        snaps, setups = {}, []
        for sym in batch:
            self._note(point, sym, now)
            kw = snapshot_inputs(self.state, sym, now, PCFG)
            snaps[sym] = build_snapshot(sym, now, self.store, PCFG, self.baseline[sym], **kw)
            point["inputs"][sym] = copy.deepcopy(kw)
            setups.extend(self.strategy.evaluate(snaps[sym], self.store))
        point["snaps"].update(copy.deepcopy(snaps))
        point["setups"].extend(copy.deepcopy(setups))
        decisions = decide_all(self.books, setups, snaps, now, SYMBOLS)
        point["decide"].extend(copy.deepcopy(decisions))
        for d in decisions:
            self.journal.append((d.variant, d.symbol, "decision", copy.deepcopy(d)))
        for setup in setups:
            self.shadow.consider(setup, snaps[setup.symbol], now)

    def recheck_at_open(self, b: int, sym: str) -> None:
        """Recompute `sym`'s decision of the boundary `b` just after its first trade of minute b went into the
        store: the forming minute opened exactly at the decision time, so it is not yet known then."""
        point = self.points.get(b)
        if point is None or sym not in point["inputs"] or (b, sym) in self.at_open:
            return
        assert self.store.series(sym, "1m").current.t == b
        snap = build_snapshot(sym, b, self.store, PCFG, self.baseline[sym], **point["inputs"][sym])
        self.at_open[(b, sym)] = (snap, self.strategy.evaluate(snap, self.store))

    def recheck(self, now: int) -> None:
        """Recompute the boundaries RECHECK_LAGS decision bars before `now` from the store and baselines of
        this moment, with the inputs those boundaries were given: snapshots and setups."""
        self.rechecked.add(now)
        for lag, rows in self.rechecks.items():
            then = now - lag * STEP
            point = self.points.get(then)
            if point is None or (lag > 1 and (then - S) % (3 * STEP)):
                continue                        # past one bar, every third boundary is enough
            snaps = {sym: build_snapshot(sym, then, self.store, PCFG, self.baseline[sym], **kw)
                     for sym, kw in point["inputs"].items()}
            setups = [st for sym in point["inputs"] for st in self.strategy.evaluate(snaps[sym], self.store)]
            rows[then] = (snaps, setups)


# --- the two drivers ---------------------------------------------------------------------------------

def _runs(minutes: list[int]) -> list[tuple[int, int]]:
    """Consecutive whole minutes as [start, end) ranges, as the hub passes them to on_empty."""
    out: list[tuple[int, int]] = []
    for m in minutes:
        if out and out[-1][1] == m:
            out[-1] = (out[-1][0], m + 60)
        else:
            out.append((m, m + 60))
    return out


def run_live(tag: str = "main", end: int = E, books: tuple[str, ...] = BOOKS, check: bool = False) -> Desk:
    """6.21: seed from the candles, replay the 1m bars to the start, then the hub."""
    mk = market(tag)
    desk = Desk(VENUE, books)
    for sym in SYMBOLS:
        desk.seed(sym, mk.candles[sym], tuple(reversed(SEEDED)))        # REST pages come back in any order
    desk.note_seeded()
    for t in range(U, S, 60):           # the replay: steps 1-4, no decisions; the books only after LAST_BAR
        for sym in SYMBOLS:
            desk.warm(sym, t, mk, books=t >= LAST_BAR)
    desk.prefill_ctx()
    events = []
    for i, sym in enumerate(SYMBOLS):
        mark = None                                     # the hub's last minute with trades delivered
        for t in range(S, end, 60):
            item = mk.minutes[sym].get(t)
            if item is None:
                continue
            # 6.14: a trade a whole minute or more after the last delivered minute is held until the venue's
            # bars for the minutes between are in, SETTLE_S after its own minute began; lost minutes keep the
            # simple reading (the trades go out at once and the minute stays a gap)
            hold = (mark is not None and t - mark >= 120
                    and all(m in mk.empty[sym] for m in range(mark + 60, t, 60)))
            held = []
            for j, trade in enumerate(item[1]):
                # the first trade of a boundary minute reaches us after the decision run at boundary + grace
                recv = trade.ts + (GRACE + 0.5 if j == 0 and t % STEP == 0 else 0.0)
                if hold and recv < t + SETTLE_S:
                    held.append((trade, recv))
                else:
                    events.append((recv, 3, i, j, "trade", sym, (trade, recv)))
            if hold:
                events.append((t + SETTLE_S, 4, i, 0, "backfill", sym, (mark, t, held)))
            mark = t
    for t in range(S, end, 60):
        events.append((t, 0, 0, 0, "minute", None, t))      # a blackout minute cancels before its trades
        events.append((t + 60 + GRACE, 1, 0, 0, "flush", None, t + 60 + GRACE))
    for b in BOUNDARIES:
        if b <= end:
            events.append((b + GRACE, 2, 0, 0, "decide", None, b))
            events.append((b + MAX_DELAY, 9, 0, 0, "deadline", None, b))
    events.sort(key=lambda e: e[:4])

    def deliver(sym: str, trade: Trade, recv: float) -> None:
        minute = int(trade.ts) // 60 * 60
        desk.closed(sym, desk.store.on_trade(sym, trade, recv_ts=recv))
        desk.state.last_trade_ts[sym] = trade.ts
        desk.fill(sym, trade.px, trade.ts)
        desk.tick(sym, trade.px, trade.ts)
        if check and minute % STEP == 0:
            desk.recheck_at_open(minute, sym)
            if minute not in desk.rechecked:
                desk.recheck(minute)                                  # with a forming bar in the store

    k = 0
    for second in range(S, end + int(MAX_DELAY) + 2):
        desk.expire(second)                                            # step(): every second
        while k < len(events) and events[k][0] < second + 1:
            recv, _, _, _, kind, sym, item = events[k]
            k += 1
            if kind == "minute":
                desk.cancel(item)
            elif kind == "flush":
                for s in SYMBOLS:
                    desk.closed(s, desk.store.flush(s, item, grace_s=GRACE))
            elif kind == "decide":
                desk.decide(item, SYMBOLS)
            elif kind == "deadline":
                desk.give_up(item)
            elif kind == "backfill":                                   # the hub's _filled, then _release
                start, upto, held = item
                rows = mk.minutes[sym]
                for t in range(start, upto, 60):                       # the venue's bars: the store has them
                    if t in rows:
                        desk.closed(sym, desk.store.on_bar_1m(sym, rows[t][0]))
                for a, b in _runs([t for t in range(start, upto, 60) if t not in rows]):
                    desk.clear(sym, a, b)                              # on_empty
                desk.late(recv, sym)            # a decision bar this closed is decided before the trades go out
                for trade, r in held:
                    deliver(sym, trade, r)
            else:
                deliver(sym, *item)
    if check:
        desk.recheck(end)                                              # the last boundary has no next minute
    return desk


def run_backtest(tag: str = "main", order: tuple[str, ...] = SYMBOLS, cut: int | None = None, end: int = E,
                 books: tuple[str, ...] = BOOKS, check: bool = False) -> Desk:
    """6.18: seed each timeframe from its own history, warm up to the start, then replay minute by minute."""
    mk = market(tag, cut)
    desk = Desk("history", books)
    for sym in order:
        desk.seed(sym, mk.seeds[sym], SEEDED)
    desk.note_seeded()
    for t in range(U, S, 60):                                          # [U, start): the store and baselines only
        for sym in order:
            desk.warm(sym, t, mk, books=False)
    desk.prefill_ctx()
    for t in range(S, end, 60):
        desk.expire(t)                                                 # step 1b
        desk.cancel(t)                                                 # step 1b: a blackout minute
        for sym in order:
            item = mk.minutes[sym].get(t)
            if item is None:
                if t in mk.empty[sym]:
                    desk.clear(sym, t, t + 60)                         # a complete file without this minute
                continue
            bar = item[0]
            desk.fill(sym, bar.o, t, bar)                              # step 2
            out = desk.store.on_bar_1m(sym, bar)                       # step 3
            desk.state.last_trade_ts[sym] = bar.t + 60                 # 6.6 rule 7
            desk.closed(sym, out)                                      # steps 3 and 4
        now = t + 60
        if now % STEP == 0:
            desk.expire(now)            # live expires every second, so before the decision run at now + grace
            desk.decide(now, order)                                    # step 5
            for sym in order:
                desk.late(now, sym)     # a bar clear_gap closed: its own batch, as live after the hub's backfill
            desk.give_up(now)
            if check:
                desk.recheck(now)
    return desk


def live(tag: str = "main") -> Desk:
    """The live desk of a scenario, built once: "main" with every book, "thin" (too little history) for
    the first three boundaries."""
    return _live(tag)


def backtest(tag: str = "main", order: tuple[str, ...] = SYMBOLS, cut: int | None = None) -> Desk:
    """The backtest desk of a scenario, built once. Another coin order or future: the FEW books, to the
    boundary after CUT."""
    return _backtest(tag, tuple(order), cut)


@cache
def _live(tag: str) -> Desk:
    if tag == "thin":
        return run_live(tag, end=S + 3 * STEP, books=THIN_BOOKS)
    return run_live(tag, check=True)


@cache
def _backtest(tag: str, order: tuple[str, ...], cut: int | None) -> Desk:
    if tag == "thin":
        return run_backtest(tag, order, cut, end=S + 3 * STEP, books=THIN_BOOKS)
    if order == SYMBOLS and cut is None:
        return run_backtest(tag, check=True)
    return run_backtest(tag, order, cut, end=CUT + STEP, books=FEW)


# --- comparing ---------------------------------------------------------------------------------------

def _minute_end(ts: float) -> float:
    return float(math.ceil(ts / 60.0) * 60)


def _per_book(journal: list[tuple]) -> dict:
    """Each (book, symbol)'s entries in order. Across symbols, live and the backtest interleave one
    minute differently (live fills every coin at the open before any bar closes), so only the order
    within one book and symbol is compared. A stop a tick hits closes at the trade's time live and at
    the bar's end in a backtest: the close time is compared to the minute. An event-window cancel is
    stamped with the minute it ran in; live runs it as that minute begins, before the boundary's decision
    run, and a backtest decides at the end of the minute before (6.18 step 5) and cancels in the next
    minute's step 1b, so among the decisions of one time the cancels are put first (6.18 diffs decisions
    by book, trigger id and action, never by their order within one time)."""
    out: dict = {}
    for book, sym, kind, obj in journal:
        if kind == "closed":
            obj = replace(obj, closed_at=_minute_end(obj.closed_at))
        out.setdefault((book, sym), []).append((kind, obj))
    return {key: _cancels_first(rows) for key, rows in out.items()}


def _cancels_first(rows: list[tuple]) -> list[tuple]:
    """The rows in order, except that within each run of decisions at the same time the cancels come first."""
    out: list[tuple] = []
    i = 0
    while i < len(rows):
        j = i + 1
        if rows[i][0] == "decision":
            while j < len(rows) and rows[j][0] == "decision" and rows[j][1].ts == rows[i][1].ts:
                j += 1
        run = rows[i:j]
        out.extend(sorted(run, key=lambda row: not (row[0] == "decision" and row[1].reason == CANCELLED)))
        i = j
    return out


def _by_symbol(setups: list) -> dict:
    """The setups of one boundary per coin, in the order evaluate gave them."""
    out: dict = {}
    for st in setups:
        out.setdefault(st.symbol, []).append(st)
    return out


def _stamp(entry: tuple) -> float:
    """When a journal entry happened: a decision at its time, a position when it opened, a trade when it
    closed."""
    _, _, kind, obj = entry
    return obj.closed_at if kind == "closed" else obj.opened_at if kind == "opened" else obj.ts


def _diff_fields(a, b) -> list[str]:
    return [f.name for f in fields(a) if getattr(a, f.name) != getattr(b, f.name)]


def _hhmm(t: int) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%H:%M")


def _whole_periods(days: list[Bar], tf: str) -> list[tuple]:
    """The weeks (from Monday 00:00 UTC) or months (from the 1st, 00:00 UTC) that the daily bars cover
    whole and that end by the seam, added up by hand as (open time, o, h, l, c, v): section 5's calendar,
    without the code under test."""
    groups: dict[int, list[Bar]] = {}
    for d in days:
        day = datetime.fromtimestamp(d.t, timezone.utc)
        start = day - timedelta(days=day.weekday()) if tf == "1w" else day.replace(day=1)
        groups.setdefault(int(start.timestamp()), []).append(d)
    out = []
    for start, rows in sorted(groups.items()):
        first = datetime.fromtimestamp(start, timezone.utc)
        if tf == "1w":
            end = first + timedelta(days=7)
        else:
            end = first.replace(year=first.year + first.month // 12, month=first.month % 12 + 1)
        if len(rows) * 86400 != int(end.timestamp()) - start or end.timestamp() > U:
            continue                        # the partial first period, or the one still in progress
        v = rows[0].v
        for d in rows[1:]:
            v += d.v
        out.append((start, rows[0].o, max(d.h for d in rows), min(d.l for d in rows), rows[-1].c, v))
    return out


# --- tests: seeding ----------------------------------------------------------------------------------

def test_seeding_from_candles_and_from_history_builds_the_same_store():
    lv, bt = live(), backtest()
    for sym in SYMBOLS:
        a, b = lv.seeded[sym], bt.seeded[sym]
        for tf in TIMEFRAMES:
            assert a["bars"][tf] == b["bars"][tf], f"{sym} {tf} seeds differ"
            assert all(tf_end(bar.t, tf) <= U for bar in a["bars"][tf]), f"{sym} {tf} seeded past the seam"
        assert a["bars"]["1m"] == ()                                   # nobody seeds 1m: it comes from the replay
        assert a["bars"]["10m"] == tuple(resample(market().seeds[sym]["5m"], "10m", until=U)[-1000:])
        # the bar that ends exactly at the seam is kept on every seeded timeframe (tf_end == U is not
        # after U), and the last 10m bar is the last two 5m seeds added up
        for tf in (*SEEDED, "10m"):
            assert tf_end(a["bars"][tf][-1].t, tf) == U, f"{sym} {tf}: the bar ending at the seam is gone"
        five, ten = market().seeds[sym]["5m"][-2:], a["bars"]["10m"][-1]
        assert (ten.t, ten.o, ten.h, ten.l, ten.c, ten.v) == (
            five[0].t, five[0].o, max(five[0].h, five[1].h), min(five[0].l, five[1].l), five[1].c,
            five[0].v + five[1].v)
        assert a["ready"] == b["ready"] == ["24h VWAP 0/1430 bars", "taker flow 0/60 bars"]
        assert a["seam"] == b["seam"]                                  # the week in progress, primed alike
        # the seeded 5m history spans the Los Angeles fall-back; both baselines count the same samples
        assert market().seeds[sym]["5m"][0].t < FALL_BACK < U
        counts = [lv.baseline[sym].samples(t) for t in BOUNDARIES]
        assert counts == [bt.baseline[sym].samples(t) for t in BOUNDARIES]
        assert min(counts) >= PCFG["volume_baseline"]["min_samples"]


def test_the_1w_trend_from_800_daily_bars_is_known_and_the_same():
    lv, bt = live(), backtest()
    fast, slow = PCFG["strategy"]["trend_ema"]["1w"]
    for sym in SYMBOLS:
        weeks = lv.seeded[sym]["bars"]["1w"]
        days = market().seeds[sym]["1d"]
        assert len(days) == 800
        assert len(weeks) >= 5 * slow + 5                               # 1w readiness needs 105 closed weeks
        assert all(w.t == align(w.t, "1w") and tf_end(w.t, "1w") <= U for w in weeks)
        # seed("1d") builds every whole week and month of the daily seeds, on section 5's calendar
        for tf in ("1w", "1M"):
            built = [(b.t, b.o, b.h, b.l, b.c, b.v) for b in lv.seeded[sym]["bars"][tf]]
            assert built == _whole_periods(days, tf), f"{sym} {tf} bars are not the daily seeds added up"
        a, b = lv.seeded[sym]["trend_1w"], bt.seeded[sym]["trend_1w"]
        assert a.known and a == b
        assert a == trend_state(list(weeks), "1w", fast, slow)
        for t in BOUNDARIES:                                            # and at every decision
            snap_live = lv.points[t]["snaps"].get(sym)
            snap_bt = bt.points[t]["snaps"].get(sym)
            if snap_live is not None:
                assert snap_live.trends["1w"] == snap_bt.trends["1w"] == a


# --- tests: bars and readiness -----------------------------------------------------------------------

def test_closed_bars_are_identical_on_every_timeframe():
    lv, bt = live(), backtest()
    for sym in SYMBOLS:
        for tf in TIMEFRAMES:
            assert lv.store.closed(sym, tf) == bt.store.closed(sym, tf), f"{sym} {tf} bars differ"
        assert lv.store.gaps(sym, 0) == bt.store.gaps(sym, 0)
        assert lv.store.last_1m(sym) == bt.store.last_1m(sym) == E - 60
    for t in BOUNDARIES:
        a, b = lv.points[t], bt.points[t]
        assert a["tails"] == b["tails"], f"bars at {_hhmm(t)} differ"
        assert a["gaps"] == b["gaps"], f"gaps at {_hhmm(t)} differ"


def test_missing_minutes_are_never_filled_with_invented_bars():
    lv, bt = live(), backtest()
    for desk in (lv, bt):
        for sym in SYMBOLS:
            times = {b.t for b in desk.store.closed(sym, "1m")}
            for t in EMPTY[sym] | LOST[sym]:
                if t >= E - 1500 * 60:
                    assert t not in times and t - 60 in times and t + 60 in times
        # a lost minute is a gap until it is forgotten; a confirmed empty one never is
        assert desk.store.gaps("ETH", S) == [(S + 81 * 60, S + 82 * 60)]
        assert desk.store.gaps("SOL", 0) == [(U + 18 * 3600 + 30 * 60, U + 18 * 3600 + 31 * 60)]
        assert desk.store.gaps("BTC", 0) == []
        # SOL's 14:05 bar was built from the four minutes it had (clear_gap closed it at 14:10: see below)
        sol = {b.t: b for b in desk.store.closed("SOL", "5m")}
        assert sol[S + 65 * 60].v == sum(market().minutes["SOL"][S + m * 60][0].v for m in range(65, 69))


def test_readiness_is_identical_at_every_boundary_and_complete_at_every_decision():
    lv, bt = live(), backtest()
    for t in BOUNDARIES:
        assert lv.points[t]["ready"] == bt.points[t]["ready"], f"readiness at {_hhmm(t)} differs"
        for sym, snap in lv.points[t]["snaps"].items():
            assert snap.readiness == bt.points[t]["snaps"][sym].readiness == []


# --- tests: snapshots, setups, decisions -------------------------------------------------------------

def test_snapshots_are_identical_at_every_boundary():
    lv, bt = live(), backtest()
    seen = 0
    for t in BOUNDARIES:
        a, b = lv.points[t]["snaps"], bt.points[t]["snaps"]
        assert list(a) == list(b), f"symbols decided at {_hhmm(t)} differ"
        for sym in a:
            assert a[sym] == b[sym], f"{sym} at {_hhmm(t)}: {_diff_fields(a[sym], b[sym])} differ"
            seen += 1
    assert seen == len(BOUNDARIES) * len(SYMBOLS)                      # SOL at 14:10 too, decided late
    assert all(s.volume_z is not None for p in lv.points.values() for s in p["snaps"].values())
    eth = lv.points[S + 85 * 60]["snaps"]["ETH"]
    assert "gap" in eth.stale                                          # the lost 14:21 minute, in both
    assert lv.points[S + 30 * 60]["snaps"]["BTC"].events["blackout"] is True


def test_setups_are_identical_and_the_window_is_not_vacuous():
    lv, bt = live(), backtest()
    setups = []
    for t in BOUNDARIES:
        a, b = lv.points[t]["setups"], bt.points[t]["setups"]
        assert a == b, f"setups at {_hhmm(t)} differ"
        assert all(st.ts == t for st in a)
        setups.extend(a)
    assert setups, "no setup fired: the parity check would be vacuous"
    # the volume reason names the baseline's slot in its own zone (6.7): 13:10 UTC is 05:10 in Los Angeles
    assert any(r.startswith("Volume ") and "for a Wednesday 05:10 PT;" in r for st in setups for r in st.reasons)
    assert {st.side for st in setups} == {"long", "short"}
    assert any(not st.safety_blocked for st in setups)
    assert any("event" in st.blockers for st in setups)


def test_decide_all_gives_identical_decisions_for_the_same_books():
    lv, bt = live(), backtest()
    actions = set()
    for t in BOUNDARIES:
        a, b = lv.points[t], bt.points[t]
        assert a["decide"] == b["decide"], f"decide_all at {_hhmm(t)} differs"
        assert a["skips"] == b["skips"] == []        # every coin decided, SOL at 14:10 included
        actions |= {(d.code or d.action) for d in a["decide"]}
    assert "event" in actions and len(actions) > 2


def test_fills_positions_and_closes_are_identical_in_every_book():
    lv, bt = live(), backtest()
    a, b = _per_book(lv.journal), _per_book(bt.journal)
    assert sorted(a) == sorted(b)
    for key in a:
        assert a[key] == b[key], f"{key} journals differ"
    kinds = {kind for _, _, kind, _ in bt.journal}
    assert {"decision", "opened", "closed"} <= kinds, "no entry filled: the fill path went untested"
    assert {obj.reason for _, _, kind, obj in bt.journal if kind == "closed"} == {"partial", "stop_trail"}
    assert any(obj.closed_at % 60 for _, _, kind, obj in lv.journal if kind == "closed")   # live: by a tick
    entries = [obj for _, _, kind, obj in lv.journal if kind == "decision" and obj.action == "enter"]
    assert entries and all(d.ts in BOUNDARIES for d in entries)        # filled by the boundary's first trade
    for book in lv.books:
        twin = next(x for x in bt.books if x.name == book.name)
        assert book.pending == twin.pending
        assert book.broker.positions.keys() == twin.broker.positions.keys()


def test_an_entry_still_waiting_when_the_event_window_opens_is_cancelled_in_both_paths():
    """6.18 step 1b and 6.21: in every minute whose event state is a blackout (fixed windows count),
    every book's cancel_entries runs before that minute's fills. The retest book's BTC limit, queued at
    13:10, still waits when the 13:25 window opens: both paths journal it cancelled at 13:25, it never
    expires inside the window, nothing opens inside it, and the cancel frees its id (`event` is a safety
    code)."""
    window = (S + 25 * 60, S + 50 * 60)

    def inside(ts: float) -> bool:
        return window[0] <= ts < window[1]

    for desk in (live(), backtest()):
        decisions = [(book, sym, obj) for book, sym, kind, obj in desk.journal if kind == "decision"]
        cancelled = [(book, sym, d.ts) for book, sym, d in decisions if d.reason == CANCELLED]
        assert cancelled == [("retest", "BTC", window[0])]
        assert all(d.action == "skip" and d.code == "event" for _, _, d in decisions if d.reason == CANCELLED)
        (tid,) = [d.trigger_id for _, _, d in decisions if d.reason == CANCELLED]
        retest = next(b for b in desk.books if b.name == "retest")
        assert tid and not retest.used(tid, window[0])
        assert not any(d.code == "expired" and inside(d.ts) for _, _, d in decisions)
        assert not any(kind == "opened" and inside(obj.opened_at) for _, _, kind, obj in desk.journal)


def test_shadow_outcomes_are_identical():
    lv, bt = live(), backtest()

    def key(o) -> tuple:
        return o.trigger_id, o.opened_at

    assert sorted(lv.shadow_out, key=key) == sorted(bt.shadow_out, key=key)
    assert {o.reason for o in bt.shadow_out} >= {"stop_initial", "stop_trail"}


# --- tests: no look-ahead, determinism, order --------------------------------------------------------

def test_every_decision_reads_only_what_was_known_by_then():
    """6.18's no-look-ahead check, in both paths: at every decision, for every (symbol, tf), the last
    closed bar ends by now, the OI used was known by now and the funding rate used was settled by now."""
    for desk in (live(), backtest(), backtest(order=FLIPPED, cut=CUT)):
        assert desk.points
        for now, point in desk.points.items():
            for sym in SYMBOLS:
                for tf in TIMEFRAMES:
                    tail = point["tails"][sym][tf]
                    assert tail, f"{sym} has no closed {tf} bar at {_hhmm(now)}"
                    assert tf_end(tail[-1].t, tf) <= now, f"{sym} {tf} at {_hhmm(now)}: a bar from after now"
            for sym, kw in point["inputs"].items():
                last = point["tails"][sym][DECISION_TF][-1]
                assert tf_end(last.t, DECISION_TF) == now           # decided on the bar that just closed
                assert kw["ctx"] is not None and kw["ctx"].ts <= now
                assert kw["funding_settled"] is not None and kw["funding_settled"][0] <= now
                assert kw["events"] == desk.calendar.state(now, None)


def test_later_bars_never_change_an_earlier_snapshot_or_setup():
    """Every boundary recomputed one decision bar later (live with a forming bar in the store), and
    every third one 6 and 11 bars later, gives the same snapshots and the same setups."""
    far = 0
    for desk in (live(), backtest()):
        for lag, rows in desk.rechecks.items():
            assert sorted(rows) == [t for t in BOUNDARIES[:len(BOUNDARIES) - lag]
                                    if lag == 1 or (t - S) % (3 * STEP) == 0]
            for then, (snaps, setups) in rows.items():
                point = desk.points[then]
                assert list(snaps) == list(point["snaps"])
                for sym, snap in snaps.items():
                    assert snap == point["snaps"][sym], \
                        f"{sym} at {_hhmm(then)} + {lag} bars: {_diff_fields(snap, point['snaps'][sym])}"
                assert setups == point["setups"], f"setups at {_hhmm(then)} changed {lag} bars later"
                far += len(setups) if lag > 4 else 0
    assert far, "no setup was recomputed more than 4 decision bars later: the check would be vacuous"


def test_a_decision_bar_whose_last_minute_was_empty_closes_at_its_boundary_in_both_paths():
    """SOL traded nothing in 14:09, the last minute of its 14:05 decision bar. The backtest's file shows
    the minute empty; live, the hub holds SOL's first 14:10 trade and its backfill confirms the minute empty
    SETTLE_S after 14:10, after the 14:10 decision run. In both paths clear_gap closes the bar at 14:10 and
    hands it back, the baseline gets its sample, and the bar is the one SOL is decided on."""
    b = S + 70 * 60
    lv, bt = live(), backtest()
    for desk in (lv, bt):
        assert desk.gap_closed == {"SOL": b}                       # BTC's empty 13:42 closed no decision bar
        bar = desk.points[b]["tails"]["SOL"][DECISION_TF][-1]
        assert (bar.t, tf_end(bar.t, DECISION_TF)) == (S + 65 * 60, b)
        # its volume sample reached the baseline: tomorrow's 14:10 slot counts today's as an earlier day
        assert desk.baseline["SOL"].samples(b + 86400) == desk.baseline["SOL"].samples(b) + 1
    assert lv.points[b]["tails"]["SOL"] == bt.points[b]["tails"]["SOL"]
    # live it closed after the run at 14:10 + grace and in time for a decision; a backtest, at its boundary
    assert lv.late_runs == [(b + SETTLE_S, b, "SOL")] and GRACE < SETTLE_S <= MAX_DELAY
    assert bt.late_runs == [(b, b, "SOL")]


def test_a_decision_computed_late_is_identical_as_of_the_end_of_its_bar():
    """Live computes SOL's 14:10 decision SETTLE_S late, in a batch of its own after BTC's and ETH's,
    as of 14:10; it is the backtest's. Computed again once the boundary minute's first trade is in the store,
    or from the stores at the end of the run with 20 more minutes of bars in them, every decision's snapshot
    and setups are still the same: a bar or a forming minute from after a decision's time is ignored."""
    b = S + 70 * 60
    lv, bt = live(), backtest()
    a, c = lv.points[b], bt.points[b]
    assert list(a["snaps"]) == list(c["snaps"]) == ["BTC", "ETH", "SOL"]      # SOL's batch came last
    assert a["snaps"]["SOL"] == c["snaps"]["SOL"] and a["snaps"]["SOL"].ts == b
    assert a["snaps"]["SOL"].readiness == [] and a["snaps"]["SOL"].volume_z is not None
    assert a["ready"]["SOL"] == c["ready"]["SOL"] == []
    assert _by_symbol(a["setups"]).get("SOL") == _by_symbol(c["setups"]).get("SOL")
    assert [d for d in a["decide"] if d.symbol == "SOL"] == [d for d in c["decide"] if d.symbol == "SOL"]
    # live, every coin's decision recomputed just after its first trade of the boundary minute arrived
    assert len(lv.at_open) == (len(BOUNDARIES) - 1) * len(SYMBOLS)            # the last boundary has no minute
    for (then, sym), (snap, setups) in lv.at_open.items():
        assert snap == lv.points[then]["snaps"][sym], f"{sym} at {_hhmm(then)}, once its minute began"
        assert setups == _by_symbol(lv.points[then]["setups"]).get(sym, [])
    for desk in (lv, bt):
        for then in (t for t in BOUNDARIES if t >= b):
            point = desk.points[then]
            snaps = {sym: build_snapshot(sym, then, desk.store, PCFG, desk.baseline[sym], **kw)
                     for sym, kw in point["inputs"].items()}
            assert snaps == point["snaps"], f"snapshots at {_hhmm(then)}, computed at the end"
            setups = [st for sym in point["inputs"] for st in desk.strategy.evaluate(snaps[sym], desk.store)]
            assert setups == point["setups"], f"setups at {_hhmm(then)}, computed at the end"


def test_a_different_future_never_changes_the_past():
    full, other = backtest(), backtest(order=FLIPPED, cut=CUT)
    assert market(cut=CUT).minutes["BTC"][CUT][0] != market().minutes["BTC"][CUT][0]
    assert sorted(other.points) == [t for t in BOUNDARIES if t <= CUT + STEP]
    for t in BOUNDARIES:
        if t <= CUT:
            a, b = full.points[t], other.points[t]
            assert a["snaps"] == b["snaps"], f"snapshots at {_hhmm(t)}"   # a dict: the coin order is not compared
            assert _by_symbol(a["setups"]) == _by_symbol(b["setups"]), f"setups at {_hhmm(t)}"
    before = [e for e in full.journal if e[0] in FEW and _stamp(e) < CUT]
    assert any(kind == "opened" for _, _, kind, _ in before)
    assert _per_book(before) == _per_book([e for e in other.journal if _stamp(e) < CUT])


def test_the_same_input_twice_gives_the_same_journal():
    first = backtest(order=FLIPPED, cut=CUT)
    again = run_backtest(order=FLIPPED, cut=CUT, end=CUT + STEP, books=FEW)
    assert again.journal == first.journal
    assert again.points == first.points
    assert again.shadow_out == first.shadow_out
    assert {"decision", "opened"} <= {kind for _, _, kind, _ in first.journal}


def test_the_order_the_coins_arrive_in_never_changes_decide_all():
    first, flipped = backtest(), backtest(order=FLIPPED, cut=CUT)
    entered = 0
    for t in BOUNDARIES:
        if t <= CUT:
            mine = [d for d in first.points[t]["decide"] if d.variant in FEW]
            assert flipped.points[t]["decide"] == mine, f"decide_all at {_hhmm(t)}"
            assert list(flipped.points[t]["snaps"]) == [x for x in FLIPPED if x in first.points[t]["snaps"]]
            entered += sum(len(st) for st in _by_symbol(flipped.points[t]["setups"]).values())
    assert entered


def test_too_little_history_gives_the_same_readiness_both_ways():
    lv, bt = live("thin"), backtest("thin")
    for sym in SYMBOLS:
        for tf in TIMEFRAMES:
            assert lv.seeded[sym]["bars"][tf] == bt.seeded[sym]["bars"][tf]
        assert lv.seeded[sym]["ready"] == bt.seeded[sym]["ready"]
        assert not lv.seeded[sym]["trend_1w"].known
        assert "1w trend" in " ".join(lv.seeded[sym]["ready"])
    for t in BOUNDARIES[:3]:
        a, b = lv.points[t], bt.points[t]
        assert a["ready"] == b["ready"] and a["snaps"] == b["snaps"] and a["setups"] == b["setups"]
        assert a["decide"] == b["decide"]
        for snap in a["snaps"].values():
            assert snap.readiness and "1w trend" in " ".join(snap.readiness)
