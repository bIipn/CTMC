"""The shared timing of the perps desk (docs/PERPS_SPEC.md 6.11b): the order in which the live engine and the
backtester feed minutes, trades, bars, events and data to the books, the shadow run and the decisions, so
both paths decide identically.

The engine (6.21) and the backtester (6.18) are thin drivers of one `Sequencer`. They hand it what happened
(a trade, a venue 1m bar, a minute the venue confirmed empty, a funding settlement, a mark, the clock) and
it calls the BarStore, the volume baselines, the books and the ShadowBook in the contract order, makes the
decisions as of each decision boundary, and returns what they all did in a `Report`. Everything here is
plain synchronous code: time is what the caller passes in (no clock is read), there is no network and no
asyncio, and nothing is stored here beyond what the books already store.

The rules it encodes:

  * A decision boundary is the end of a decision bar: minute T completes one when `T + 60` is a multiple of
    the decision timeframe (1m, 5m or 15m, all fixed lengths), and the decision is made as of that boundary,
    `now = tf_end(B)`, however late it is computed. It is fresh while the driver's clock is at most
    `decision_max_delay_s` past the boundary (capped at one decision bar, so a boundary is settled before
    the next one begins).
  * Each minute T starts with its turn: the funding settlements due by T (Hyperliquid's late-by-milliseconds
    rows placed on the hour first), every book's expire_pending(T), then, while the event state as of T is a
    blackout (any source; a missing state counts as one), every book's cancel_entries(T). Only then does any
    price of minute T reach fill_pending.
  * A price at time ts goes to every book's fill_pending and then the ShadowBook's, with the same in_event
    (the event state as of the minute's start, real calendars only), and then live to every book's on_tick.
  * A closed 1m bar goes BarStore first; then each 5m bar it closed adds its volume sample, each 15m bar
    re-arms every book, and each 1m bar goes through exit_inputs and every book's on_bar_1m, then the
    shadow's, with the event state as of the bar's end.
  * The boundary batch decides every symbol whose decision bar closed (by a bar): expire_pending(now) in
    every book first, then snapshots, Strategy.evaluate, decide_all and ShadowBook.consider. A symbol whose
    decision bar a clear_gap closed is decided in a batch of its own right after it, as of the same
    boundary, and so is a symbol whose bar closes later while the decision is still fresh. A symbol not
    decided while fresh is journaled `replayed` ("decision bar too old: no entries") and never decided later.
  * Book state as of the boundary: every book event at or after the boundary (a fill, a tick, a mark, a
    funding payment, the boundary minute's turn, the exits of a bar that ends after it) waits in an ordered
    queue until the boundary is settled (every symbol decided or journaled), then runs in the order it came,
    with the price and time it carried. A late batch therefore sees exactly what the boundary batch saw plus
    the bars that ended by the boundary: nothing of the minutes after it. In a backtest the queue is always
    empty, because the driver closes each minute before it feeds the next one.
  * Inputs as of the boundary: a batch reads the last trade time, the ctx samples, the order book and the
    liquidation sources as they stood at the boundary (anything stamped after it is left out), not the
    300 s look-ahead features.py tolerates for clock skew; the event state is asked for at the boundary.
  * A restart replay (6.21 Start) manages exits only: between begin_replay and end_replay the books act only
    on bars after each symbol's last processed bar, and no boundary is decided. The backtest's warm-up uses
    the same mode.

Choices the spec leaves open (each the cautious reading):
  * Fills use the event state as of the minute's start (6.18 step 2); a tick, like the bar check of its
    minute, uses the state as of the minute's end (6.18 step 4), so a stop filled live by a tick pays the
    slippage the backtest's bar check would charge.
  * All of a minute's funding settlements come first in its turn, before any symbol's fill, as live settles
    them when the hour begins.
  * A venue 1m bar (the backtest's bars, live the hub's backfill) fills waiting orders at its open, as the
    backtest does, unless a trade of that minute already reached the books.
  * A boundary batch runs once every symbol's decision bar has closed, or live `grace_s` after the boundary
    (a tick flushes first), whichever comes first; the backtest runs it when the driver closes the minute.
  * The deferred queue holds at most 50,000 book events; past that the boundary is settled at once, its
    waiting symbols journaled `replayed`, so memory stays bounded and exits are never lost.
"""
from __future__ import annotations

import logging
import math
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ctmc.perps.bars import BarStore, tf_end
from ctmc.perps.book import decide_all
from ctmc.perps.events import REAL_SOURCES
from ctmc.perps.features import InputState, build_snapshot, exit_inputs, snapshot_inputs
from ctmc.perps.indicators import atr, rolling_volume
from ctmc.perps.models import TF_SECONDS, Bar, BookSnapshot, Decision, Setup, Snapshot, Trade, sign

if TYPE_CHECKING:
    from ctmc.perps.book import Book, ShadowBook
    from ctmc.perps.indicators import VolumeBaseline
    from ctmc.perps.signals import Strategy

__all__ = ["REPLAYED", "Batch", "Report", "Sequencer", "decision_boundary", "is_blackout", "is_boundary",
           "is_fresh", "is_real_event", "next_boundary", "on_the_hour"]

log = logging.getLogger(__name__)

DECISION_TFS = ("1m", "5m", "15m")
REPLAYED = "decision bar too old: no entries"
_SHADOW = "shadow"
_DEFER_MAX = 50_000            # book events held for an open boundary before it is settled by force
_TRADE_MINUTES = 16            # minutes of trade times kept per symbol for the as-of-boundary view
_BOOK_HISTORY = 64             # order-book snapshots kept per symbol for the as-of-boundary view
_EVENT_CACHE = 256             # event states kept (one per minute asked for)
_SETTLED_KEEP = 64             # settlement times remembered per symbol, so one is never applied twice
_HOUR_SLACK_S = 60.0           # a settlement this close to a whole hour belongs to that hour
_ATR_15M = 141                 # atr(14) reads exactly 10 x 14 + 1 closed bars


# --------------------------------------------------------------------------------------------- #
# boundaries, freshness and event states (pure)

def _finite(x) -> bool:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return False
    try:
        return math.isfinite(x)
    except OverflowError:
        return False


def _step(tf: str) -> int:
    if tf not in DECISION_TFS:
        raise ValueError(f"decision_tf must be one of {DECISION_TFS}, got {tf!r}")
    return TF_SECONDS[tf]


def _minute(ts: float) -> int:
    return int(math.floor(ts / 60.0)) * 60


def decision_boundary(minute: int, tf: str) -> int | None:
    """The decision boundary that minute `minute` completes: its end, `minute + 60`, when that is the end of
    a `tf` bar (1m, 5m or 15m), else None. That end is the decision's `now` (tf_end of the decision bar)."""
    step = _step(tf)
    if not _finite(minute) or minute % 60:
        raise ValueError(f"minute must be the open time of a whole minute, got {minute!r}")
    end = int(minute) + 60
    return end if end % step == 0 else None


def is_boundary(now: float, tf: str) -> bool:
    """True when `now` is the end of a decision bar of `tf` (the bars are epoch-aligned fixed lengths, so a
    local DST change never moves a boundary)."""
    step = _step(tf)
    return _finite(now) and float(now) % step == 0


def next_boundary(t: float, tf: str) -> int:
    """The first decision boundary strictly after `t`."""
    step = _step(tf)
    if not _finite(t):
        raise ValueError(f"t must be a finite time, got {t!r}")
    return (int(math.floor(t / step)) + 1) * step


def is_fresh(boundary: float, now: float, max_delay_s: float) -> bool:
    """A decision for `boundary` computed at `now` is fresh while it is at most `max_delay_s` late (6.21).
    A driver clock a little behind the venue's (now before the boundary) is still fresh."""
    return _finite(boundary) and _finite(now) and now - boundary <= max_delay_s


def on_the_hour(ts: float) -> float:
    """A funding settlement time placed on its hour: Hyperliquid's rows come a few milliseconds past it
    (6.14, 6.21 requirement 8). A time within 60 s of a whole hour becomes that hour; any other is rounded to
    the whole second, as history.read_funding does with Binance Vision's."""
    if not _finite(ts):
        raise ValueError(f"a settlement needs a finite time, got {ts!r}")
    hour = round(ts / 3600.0) * 3600.0
    return float(hour) if abs(ts - hour) <= _HOUR_SLACK_S else float(round(ts))


def is_blackout(state) -> bool:
    """Entries are cancelled this minute: the event state's blackout is on, whatever its source, and a
    missing or unreadable state counts as a blackout (6.6, 6.11)."""
    return not (isinstance(state, Mapping) and state.get("blackout") is False)


def is_real_event(state) -> bool:
    """in_event: a blackout from a real calendar (6.5); fixed windows and a missing state never set it."""
    return isinstance(state, Mapping) and state.get("blackout") is True and state.get("source") in REAL_SOURCES


# --------------------------------------------------------------------------------------------- #
# what a call did

Entry = tuple[str, str, str, object]       # (book name or "shadow", symbol, kind, object)


@dataclass
class Batch:
    """One decision batch: the symbols decided together as of `now`, what they read and what they decided."""
    now: int                               # the boundary: every read is as of it
    at: float                              # when it ran: the driver's clock (the boundary in a backtest)
    symbols: list[str]
    late: bool                             # a batch of its own after the boundary's
    inputs: dict[str, dict]                # symbol -> snapshot_inputs keyword arguments
    snaps: dict[str, Snapshot]
    setups: list[Setup]
    decisions: list[Decision]              # decide_all's, in its order (also in Report.entries)


@dataclass
class Report:
    """What one Sequencer call did, in order. `entries` holds every book and shadow result as (book,
    symbol, kind, object), kind being "decision", "opened", "closed" or "shadow"; the objects are the books'
    own (a stop-out's post-exit excursion is written into its ClosedTrade later), so copy what must not
    change. `bars` lists what each BarStore call closed (the engine saves them), `checked` each 1m bar
    every book and the shadow have processed (the engine's perps_last_bar), `skipped` each (boundary,
    symbol) journaled `replayed`."""
    entries: list[Entry] = field(default_factory=list)
    batches: list[Batch] = field(default_factory=list)
    skipped: list[tuple[int, str]] = field(default_factory=list)
    bars: list[tuple[str, dict[str, list[Bar]]]] = field(default_factory=list)
    checked: list[tuple[str, int]] = field(default_factory=list)

    def extend(self, other: Report) -> None:
        self.entries.extend(other.entries)
        self.batches.extend(other.batches)
        self.skipped.extend(other.skipped)
        self.bars.extend(other.bars)
        self.checked.extend(other.checked)

    def _of(self, kind: str) -> list:
        return [obj for _, _, k, obj in self.entries if k == kind]

    @property
    def decisions(self) -> list[Decision]:
        return self._of("decision")

    @property
    def opened(self) -> list:
        return self._of("opened")

    @property
    def closed(self) -> list:
        return self._of("closed")

    @property
    def shadow(self) -> list:
        return self._of("shadow")


# --------------------------------------------------------------------------------------------- #
# the sequencer

class Sequencer:
    """Drives one desk's BarStore, volume baselines, input state, books and shadow run in the contract
    order (6.11b). `mode` is "live" (the engine: trades, ticks, a late batch while fresh) or "backtest"
    (the backtester: venue bars minute by minute, each minute closed by the driver, 6.6 rule 7's trade
    time). `events(t)` returns the event state at t (live: EventCalendar.state(t, news.upcoming(t)); a
    backtest: EventCalendar.state(t, None)); it is asked once per time and the answer kept, so a minute
    reads one state. Boundaries at or before `since` are never decided (None: from the first time seen).
    `sink`, when given, sees every Report entry the moment it happens (alerts, or a journal that copies
    positions before a later step of the same call changes them)."""

    def __init__(self, pcfg: dict, books: Sequence[Book], shadow: ShadowBook | None, bars: BarStore,
                 baselines: Mapping[str, VolumeBaseline], state: InputState, strategy: Strategy,
                 events: Callable[[float], dict | None], *, mode: str = "backtest",
                 since: float | None = None, sink: Callable[[Entry], None] | None = None) -> None:
        if mode not in ("live", "backtest"):
            raise ValueError(f"mode must be 'live' or 'backtest', got {mode!r}")
        self.pcfg = pcfg
        self.books: list[Book] = list(books)
        self.shadow = shadow
        self.bars = bars
        self.baselines = baselines
        self.state = state
        self.strategy = strategy
        self.mode = mode
        self.symbols: tuple[str, ...] = tuple(pcfg["symbols"])
        self.decision_tf: str = pcfg["decision_tf"]
        self.step = _step(self.decision_tf)
        self.grace = float(pcfg["grace_s"])
        self.max_delay = float(pcfg["decision_max_delay_s"])
        self.fresh_s = min(self.max_delay, float(self.step))
        self._events_fn = events
        self._sink = sink
        self._events: OrderedDict[float, dict | None] = OrderedDict()
        self._nb: int | None = next_boundary(since, self.decision_tf) if since is not None else None
        self._ran = False                                  # the boundary batch of _nb has run
        self._decided: set[str] = set()                    # symbols decided or journaled for _nb
        self._marks: dict[int, dict[str, str]] = {}        # boundary -> {symbol: "bar" | "clear"}, closing order
        self._deferred: deque[tuple[float, bool, Callable[[Report], None]]] = deque()
        self._turn: int | None = None                      # the last minute whose turn was queued or run
        self._turned: int | None = None                    # the last minute whose turn has run
        self._due: list[tuple[float, str, float, float, float]] = []   # (ts, symbol, rate, interval_h, mark)
        self._settled: dict[str, deque] = {}               # symbol -> settlement times already taken
        self._traded: dict[str, int] = {}                  # symbol -> the last minute a trade reached the books
        self._trade_times: dict[str, OrderedDict[int, list[float]]] = {}   # symbol -> minute -> [first, last]
        self._book_hist: dict[str, deque[BookSnapshot]] = {}
        self._replay: dict[str, int | None] | None = None
        self._wall: float = -math.inf

    # ------------------------------------------------------------------------------- inputs

    def funding(self, symbol: str, ts: float, rate: float, interval_h: float, mark: float) -> None:
        """A settlement at ts (placed on its hour) with the rate applied and the mark it pays at. It is paid
        in the turn of the first minute at or after it, before that minute's fills, to every book and the
        shadow run, and then becomes the symbol's last settled rate (InputState.settled, funding_8h). The
        same settlement handed over twice is taken once. A rate, interval or mark that cannot be paid is a
        ValueError here, never inside a later minute's turn."""
        when = on_the_hour(ts)
        if not (_finite(rate) and _finite(interval_h) and interval_h > 0 and _finite(mark) and mark > 0):
            raise ValueError(f"unusable settlement for {symbol}: rate {rate!r}, interval {interval_h!r}, "
                             f"mark {mark!r}")
        seen = self._settled.setdefault(symbol, deque(maxlen=_SETTLED_KEEP))
        if when in seen or any(t == when and s == symbol for t, s, *_ in self._due):
            return
        self._due.append((when, symbol, rate, interval_h, mark))
        self._due.sort(key=lambda row: (row[0], self._index(row[1])))
        if self._turned is not None and when <= self._turned:
            log.warning("funding for %s at %s came after its minute began; it is paid at the next turn",
                        symbol, when)

    def note_book(self, book: BookSnapshot) -> None:
        """A new order book: kept in InputState.book and in a short history, so a decision as of a boundary
        reads the book of that moment, never a later one."""
        symbol = getattr(book, "symbol", None)
        if not isinstance(symbol, str):
            return
        self.state.book[symbol] = book
        self._book_hist.setdefault(symbol, deque(maxlen=_BOOK_HISTORY)).append(book)

    # ------------------------------------------------------------------------------- the drivers' calls

    def begin_replay(self, last_bar: Mapping[str, int | None]) -> None:
        """From now until end_replay, books act only on bars after each symbol's last processed bar (6.21
        Start; the backtest's warm-up passes the minute before its start), and nothing is decided."""
        self._replay = {sym: last_bar.get(sym) for sym in self.symbols}

    def end_replay(self, until: float) -> Report:
        """End the replay: every boundary at or before `until` counts as replayed (never decided), and the
        first decision is the boundary after it."""
        self._replay = None
        self._nb = next_boundary(until, self.decision_tf)
        self._ran, self._decided = False, set()
        self._marks = {b: m for b, m in self._marks.items() if b >= self._nb}
        return Report()

    def begin_minute(self, minute: int) -> Report:
        """Run the turn of every minute up to `minute` that has not had one (funding due, expire_pending,
        cancel_entries in a blackout). The backtester calls it as each minute begins; live, trades and
        ticks start the turns themselves."""
        rep = Report()
        if self._replay is not None:
            return rep
        self._start_at(minute)
        self._minutes(int(minute), rep)
        return rep

    def bar_1m(self, symbol: str, bar: Bar, *, now: float | None = None) -> Report:
        """A complete 1m bar from the venue (the backtest's bars; live, the hub's backfill). A bar at or
        before the last processed minute is late: every book's on_late_bar and the shadow's, at `now`.
        Otherwise waiting orders fill at its open (unless a trade of that minute already reached the books),
        then the BarStore takes it and what it closed is handled."""
        rep = Report()
        t = _bar_t(bar)
        when = self._clock(now if now is not None else (t + 60 if t is not None else None), rep)
        if t is None:
            self._closed(symbol, self.bars.on_bar_1m(symbol, bar), "bar", rep)    # counted invalid there
            return rep
        last = self.bars.last_1m(symbol)
        if last is not None and t <= last:
            at = when if when is not None else float(t + 60)
            self._point(at, lambda r: self._late(symbol, bar, at, r), rep)
            return rep
        self._start_at(t)
        if self._acting(symbol, t):
            self._minutes(t, rep)
            if self._traded.get(symbol, -1) < t:
                self._point(float(t), lambda r: self._fill(symbol, float(bar.o), float(t), bar, None, r), rep)
        if self.mode == "backtest":                        # 6.6 rule 7: trades fresh to the bar's end
            self._note_trade(symbol, float(t + 60))
        self._closed(symbol, self.bars.on_bar_1m(symbol, bar), "bar", rep)
        self._decide_due(rep)
        return rep

    def empty(self, symbol: str, start: int, end: int, *, now: float | None = None) -> Report:
        """The venue confirmed [start, end) had no trades (live: on_empty after a backfill; a backtest: a
        complete file without those minutes): BarStore.clear_gap, and what it closed is handled; a decision
        bar it closed is decided in a batch of its own, as of its boundary."""
        rep = Report()
        self._clock(now, rep)
        self._start_at(start)
        self._closed(symbol, self.bars.clear_gap(symbol, start, end), "clear", rep)
        self._decide_due(rep)
        return rep

    def close_minute(self, minute: int) -> Report:
        """Every bar of `minute` is in (the backtester, after the minute's symbols): when its end is a
        decision boundary, decide it now (6.18 step 5): the boundary batch, then each symbol a clear closed
        in a batch of its own, then `replayed` for every symbol whose decision bar has still not closed."""
        rep = Report()
        if self._replay is not None:
            return rep
        self._start_at(minute)
        self._minutes(int(minute), rep)
        now = int(minute) + 60
        while self._nb is not None and self._nb <= now:
            self._finish_boundary(self._nb, rep, fresh=True)
        return rep

    def trade(self, symbol: str, trade: Trade, recv_ts: float, *, now: float | None = None,
              spread_frac: float | None = None) -> Report:
        """A live trade: the BarStore first (with the hub's receive time) and the bars it closed, then the
        minute's turn, then every book's fill_pending and the shadow's at its price and time, then every
        book's on_tick. `now` is the engine's clock (recv_ts when not given). A trade the BarStore refuses
        (another venue's, rule 5; one of a minute already closed, whose bar was the check; a malformed one)
        reaches no book: a late price checked against a stop that trailed since would close spuriously."""
        rep = Report()
        self._clock(now if now is not None else recv_ts, rep)
        ts, px = getattr(trade, "ts", None), getattr(trade, "px", None)
        good = _finite(ts) and _finite(px) and px > 0
        if good:
            self._start_at(ts)
        refused = (self.bars.late_trades, self.bars.foreign, self.bars.invalid)
        self._closed(symbol, self.bars.on_trade(symbol, trade, recv_ts), "bar", rep)
        good = good and refused == (self.bars.late_trades, self.bars.foreign, self.bars.invalid)
        if good:
            self._note_trade(symbol, float(ts))
            ts, minute = float(ts), _minute(float(ts))
            self._traded[symbol] = max(self._traded.get(symbol, minute), minute)
            self._minutes(minute, rep)
            self._point(ts, lambda r: self._fill(symbol, float(px), ts, None, spread_frac, r, tick=True), rep)
        self._decide_due(rep)
        return rep

    def mark(self, symbol: str, mark: float, ts: float, *, now: float | None = None) -> Report:
        """A live mark price: every book's on_mark (a liquidation check), in time order with the prices."""
        rep = Report()
        self._clock(now, rep)
        if not _finite(ts):
            return rep
        self._start_at(ts)
        self._minutes(_minute(ts), rep)
        self._point(float(ts), lambda r: self._on_mark(symbol, mark, float(ts), r), rep)
        return rep

    def tick(self, now: float, *, flush: Iterable[str] = ()) -> Report:
        """The engine's one-second step: a boundary past its freshness is settled (its waiting symbols
        journaled `replayed`); then every symbol in `flush` (those whose trade stream is up) is flushed and
        its closed bars handled; the turns of the minutes that began at least grace_s ago run; and a
        boundary batch due grace_s after its boundary is decided."""
        rep = Report()
        self._clock(now, rep)
        self._start_at(now)
        for symbol in flush:
            self._closed(symbol, self.bars.flush(symbol, now, grace_s=self.grace), "bar", rep)
        if self._replay is None and self._turn is not None:
            self._minutes(_minute(now - self.grace), rep)
        self._decide_due(rep, timed=True)
        return rep

    def risk_off(self, symbol: str, px: float, ts: float, *, opened_before: float | None = None,
                 now: float | None = None) -> Report:
        """Close every book's position on `symbol` (opened before `opened_before`, when given) because what
        happened in a hole can never be checked (a lost gap, 6.14; an unreplayable restart, 6.21): at the
        worse of its stop and `px`, which Book.close moves against it like any market close, marked
        gap_unreplayable."""
        rep = Report()
        self._clock(now, rep)
        if not _finite(ts):
            raise ValueError(f"risk_off needs a finite time, got {ts!r}")
        self._point(float(ts), lambda r: self._risk_off(symbol, px, float(ts), opened_before, r), rep)
        return rep

    def finish(self, last: Mapping[str, tuple[float, float]]) -> Report:
        """End of data (6.18 step 6): a boundary still open is settled, everything waiting runs, and every
        book closes each open position with Book.close(symbol, last close, its time, "end_of_data"). Open
        shadow trades are dropped (they have no outcome)."""
        rep = Report()
        self._settle_all(rep)
        for symbol in self.symbols:
            if symbol not in last:
                continue
            px, ts = last[symbol]
            for book in self.books:
                for trade in book.close(symbol, px, ts, "end_of_data"):
                    self._emit(rep, (book.name, symbol, "closed", trade))
        return rep

    def shutdown(self, now: float) -> Report:
        """A clean stop: a boundary still open is settled, everything waiting runs, and every book drops
        its waiting orders (entries journaled `shutdown`; positions stay open and saved)."""
        rep = Report()
        self._clock(now, rep)
        self._settle_all(rep)
        for book in self.books:
            for d in book.drop_pending(now):
                self._emit(rep, (book.name, d.symbol, "decision", d))
        return rep

    # ------------------------------------------------------------------------------- views

    def pending_boundary(self) -> int | None:
        """The boundary not yet settled (the next one to decide), or None before the first time is known."""
        return self._nb

    def deferred(self) -> int:
        """How many book events wait for the open boundary to settle."""
        return len(self._deferred)

    def inputs_as_of(self, now: float) -> InputState:
        """The input state as it stood at `now` (6.21 requirement 15): the last trade at or before now, the
        ctx samples and order book stamped at or before it, the liquidation sources connected by then, and
        the event state at now. Liquidation totals only count whole 5-minute buckets that ended by now (6.6
        rule 4), so a sample stamped later never enters them."""
        st = self.state
        trades = {}
        for symbol in self.symbols:
            t = self._trade_at(symbol, now)
            if t is not None:
                trades[symbol] = t
        ctx = {}
        for symbol, rows in (st.ctx or {}).items():
            try:
                ctx[symbol] = [c for c in rows if _finite(getattr(c, "ts", None)) and c.ts <= now]
            except TypeError:
                continue
        books = {}
        for symbol in self.symbols:
            b = self._book_at(symbol, now)
            if b is not None:
                books[symbol] = b
        since = {src: t for src, t in (st.liq_since or {}).items() if _finite(t) and t <= now}
        return InputState(venue=st.venue, last_trade_ts=trades, ctx=ctx, settled=dict(st.settled or {}),
                          book=books, liq=st.liq, liq_since=since, events=self.event_state(now), news=st.news,
                          polymarket=st.polymarket, stale_extra=set(st.stale_extra or ()))

    def event_state(self, t: float) -> dict | None:
        """The event state at t, asked of `events` once per time and kept (the last 256 times)."""
        key = float(t)
        if key in self._events:
            self._events.move_to_end(key)
            return self._events[key]
        state = self._events_fn(key)
        self._events[key] = state
        while len(self._events) > _EVENT_CACHE:
            self._events.popitem(last=False)
        return state

    def _bar_event(self, end: float) -> dict | None:
        """The event state a 1m bar's exits, bar check and ticks read: as of the bar's end (6.18 step 4)."""
        return self.event_state(end)

    # ------------------------------------------------------------------------------- time and order

    def _clock(self, now, rep: Report) -> float | None:
        """Advance the driver's clock (live): a boundary past its freshness is settled now."""
        if now is None or not _finite(now):
            return None
        self._wall = max(self._wall, float(now))
        if self.mode == "live" and self._replay is None:
            while self._nb is not None and self._wall - self._nb > self.fresh_s:
                self._finish_boundary(self._nb, rep, fresh=False)
        return float(now)

    def _start_at(self, t) -> None:
        if self._nb is None and self._replay is None and _finite(t):
            self._nb = next_boundary(float(t), self.decision_tf)

    def _acting(self, symbol: str, t: int) -> bool:
        if self._replay is None:
            return True
        last = self._replay.get(symbol)
        return last is None or t > last

    def _pre(self, ts: float) -> bool:
        """A book event at ts runs now, or waits for the open boundary: anything at or after it waits."""
        return self._replay is not None or self._nb is None or ts < self._nb

    def _point(self, ts: float, fn: Callable[[Report], None], rep: Report) -> None:
        if self._pre(ts):
            fn(rep)
        else:
            self._defer(ts, True, fn, rep)

    def _at_end(self, end: float, fn: Callable[[Report], None], rep: Report) -> None:
        """Book work for a bar that ends at `end`: a bar that ends by the boundary belongs before it."""
        if self._replay is not None or self._nb is None or end <= self._nb:
            fn(rep)
        else:
            self._defer(end, False, fn, rep)

    def _defer(self, key: float, point: bool, fn: Callable[[Report], None], rep: Report) -> None:
        self._deferred.append((key, point, fn))
        if len(self._deferred) > _DEFER_MAX:
            log.warning("%d book events wait for the %s decisions; settling that boundary now",
                        len(self._deferred), self._nb)
            self._finish_boundary(self._nb, rep, fresh=False)

    def _drain(self, rep: Report) -> None:
        """Run the waiting book events that belong before the open boundary, in the order they came."""
        while self._deferred:
            key, point, fn = self._deferred[0]
            if self._nb is not None and self._replay is None and (key >= self._nb if point else key > self._nb):
                break
            self._deferred.popleft()
            fn(rep)

    def _minutes(self, minute: int, rep: Report) -> None:
        """Queue (or run) the turn of every minute up to `minute` that has not had one, in order."""
        if self._turn is None:
            self._turn = minute - 60
        for m in range(self._turn + 60, minute + 1, 60):
            self._point(float(m), lambda r, m=m: self._turn_at(m, r), rep)
        self._turn = max(self._turn, minute)

    # ------------------------------------------------------------------------------- decisions

    def _decide_due(self, rep: Report, *, timed: bool = False) -> None:
        """Live: decide what is due. The boundary batch once every symbol's decision bar has closed, or
        grace_s after the boundary from a tick (which flushed first, so the batch holds every symbol whose
        stream is up); a symbol whose bar closed later in a batch of its own while fresh; the boundary
        settled once every symbol is decided or journaled."""
        if self.mode != "live":
            return
        while self._nb is not None and self._replay is None:
            b = self._nb
            marks = self._marks.get(b, {})
            if not self._ran:
                if not ((timed and self._wall >= b + self.grace) or all(sym in marks for sym in self.symbols)):
                    return
                self._boundary_batch(b, rep)
            self._late_batches(b, rep)
            if not all(sym in self._decided for sym in self.symbols):
                return
            self._settle(rep)

    def _finish_boundary(self, b: int, rep: Report, *, fresh: bool) -> None:
        """Settle boundary b now: when the decisions are still fresh, the boundary batch (if it has not run)
        and the clears' batches; then `replayed` for every symbol not decided, and the boundary moves on."""
        if fresh:
            if not self._ran:
                self._boundary_batch(b, rep)
            self._late_batches(b, rep)
        for symbol in self.symbols:
            if symbol in self._decided:
                continue
            self._decided.add(symbol)
            rep.skipped.append((b, symbol))
            for book in self.books:
                if book.opens:                             # a book that opens no trades missed no decision
                    d = book.note_skip(symbol, b, "replayed", REPLAYED)
                    self._emit(rep, (book.name, symbol, "decision", d))
        self._settle(rep)

    def _boundary_batch(self, b: int, rep: Report) -> None:
        self._minutes(b - 60, rep)                         # every turn before the boundary has run
        for book in self.books:                            # a retest expiring at the boundary lapses first
            for d in book.expire_pending(b):
                self._emit(rep, (book.name, d.symbol, "decision", d))
        marks = self._marks.get(b, {})
        symbols = [sym for sym, how in marks.items() if how == "bar"]
        self._ran = True
        self._batch(b, symbols, False, rep)

    def _late_batches(self, b: int, rep: Report) -> None:
        for symbol, _how in list(self._marks.get(b, {}).items()):
            if symbol not in self._decided:
                self._batch(b, [symbol], True, rep)

    def _batch(self, now: int, symbols: list[str], late: bool, rep: Report) -> None:
        """One batch as of the boundary: snapshots from the inputs of that moment, evaluate, decide_all
        (its ranking by the configured symbol order) and the shadow run."""
        view = self.inputs_as_of(now)
        inputs: dict[str, dict] = {}
        snaps: dict[str, Snapshot] = {}
        setups: list[Setup] = []
        for symbol in symbols:
            kw = snapshot_inputs(view, symbol, now, self.pcfg)
            snaps[symbol] = build_snapshot(symbol, now, self.bars, self.pcfg, self.baselines.get(symbol), **kw)
            inputs[symbol] = kw
            setups.extend(self.strategy.evaluate(snaps[symbol], self.bars))
            self._decided.add(symbol)
        decisions = decide_all(self.books, setups, snaps, now, self.symbols,
                               reenter=lambda snap, *a: self.strategy.reentry(snap, self.bars, *a))
        for d in decisions:
            self._emit(rep, (d.variant, d.symbol, "decision", d))
        if self.shadow is not None:
            for setup in setups:
                self.shadow.consider(setup, snaps[setup.symbol], now)
        at = self._wall if self.mode == "live" and math.isfinite(self._wall) else float(now)
        rep.batches.append(Batch(now, at, list(symbols), late, inputs, snaps, setups, decisions))

    def _settle(self, rep: Report) -> None:
        b = self._nb
        self._marks.pop(b, None)
        self._nb = b + self.step
        self._marks = {k: v for k, v in self._marks.items() if k >= self._nb}
        self._ran, self._decided = False, set()
        self._drain(rep)

    def _settle_all(self, rep: Report) -> None:
        """Settle every open boundary and run everything that waits (the end of the data, a shutdown)."""
        while self._deferred:
            self._finish_boundary(self._nb, rep, fresh=False)
        if self._nb is not None and (self._ran or self._decided):
            self._finish_boundary(self._nb, rep, fresh=False)

    # ------------------------------------------------------------------------------- the steps

    def _turn_at(self, m: int, rep: Report) -> None:
        """Minute m begins: the funding due by m, every book's expire_pending(m), then cancel_entries(m)
        while the event state as of m is a blackout (any source; a missing state counts as one)."""
        self._turned = m if self._turned is None else max(self._turned, m)
        while self._due and self._due[0][0] <= m:
            ts, symbol, rate, interval_h, mark = self._due.pop(0)
            self._settled.setdefault(symbol, deque(maxlen=_SETTLED_KEEP)).append(ts)
            self.state.settled[symbol] = (ts, rate, interval_h)
            if not self._acting(symbol, m):
                continue
            for book in self.books:
                for trade in book.settle_funding(symbol, rate, interval_h, mark, ts):
                    self._emit(rep, (book.name, symbol, "closed", trade))
            if self.shadow is not None:
                for o in self.shadow.settle_funding(symbol, rate, interval_h, mark, ts):
                    self._emit(rep, (_SHADOW, symbol, "shadow", o))
        for book in self.books:
            if book.pending:
                for d in book.expire_pending(m):
                    self._emit(rep, (book.name, d.symbol, "decision", d))
        if is_blackout(self.event_state(m)):
            for book in self.books:
                if book.pending:
                    for d in book.cancel_entries(m):
                        self._emit(rep, (book.name, d.symbol, "decision", d))

    def _fill(self, symbol: str, px: float, ts: float, bar: Bar | None, spread_frac, rep: Report, *,
              tick: bool = False) -> None:
        """A price: every book's fill_pending, the shadow's with the same in_event, then (a trade) on_tick."""
        minute = _minute(ts)
        in_event = is_real_event(self.event_state(minute))
        for book in self.books:
            res = book.fill_pending(symbol, px, ts, bar=bar, spread_frac=spread_frac, in_event=in_event)
            for d in res.decisions:
                self._emit(rep, (book.name, symbol, "decision", d))
            for pos in res.opened:
                self._emit(rep, (book.name, symbol, "opened", pos))
            for trade in res.closed:
                self._emit(rep, (book.name, symbol, "closed", trade))
        if self.shadow is not None:
            for o in self.shadow.fill_pending(symbol, px, ts, bar=bar, spread_frac=spread_frac, in_event=in_event):
                self._emit(rep, (_SHADOW, symbol, "shadow", o))
        if tick:
            tick_event = is_real_event(self._bar_event(minute + 60))
            for book in self.books:
                for trade in book.on_tick(symbol, px, px, ts, tick_event):
                    self._emit(rep, (book.name, symbol, "closed", trade))

    def _on_mark(self, symbol: str, mark: float, ts: float, rep: Report) -> None:
        for book in self.books:
            for trade in book.on_mark(symbol, mark, ts):
                self._emit(rep, (book.name, symbol, "closed", trade))

    def _late(self, symbol: str, bar: Bar, ts: float, rep: Report) -> None:
        """A late 1m bar: every book's on_late_bar and the shadow's (checked against the stop in force when
        its minute began, 6.10); no exits, no partials."""
        for book in self.books:
            for trade in book.on_late_bar(symbol, bar, ts):
                self._emit(rep, (book.name, symbol, "closed", trade))
        if self.shadow is not None:
            for o in self.shadow.on_late_bar(symbol, bar, ts):
                self._emit(rep, (_SHADOW, symbol, "shadow", o))

    def _risk_off(self, symbol: str, px: float, ts: float, opened_before, rep: Report) -> None:
        for book in self.books:
            pos = book.broker.positions.get(symbol)
            if pos is None or (opened_before is not None and not pos.opened_at < opened_before):
                continue
            worse = min(pos.stop, px) if sign(pos.side) > 0 else max(pos.stop, px)
            for trade in book.close(symbol, worse, ts, "risk_off", meta={"gap_unreplayable": True}):
                self._emit(rep, (book.name, symbol, "closed", trade))

    def _closed(self, symbol: str, out: dict[str, list[Bar]], how: str, rep: Report) -> None:
        """Bars a BarStore call closed (6.18 steps 3 and 4): 5m bars feed the volume baseline at once; 15m
        bars re-arm every book; 1m bars go through exit_inputs and every book's on_bar_1m, then the
        shadow's; a decision bar is noted closed for its boundary. Book work for a bar that ends after the
        open boundary waits for it, with its inputs read now, from the store as it stands."""
        if not out:
            return
        rep.bars.append((symbol, out))
        baseline = self.baselines.get(symbol)
        for _b in out.get("5m", ()):
            found = rolling_volume(self.bars.closed(symbol, "5m", 3))
            if found is not None and baseline is not None:
                baseline.add(*found)
        for b in out.get("15m", ()):
            end = tf_end(b.t, "15m")
            if not self._acting(symbol, end - 60):
                continue
            a15 = atr(self.bars.closed(symbol, "15m", _ATR_15M), 14)
            self._at_end(float(end), lambda r, c=b.c, a=a15, e=end: self._rearm(symbol, c, a, e), rep)
        for bar in out.get("1m", ()):
            if not self._acting(symbol, bar.t):
                continue
            end = bar.t + 60
            event = self._bar_event(end)
            xin = exit_inputs(self.bars, symbol, event, pcfg=self.pcfg)
            real = is_real_event(event)
            self._at_end(float(end), lambda r, b=bar, x=xin, e=real: self._bar_books(symbol, b, x, e, r), rep)
        for b in out.get(self.decision_tf, ()):
            self._mark(symbol, tf_end(b.t, self.decision_tf), how)

    def _rearm(self, symbol: str, close: float, atr_15m: float | None, end: int) -> None:
        for book in self.books:
            book.rearm(symbol, close, atr_15m, end)

    def _bar_books(self, symbol: str, bar: Bar, xin, in_event: bool, rep: Report) -> None:
        for book in self.books:
            for trade in book.on_bar_1m(symbol, bar, xin, in_event):
                self._emit(rep, (book.name, symbol, "closed", trade))
        if self.shadow is not None:
            for o in self.shadow.on_bar_1m(symbol, bar, xin, in_event):
                self._emit(rep, (_SHADOW, symbol, "shadow", o))
        rep.checked.append((symbol, bar.t))

    def _mark(self, symbol: str, end: int, how: str) -> None:
        """A decision bar closed: its symbol waits for its boundary's decision (a bar of a boundary already
        settled is never decided)."""
        if self._replay is not None or self._nb is None or end < self._nb:
            return
        self._marks.setdefault(end, {}).setdefault(symbol, how)

    def _emit(self, rep: Report, entry: Entry) -> None:
        rep.entries.append(entry)
        if self._sink is not None:
            self._sink(entry)

    # ------------------------------------------------------------------------------- the as-of view

    def _note_trade(self, symbol: str, ts: float) -> None:
        if ts > self.state.last_trade_ts.get(symbol, -math.inf):
            self.state.last_trade_ts[symbol] = ts
        rows = self._trade_times.setdefault(symbol, OrderedDict())
        m = _minute(ts)
        row = rows.get(m)
        if row is None:
            rows[m] = [ts, ts]
            while len(rows) > _TRADE_MINUTES:
                rows.popitem(last=False)
        else:
            row[0], row[1] = min(row[0], ts), max(row[1], ts)

    def _trade_at(self, symbol: str, now: float) -> float | None:
        """The last trade time at or before now (within a minute known only by its first and last trade, a
        lower bound: older, so never fresher than it was)."""
        best = None
        for m, (first, last) in (self._trade_times.get(symbol) or {}).items():
            if m + 60 <= now or last <= now:
                cand = last
            elif first <= now:
                cand = first
            else:
                continue
            best = cand if best is None or cand > best else best
        if best is None:
            t = self.state.last_trade_ts.get(symbol)
            if _finite(t) and t <= now:
                best = float(t)
        return best

    def _book_at(self, symbol: str, now: float):
        best = None
        for b in self._book_hist.get(symbol, ()):
            ts = getattr(b, "ts", None)
            if _finite(ts) and ts <= now and (best is None or ts >= best.ts):
                best = b
        if best is None:
            b = (self.state.book or {}).get(symbol)
            ts = getattr(b, "ts", None)
            if b is not None and _finite(ts) and ts <= now:
                best = b
        return best

    def _index(self, symbol: str) -> int:
        return self.symbols.index(symbol) if symbol in self.symbols else len(self.symbols)


def _bar_t(bar) -> int | None:
    """The open time of a closed whole-minute bar, else None."""
    if getattr(bar, "closed", None) is not True:
        return None
    t = getattr(bar, "t", None)
    if not _finite(t) or t % 60 != 0:
        return None
    return int(t)
