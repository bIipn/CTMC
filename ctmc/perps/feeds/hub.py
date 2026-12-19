"""Market-data hub for the perps paper desk (docs/PERPS_SPEC.md 6.14).

One bar venue serves candles, trades, market context, books and funding history for every symbol,
and the hub is where that series is kept honest:

* A reconnect, or a trade that arrives one or more whole minutes after the previous one, holds the
  symbol's new trades until the same venue's REST has backfilled the missing minutes. The bars go
  out first (sink.on_bars, replayed=True), then the minutes REST covered without a bar
  (sink.on_empty), then the held trades in order. Nothing is invented: a minute is empty only when
  REST says so, and an answer that misses a minute we saw trades in is not trusted.
* A backfill that still fails after gap_buffer_s releases the held trades and keeps the range. It is
  retried every 60 s while REST still reaches its start (min(rest_reach_s, 24 h)) and reported lost
  exactly once (sink.on_gap_lost) when it falls out of reach. A later backfill starts after the
  minutes a kept range holds, so no minute is ever delivered twice.
* A REST call that has not answered after REST_TIMEOUT_S (or by the backfill's deadline) counts as
  failed, so a call stuck on the network can stall neither the gap rules nor a range's aging out.
* When the venue's trade stream and its REST have both failed for venue_failover_s, the next venue
  in sources.bars that answers takes over (sink.on_venue), and every range the old venue can no
  longer fill is reported lost at once: bars of two venues never meet in one range.
* Every configured liquidation source runs at the same time.
* A source that refuses this region (HTTP 451, or a 403 whose body names the region) is off for the rest
  of the run, for bars and liquidations alike: it is logged once and asked nothing more, a bar venue fails
  over at once instead of after venue_failover_s, and status() and blocked() show it until a restart.

Memory is bounded. HOLD_MAX trades per symbol are held while a backfill runs: a held trade takes
about 250 bytes, so the cap is about 5 MB per symbol, over three minutes of a busy BTC stream at
100 trades/s, which covers a default hold (the rest of the reconnect minute, SETTLE_S, then
gap_buffer_s = 120 s). At the cap the oldest held trade is dropped and counted, and the backfill range
widens to cover its minute, so the venue's bar replaces what was dropped. At most MAX_RANGES failed
ranges are kept; at that cap the oldest is reported lost rather than forgotten.

Venue modules are imported lazily from VENUE_CLASSES inside a function, so importing the hub loads
no venue module and no websocket library. Clocks and sleeps are injected (rule 9).
"""
from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
import math
import re
import time
from collections import deque
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Protocol, Sequence

from ctmc.perps.config import PERPS_DEFAULTS
from ctmc.perps.feeds.base import (EARLIEST_TS, Blocked, Connect, FeedError, RateLimited, clean_text, sane_ts,
                                   valid_bar)
from ctmc.perps.models import (SIDES, SYMBOLS, TF_SECONDS, Bar, BookSnapshot, FeedStatus, Liquidation,
                               MarketCtx, Trade)

if TYPE_CHECKING:
    import httpx

log = logging.getLogger(__name__)

# Timing, in seconds.
CTX_POLL_S = 15.0              # market context: one call for every symbol
BOOK_POLL_S = 10.0             # order book: one call per symbol
RANGE_RETRY_S = 60.0           # a range that could not be backfilled is asked for again this often ...
RANGE_WINDOW_MAX_S = 86400.0   # ... while its start is within min(rest_reach_s, 24 h)
BACKOFF_START_S = 1.0          # a failed stream or poll restarts after 1 s, doubling ...
BACKOFF_MAX_S = 60.0           # ... up to 60 s, and back to 1 s once it delivered again
RATE_LIMIT_MIN_S = 30.0        # a venue that said "slow down" is left alone at least this long
RETRY_AFTER_MAX_S = 3600.0     # a venue's retry_after is honoured up to an hour
SETTLE_S = 5.0                 # REST is asked for a minute only this long after it closed (venue time)
REST_TIMEOUT_S = 30.0          # a REST call that has not answered by then counts as failed (injected clock)
WATCH_S = 5.0                  # how often the failover rule is checked
REST_CHECK_S = 30.0            # while the stream is down, REST is asked at least this often (failover rule)
LIQ_SETTLE_S = 30.0            # a liquidation stream counts as connected after a message or this long up
ANCHOR_MAX_AGE_S = 3600.0      # a 1m backfill ending this recently anchors the gap rule before the first trade

# Memory bounds.
HOLD_MAX = 20_000              # trades held per symbol while a backfill runs (see the module docstring)
MAX_RANGES = 48                # failed ranges kept; at the cap the oldest is reported lost
NEED_MAX = 512                 # minutes per range known to hold trades (checked against the REST answer)
LOST_KEPT = 32                 # recent lost ranges named in status
SKEW_SAMPLES = 64              # recent receive-minus-venue time differences per symbol
SKEW_MAX_S = 300.0

# Requests.
PAGE_BARS = 1000               # bars per candles request when paging
MAX_BACKFILL_BARS = 100_000    # one backfill call covers at most this many bars
PROBE_BARS = 10                # choose_venue asks for the last 10 one-minute bars
NATIVE_TFS: tuple[str, ...] = ("1m", "5m", "15m", "30m", "1h", "4h", "1d")

# Source name -> (module, class). Imported only when a hub first needs its sources.
VENUE_CLASSES: dict[str, tuple[str, str]] = {
    "hyperliquid": ("ctmc.perps.feeds.hyperliquid", "HyperliquidSource"),
    "binance": ("ctmc.perps.feeds.binance", "BinanceSource"),
    "bybit": ("ctmc.perps.feeds.bybit", "BybitSource"),
    "okx": ("ctmc.perps.feeds.okx", "OkxSource"),
}

_DELIVERED, _SKIPPED, _HOLD = "delivered", "skipped", "hold"
_HTTP_CODE = re.compile(r"HTTP (\d{3})")


class FeedSink(Protocol):
    """What the hub delivers to (PerpsEngine implements it). Every callback is synchronous; an
    exception it raises is counted by the hub and never stops a feed."""

    def on_trade(self, symbol: str, trade: Trade, recv_ts: float) -> None: ...

    def on_ctx(self, ctx: MarketCtx) -> None: ...

    def on_book(self, book: BookSnapshot) -> None: ...

    def on_liquidation(self, liq: Liquidation) -> None: ...

    def on_bars(self, symbol: str, tf: str, bars: list[Bar], replayed: bool) -> None: ...

    def on_empty(self, symbol: str, start: int, end: int) -> None: ...         # minutes with no trades

    def on_gap_lost(self, symbol: str, start: int, end: int) -> None: ...      # can never be backfilled

    def on_venue(self, venue: str, reason: str) -> None: ...


# ----------------------------------------------------------------------------------------------
# Internal records
# ----------------------------------------------------------------------------------------------

@dataclass
class _Health:
    """One (source, kind) as status() reports it."""
    ok: bool | None = None
    last_ts: float | None = None       # our clock: the last good answer or message
    error: str = ""
    dropped: int = 0                   # rows the hub refused
    sink_errors: int = 0
    sink_error: str = ""


@dataclass
class _Sym:
    """Trade state of one symbol on the bar venue."""
    mark: int | None = None            # minute of the last trade delivered, or the last minute a backfill delivered
    whole: bool = False                # that minute came complete from REST (a bar or a confirmed empty minute)
    anchor_only: bool = False          # mark came from a seeding backfill, not from the stream
    reconnected: bool = False          # the stream (re)connected since the last delivered trade
    live: bool = False                 # a trade arrived on the current connection
    holding: bool = False              # new trades wait for a backfill
    held: deque = field(default_factory=deque)     # (Trade, recv_ts), or None where the stream reconnected
    front_marker: bool = False         # the cap dropped a reconnect marker from the front
    start: int = 0                     # the held range starts here ...
    min_end: int = 0                   # ... and the backfill must reach at least this minute (exclusive)
    need: set = field(default_factory=set)         # minutes in the range known to hold trades
    hold_since: float = 0.0
    job: asyncio.Task | None = None
    last_recv: float | None = None     # our receive time of the last delivered trade
    noted: int | None = None           # the last minute a delivered trade was noted in the failed ranges
    skews: deque = field(default_factory=lambda: deque(maxlen=SKEW_SAMPLES))
    newest: float | None = None        # venue time of the newest trade received (capped at our clock)
    bad: int = 0                       # malformed trades refused
    capped: int = 0                    # held trades dropped at the cap
    superseded: int = 0                # held trades replaced by the venue's complete bars
    sink_errors: int = 0
    sink_error: str = ""


@dataclass(eq=False)
class _Range:
    """A 1m range of the bar venue that could not be backfilled yet (identity, not value, equality)."""
    symbol: str
    start: int
    end: int
    venue: str
    next_try: float
    need: set = field(default_factory=set)
    seq: int = 0
    tries: int = 0
    error: str = ""


class _Incomplete(FeedError):
    """The venue's answer misses a minute we know had trades, or hid malformed rows: not trusted."""


class _Paused(RateLimited):
    """A REST call skipped while the venue's rate limit is waited out (no request was sent)."""


class _StillBlocked(Blocked):
    """A call skipped while the source is blocked for this region (no request was sent)."""


# ----------------------------------------------------------------------------------------------
# Pure helpers
# ----------------------------------------------------------------------------------------------

def _minute(ts: float) -> int:
    return int(math.floor(float(ts) / 60.0)) * 60


def _finite(value: Any) -> bool:
    """A real number (never a bool) that is finite; an int too large for a float is not one."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _median(values) -> float | None:
    data = sorted(values)
    if not data:
        return None
    mid = len(data) // 2
    return float(data[mid]) if len(data) % 2 else (data[mid - 1] + data[mid]) / 2.0


def _error_text(exc: BaseException) -> str:
    return clean_text(str(exc) or type(exc).__name__)


def _blocked_detail(exc: BaseException | str) -> str:
    """The owner-facing text for a region block, keeping the venue's HTTP status (451 by default)."""
    found = _HTTP_CODE.search(str(exc))
    return f"blocked in this region (HTTP {found.group(1) if found else '451'}); skipped until restart"


def _retry_after(exc: BaseException) -> float:
    value = getattr(exc, "retry_after", None)
    if not _finite(value) or value < 0:
        return 0.0
    return min(float(value), RETRY_AFTER_MAX_S)


def _wait_after(exc: BaseException, delay: float) -> float:
    """How long to wait before trying again: the backoff step, at least 30 s (or retry_after) after
    a rate limit; a call skipped during a pause waits only for the pause to end."""
    if isinstance(exc, _Paused):
        return max(delay, _retry_after(exc))
    if isinstance(exc, RateLimited):
        return max(delay, RATE_LIMIT_MIN_S, _retry_after(exc))
    return delay


def _empty_runs(bars: Sequence[Bar], start: int, end: int) -> list[tuple[int, int]]:
    """[start, end) runs of whole minutes that have no bar."""
    have = {b.t for b in bars}
    runs: list[tuple[int, int]] = []
    run_start: int | None = None
    for t in range(int(start), int(end), 60):
        if t in have:
            if run_start is not None:
                runs.append((run_start, t))
                run_start = None
        elif run_start is None:
            run_start = t
    if run_start is not None:
        runs.append((run_start, int(end)))
    return runs


def _merge(ranges: list[tuple[str, int, int]], order: Sequence[str]) -> list[tuple[str, int, int]]:
    """Overlapping or touching ranges of one symbol merged; symbols in `order`, then by start."""
    rank = {s: i for i, s in enumerate(order)}
    out: list[tuple[str, int, int]] = []
    for symbol, a, b in sorted(ranges, key=lambda r: (rank.get(r[0], len(rank)), r[0], r[1], r[2])):
        if b <= a:
            continue
        if out and out[-1][0] == symbol and a <= out[-1][2]:
            out[-1] = (symbol, out[-1][1], max(out[-1][2], b))
        else:
            out.append((symbol, a, b))
    return out


def _drops(src: Any, kind: str) -> int:
    dropped = getattr(src, "dropped", None)
    value = dropped.get(kind, 0) if isinstance(dropped, dict) else 0
    return value if isinstance(value, int) else 0


def _cancelling() -> bool:
    """True when the running task was really asked to stop (a stray CancelledError from a source is not that)."""
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


def _valid_trade(trade: Any, venue: str, now: float) -> bool:
    return (isinstance(trade, Trade) and trade.source == venue and trade.side in SIDES
            and _finite(trade.px) and trade.px > 0 and _finite(trade.sz) and trade.sz > 0
            and _finite(trade.ts) and sane_ts(float(trade.ts), now))


def _valid_ctx(ctx: Any, symbol: str, venue: str, now: float) -> bool:
    if not isinstance(ctx, MarketCtx) or ctx.symbol != symbol or ctx.source != venue:
        return False
    if not _finite(ctx.ts) or not sane_ts(float(ctx.ts), now):
        return False
    for value in (ctx.mark, ctx.index, ctx.mid):
        if value is not None and not (_finite(value) and value > 0):
            return False
    if ctx.funding_rate is not None and not (_finite(ctx.funding_rate) and abs(ctx.funding_rate) < 1):
        return False
    if ctx.funding_interval_h is not None and not (_finite(ctx.funding_interval_h) and 0 < ctx.funding_interval_h <= 24):
        return False
    for value in (ctx.open_interest, ctx.day_volume_usd):
        if value is not None and not (_finite(value) and value >= 0):
            return False
    return True


def _valid_book(book: Any, symbol: str, venue: str, now: float) -> bool:
    if not isinstance(book, BookSnapshot) or book.symbol != symbol or book.source != venue:
        return False
    if not _finite(book.ts) or not sane_ts(float(book.ts), now):
        return False
    for levels in (book.bids, book.asks):
        if not isinstance(levels, (list, tuple)) or len(levels) > 5000:
            return False
        for level in levels:
            if not (isinstance(level, (tuple, list)) and len(level) == 2 and all(_finite(x) and x > 0 for x in level)):
                return False
    if any(a[0] < b[0] for a, b in zip(book.bids, book.bids[1:])):        # bids best (highest) first
        return False
    if any(a[0] > b[0] for a, b in zip(book.asks, book.asks[1:])):        # asks best (lowest) first
        return False
    return not (book.bids and book.asks and book.bids[0][0] >= book.asks[0][0])


def _valid_liq(liq: Any, source: str, symbols: Sequence[str], now: float) -> bool:
    return (isinstance(liq, Liquidation) and liq.source == source and liq.symbol in symbols and liq.side in SIDES
            and _finite(liq.px) and liq.px > 0 and _finite(liq.sz) and liq.sz > 0
            and _finite(liq.ts) and sane_ts(float(liq.ts), now))


def _settings(pcfg: Any) -> dict:
    """The hub's settings from the validated perps section, with the defaults where one is unusable."""
    pcfg = pcfg if isinstance(pcfg, dict) else {}
    given = pcfg.get("sources") if isinstance(pcfg.get("sources"), dict) else {}

    def names(key: str) -> list[str]:
        value = given.get(key, PERPS_DEFAULTS["sources"][key])
        if not isinstance(value, (list, tuple)):
            value = PERPS_DEFAULTS["sources"][key]
        return list(dict.fromkeys(v for v in value if isinstance(v, str) and v))

    def seconds(key: str) -> float:
        value = pcfg.get(key, PERPS_DEFAULTS[key])
        return float(value) if _finite(value) and value > 0 else float(PERPS_DEFAULTS[key])

    stale = {k: float(v) for k, v in PERPS_DEFAULTS["stale_after_s"].items()}
    if isinstance(pcfg.get("stale_after_s"), dict):
        stale.update({k: float(v) for k, v in pcfg["stale_after_s"].items() if _finite(v) and v > 0})
    symbols = pcfg.get("symbols") if isinstance(pcfg.get("symbols"), (list, tuple)) else SYMBOLS
    symbols = [s for s in symbols if isinstance(s, str)]
    return {"bars": names("bars"), "liqs": names("liquidations"), "failover_s": seconds("venue_failover_s"),
            "buffer_s": seconds("gap_buffer_s"), "stale": stale,
            "symbols": [s for s in dict.fromkeys(symbols) if s in SYMBOLS] or list(SYMBOLS)}


def _build(name: str, http: Any, connect: Connect | None, clock: Callable[[], float]) -> Any:
    """Import and construct one venue source. The import happens here, never when the hub is imported."""
    spec = VENUE_CLASSES.get(name)
    if spec is None:
        raise ValueError(f"unknown source {name!r}")
    module = importlib.import_module(spec[0])
    return getattr(module, spec[1])(http, connect=connect, clock=clock)


# ----------------------------------------------------------------------------------------------
# The hub
# ----------------------------------------------------------------------------------------------

class FeedHub:
    """Market data for the perps engine: one bar venue for every symbol, plus every liquidation source."""

    def __init__(self, pcfg: dict, http: httpx.AsyncClient, sink: FeedSink | None = None, *,
                 clock=time.time, connect: Connect | None = None, sleep=asyncio.sleep, sources=None) -> None:
        self.pcfg = pcfg
        self.http = http
        self.sink = sink
        self.clock = clock
        self.connect = connect
        self.sleep = sleep
        self.venue: str | None = None
        cfg = _settings(pcfg)
        self._bar_names: list[str] = cfg["bars"]
        self._liq_names: list[str] = cfg["liqs"]
        self._failover_s: float = cfg["failover_s"]
        self._buffer_s: float = cfg["buffer_s"]
        self._stale: dict[str, float] = cfg["stale"]
        self._default_symbols: list[str] = cfg["symbols"]
        if sources is None:
            self._given: dict[str, Any] | None = None
        elif hasattr(sources, "items"):
            self._given = dict(sources.items())
        else:
            self._given = {getattr(s, "name", ""): s for s in sources}
        self._sources: dict[str, Any] | None = None
        self._unavailable: dict[str, str] = {}         # source -> why it cannot be used
        self._health: dict[tuple[str, str], _Health] = {}
        self._blocked_text: dict[str, str] = {}        # source -> why it is off for the rest of the run
        self._pause_until: dict[str, float] = {}
        self._states: dict[str, _Sym] = {}
        self._symbols: list[str] = []
        self._ranges: list[_Range] = []
        self._range_seq = 0
        self._lost: deque = deque(maxlen=LOST_KEPT)    # (symbol, start, end, venue, reported at)
        self._jobs: set[asyncio.Task] = set()
        self._epoch = 0                                # bumped at every venue switch
        self._stream_up = False
        self._stream_down_since: float | None = None
        self._rest_down_since: float | None = None
        self._rest_seen: float | None = None           # last REST outcome of the bar venue
        self._next_failover = 0.0
        self._liq_up: dict[str, float] = {}            # source -> start of its running stream
        self._liq_heard: set[str] = set()
        self._progress: dict[tuple[str, str], int] = {}
        self._book_ok: dict[str, float] = {}           # symbol -> time of the last sound book
        self._gave_up = 0
        self._faults = 0
        self._logged: dict[str, float] = {}

    # -- public API ------------------------------------------------------------------------------

    def bind(self, sink: FeedSink) -> None:
        """Set the receiver of every delivery (the engine binds itself after building the hub)."""
        self.sink = sink

    async def choose_venue(self) -> str | None:
        """Probe sources.bars in order with a small candles request; the first that answers becomes
        the bar venue and is returned. A source that refused this region is skipped without a request
        for the rest of the run. None when no source answers (the current venue, if any, is kept)."""
        self._ensure_sources()
        for name in self._bar_names:
            if await self._probe(name):
                self.venue = name
                self._rest_seen = self.clock()         # its REST just answered
                return name
        return None

    async def backfill(self, symbol: str, tf: str, start: float, end: float) -> list[Bar]:
        """Closed bars of the bar venue that open in [start, end), oldest first, one per open time.

        Native intervals only (1m 5m 15m 30m 1h 4h 1d); anything else is a ValueError. Paged in
        requests of at most PAGE_BARS bars. 1m bars served before a symbol's first trade anchor the
        gap rule, so a hole between the engine's start-up replay and the first trade is backfilled."""
        if not isinstance(tf, str) or tf not in NATIVE_TFS:
            raise ValueError(f"backfill serves the venue's native intervals ({', '.join(NATIVE_TFS)}), "
                             f"not {clean_text(repr(tf), 20)}")
        if not isinstance(symbol, str) or symbol not in SYMBOLS:
            raise ValueError(f"unknown symbol {clean_text(repr(symbol), 20)}; expected one of {', '.join(SYMBOLS)}")
        if not (_finite(start) and _finite(end)):
            raise ValueError("start and end must be finite epoch seconds")
        step = TF_SECONDS[tf]
        lo = math.ceil(max(float(start), EARLIEST_TS) / step) * step
        hi = float(end)
        if hi <= lo:
            return []
        if (hi - lo) / step > MAX_BACKFILL_BARS:
            raise ValueError(f"a backfill covers at most {MAX_BACKFILL_BARS} bars; split the range")
        venue = self.venue
        if venue is None or self._src(venue) is None:
            raise FeedError("no bar venue chosen yet")
        bars, _ = await self._fetch(venue, symbol, tf, lo, hi)
        if tf == "1m" and bars and venue == self.venue:
            self._anchor(symbol, bars[-1].t)
        return bars

    async def funding_history(self, symbol: str, start: float, end: float) -> list[tuple[float, float, float]]:
        """(time, rate, interval_h) funding settlements of the bar venue with time in [start, end), oldest
        first: the end is left out, as the venue sources serve it, so windows laid end to end never return
        a settlement twice. An empty window asks the venue nothing."""
        if not isinstance(symbol, str) or symbol not in SYMBOLS:
            raise ValueError(f"unknown symbol {clean_text(repr(symbol), 20)}; expected one of {', '.join(SYMBOLS)}")
        if not (_finite(start) and _finite(end)):
            raise ValueError("start and end must be finite epoch seconds")
        venue = self.venue
        src = self._src(venue) if venue is not None else None
        if venue is None or src is None:
            raise FeedError("no bar venue chosen yet")
        if "funding" not in self._kinds(venue):
            raise NotImplementedError(f"{venue} does not serve funding history")
        if end <= start:
            return []
        rows = await self._rest(venue, "funding", src.funding_history, symbol, float(start), float(end))
        if not isinstance(rows, (list, tuple)):
            raise FeedError(f"{venue}: the funding history answer is not a list")
        now = self.clock()
        found: dict[float, tuple[float, float, float]] = {}
        refused = 0
        for row in rows:
            try:
                ts, rate, interval = row
            except (TypeError, ValueError):
                refused += 1
                continue
            if not (_finite(ts) and _finite(rate) and _finite(interval)) or not sane_ts(float(ts), now) \
                    or abs(rate) >= 1 or not 0 < interval <= 24:
                refused += 1
                continue
            if start <= ts < end:
                found.setdefault(float(ts), (float(ts), float(rate), float(interval)))
        if refused:
            self._h(venue, "funding").dropped += refused
        return [found[t] for t in sorted(found)]

    async def run(self, symbols: Sequence[str]) -> None:
        """Supervise every feed until cancelled. Never raises anything but CancelledError: a failed
        part restarts with backoff, and a fault in the hub itself restarts the whole set."""
        delay = BACKOFF_START_S
        while True:
            try:
                await self._run(symbols)
            except asyncio.CancelledError:
                if _cancelling():
                    raise
                self._fault(FeedError("a feed task ended cancelled although nobody stopped the hub"))
            except Exception as exc:                  # a hub fault: log it, wait, start again
                self._fault(exc)
            await self.sleep(delay)
            delay = min(delay * 2, BACKOFF_MAX_S)

    def status(self) -> list[FeedStatus]:
        """Health rows per (source, kind): each bar source's candles, the venue's trades (one row per
        symbol, named in FeedStatus.symbol), ctx, book and funding, then each liquidation source. Every
        other row is a whole-source row (symbol ""). last_ts is our clock's time of the last good message
        or answer."""
        now = self.clock()
        rows = [self._candles_row(name, now) for name in self._bar_names]
        venue = self.venue
        if venue is not None and self._built(venue) is not None:
            rows.extend(self._trades_row(venue, symbol, now) for symbol in self._symbols)
            kinds = self._built_kinds(venue)
            if "ctx" in kinds and (self._symbols or (venue, "ctx") in self._health):
                rows.append(self._poll_row(venue, "ctx", now))
            if "book" in kinds and self._symbols:
                rows.append(self._book_row(venue, now))
            if (venue, "funding") in self._health:
                rows.append(self._poll_row(venue, "funding", now, fresh_s=math.inf))
        rows.extend(self._liq_row(name, now) for name in self._liq_names)
        return rows

    def liq_sources(self) -> dict[str, float]:
        """{source: connected since} for each liquidation stream that is up: it delivered a message,
        or it has stayed connected LIQ_SETTLE_S without failing. A source blocked in this region never
        counts, even while a connection it opened before the block is still winding down."""
        now = self.clock()
        out: dict[str, float] = {}
        for name in self._liq_names:
            since = self._liq_up.get(name)
            if since is not None and not self._is_blocked(name) \
                    and (name in self._liq_heard or now - since >= LIQ_SETTLE_S):
                out[name] = since
        return out

    def blocked(self) -> dict[str, str]:
        """{source: why} for every source that refused this region, for example {"binance": "blocked in
        this region (HTTP 451); skipped until restart"}. Such a source stays off until the hub restarts."""
        return dict(self._blocked_text)

    def rest_reach_s(self, venue: str) -> float | None:
        """How far back `venue`'s REST serves 1m bars, in seconds; None when it serves none (a liquidation-only
        source) or the venue is not configured. The engine reads it to tell a replayable downtime (6.21)."""
        reach = getattr(self._src(venue), "rest_reach_s", None) if isinstance(venue, str) else None
        return float(reach) if _finite(reach) and reach > 0 else None

    # -- sources ---------------------------------------------------------------------------------

    def _ensure_sources(self) -> dict[str, Any]:
        """Every configured source, built on first use: injected ones as given, the others imported
        lazily from VENUE_CLASSES. A source that cannot be built is noted, never raised."""
        if self._sources is not None:
            return self._sources
        built: dict[str, Any] = {}
        for name in dict.fromkeys(self._bar_names + self._liq_names):
            if self._given is not None:
                if name in self._given and self._given[name] is not None:
                    built[name] = self._given[name]
                else:
                    self._unavailable[name] = "no source was given for it"
                continue
            try:
                built[name] = _build(name, self.http, self.connect, self.clock)
            except Exception as exc:
                self._unavailable[name] = f"could not start: {_error_text(exc)}"
                log.warning("perps source %s could not start: %s", name, _error_text(exc))
        self._sources = built
        return built

    def _src(self, name: str | None) -> Any:
        return self._ensure_sources().get(name) if name is not None else None

    def _built(self, name: str) -> Any:
        return (self._sources or {}).get(name)

    def _built_kinds(self, name: str) -> frozenset:
        kinds = getattr(self._built(name), "kinds", None)
        return frozenset(kinds) if isinstance(kinds, (set, frozenset)) else frozenset()

    def _kinds(self, name: str) -> frozenset:
        self._ensure_sources()
        return self._built_kinds(name)

    def _h(self, source: str, kind: str) -> _Health:
        return self._health.setdefault((source, kind), _Health())

    def _window(self, venue: str) -> float:
        """How far back a failed range of `venue` is still worth asking for: min(rest_reach_s, 24 h)."""
        reach = getattr(self._built(venue), "rest_reach_s", 0.0)
        return min(float(reach), RANGE_WINDOW_MAX_S) if _finite(reach) and reach > 0 else 0.0

    # -- blocks, rate limits and REST health -----------------------------------------------------

    def _is_blocked(self, name: str, now: float | None = None) -> bool:
        """True once `name` refused this region: it stays off for the rest of the run (`now` is unused)."""
        return name in self._blocked_text

    def _block(self, name: str, exc: BaseException) -> None:
        """Turn off a source that refuses this region for the rest of the run, logged once. A venue that
        refuses a region does not change its mind within hours, and asking again would only knock on a
        closed door (a silent websocket, in Binance's case) while the status flips between states."""
        if isinstance(exc, _StillBlocked) or name in self._blocked_text:
            return
        self._blocked_text[name] = _blocked_detail(exc)
        log.warning("perps source %s is %s", name, self._blocked_text[name])

    async def _rest(self, name: str, kind: str, fn: Callable[..., Awaitable[Any]], *args: Any,
                    limit: float = REST_TIMEOUT_S) -> Any:
        """One REST call to a source. No request goes out while the source is blocked or a rate limit
        is being waited out; a call still unanswered after `limit` seconds counts as failed; every
        outcome updates health and the failover clock."""
        now = self.clock()
        if self._is_blocked(name, now):
            exc = _StillBlocked(self._blocked_text.get(name, "blocked in this region"))
            self._rest_failed(name, kind, exc)
            raise exc
        pause = self._pause_until.get(name, 0.0)
        if pause > now:
            raise _Paused(f"{name}: waiting out a rate limit", pause - now)
        try:
            out = await self._within(fn(*args), limit, f"{name}: no {kind} answer within {limit:.0f} s")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._rest_failed(name, kind, exc)
            raise
        self._rest_ok(name, kind)
        return out

    async def _within(self, call: Awaitable[Any], limit: float, why: str) -> Any:
        """Await `call`, giving up after `limit` seconds of the injected clock: a call that hangs must not
        stall the backfill, the range retries (and their aging out) or a poll behind it. A call that
        ends cancelled without anyone cancelling us is a failed call, not a reason to stop."""
        job = asyncio.ensure_future(call)
        timer = asyncio.ensure_future(self.sleep(max(float(limit), 0.0)))
        try:
            await asyncio.wait((job, timer), return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            job.cancel()
            timer.cancel()
            raise
        timer.cancel()
        if not job.done():
            job.cancel()
            raise FeedError(why)
        if job.cancelled():
            raise FeedError(why.split(":")[0] + ": the call was cancelled")
        return job.result()

    def _rest_failed(self, name: str, kind: str, exc: BaseException) -> None:
        now = self.clock()
        h = self._h(name, kind)
        h.ok = False
        if isinstance(exc, Blocked):
            self._block(name, exc)
            h.error = self._blocked_text.get(name) or _blocked_detail(exc)
        else:
            h.error = _error_text(exc)
        if isinstance(exc, RateLimited) and not isinstance(exc, _Paused):
            until = now + max(RATE_LIMIT_MIN_S, _retry_after(exc))
            self._pause_until[name] = max(self._pause_until.get(name, 0.0), until)
        if name == self.venue:
            self._rest_seen = now
            if self._rest_down_since is None:
                self._rest_down_since = now

    def _rest_ok(self, name: str, kind: str) -> None:
        h = self._h(name, kind)
        h.ok, h.last_ts, h.error = True, self.clock(), ""
        if name == self.venue:
            self._rest_seen = h.last_ts
            self._rest_down_since = None

    async def _probe(self, name: str) -> bool:
        """True when `name` answers a small 1m candles request with at least one sound recent bar."""
        src = self._src(name)
        if src is None:
            return False
        kinds = self._built_kinds(name)
        if "candles" not in kinds or "trades" not in kinds:
            return False                       # it cannot be the bar venue: never asked
        now = self.clock()
        if self._is_blocked(name, now):
            return False
        end = _minute(now)
        start = end - PROBE_BARS * 60
        symbol = (self._symbols or self._default_symbols or list(SYMBOLS))[0]
        try:
            rows = await self._rest(name, "candles", src.candles, symbol, "1m", start, end)
            bars, _ = self._clean(rows, name, "1m", start, end, self.clock())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if isinstance(exc, FeedError) and not isinstance(exc, (_Paused, _StillBlocked)) \
                    and self._h(name, "candles").ok is not False:
                self._rest_failed(name, "candles", exc)
            return False
        if not bars:
            h = self._h(name, "candles")
            h.ok, h.error = False, "answered without any recent bar"
            return False
        return True

    # -- candles ---------------------------------------------------------------------------------

    def _clean(self, rows: Any, venue: str, tf: str, lo: float, hi: float, now: float) -> tuple[list[Bar], int]:
        """Closed, sound bars of `venue` opening in [lo, hi), oldest first, the first copy of each open
        time kept, src stamped. Also the number of rows refused as malformed or foreign."""
        if not isinstance(rows, (list, tuple)):
            raise FeedError(f"{venue}: the candles answer is not a list")
        step = TF_SECONDS[tf]
        out: dict[int, Bar] = {}
        refused = 0
        for row in rows:
            if not isinstance(row, Bar) or row.closed is not True or row.src not in ("", venue):
                refused += 1
                continue
            t = row.t
            if not _finite(t) or t != int(t) or int(t) % step:
                refused += 1
                continue
            t = int(t)
            if not lo <= t < hi or t + step > now or t in out:
                continue                       # outside the window, still forming, or a second copy
            if not valid_bar(row):             # never raises: text, a bool or a huge int is just invalid
                refused += 1
                continue
            out[t] = row if (row.src == venue and type(row.t) is int) else replace(row, t=t, src=venue)
        return [out[t] for t in sorted(out)], refused

    async def _fetch(self, venue: str, symbol: str, tf: str, lo: float, hi: float,
                     limit: float = REST_TIMEOUT_S) -> tuple[list[Bar], bool]:
        """Bars of `venue` opening in [lo, hi), paged; also whether any row was refused, here or by the
        source (a refused row hides a minute, so its absence must not read as an empty minute)."""
        src = self._src(venue)
        if src is None:
            raise FeedError(f"{venue}: source unavailable")
        window = PAGE_BARS * TF_SECONDS[tf]
        found: dict[int, Bar] = {}
        dirty = False
        a = lo
        while a < hi:
            b = min(hi, a + window)
            before = _drops(src, "candles")
            rows = await self._rest(venue, "candles", src.candles, symbol, tf, a, b, limit=limit)
            dirty = dirty or _drops(src, "candles") != before
            bars, refused = self._clean(rows, venue, tf, a, b, self.clock())
            if refused:
                dirty = True
                self._h(venue, "candles").dropped += refused
            for bar in bars:
                found.setdefault(bar.t, bar)
            a = b
        return [found[t] for t in sorted(found)], dirty

    def _anchor(self, symbol: str, last_t: int) -> None:
        """A seeding backfill reached `last_t`: until the symbol's first trade, the gap rule starts there."""
        st = self._states.setdefault(symbol, _Sym())
        if st.holding or (st.mark is not None and not st.anchor_only):
            return
        if last_t + 60 < self.clock() - ANCHOR_MAX_AGE_S:
            return
        if st.mark is None or last_t > st.mark:
            st.mark, st.whole, st.anchor_only = int(last_t), True, True

    # -- run -------------------------------------------------------------------------------------

    def _symbols_from(self, symbols: Any) -> list[str]:
        if symbols is None:
            given: list = list(self._default_symbols)
        elif isinstance(symbols, str):
            given = [symbols]
        else:
            try:
                given = list(symbols)
            except TypeError:
                given = []
        out = [s for s in dict.fromkeys(s for s in given if isinstance(s, str)) if s in SYMBOLS]
        unknown = [clean_text(repr(s), 20) for s in given if not (isinstance(s, str) and s in SYMBOLS)]
        if unknown:
            log.warning("perps feed hub ignores unknown symbols: %s", ", ".join(unknown[:5]))
        return out

    async def _run(self, symbols: Any) -> None:
        syms = self._symbols_from(symbols)
        self._symbols = syms
        self._ensure_sources()
        for symbol in syms:
            self._states.setdefault(symbol, _Sym())
        tasks: list[asyncio.Task] = []
        try:
            if not syms:
                log.warning("perps feed hub has no known symbol to follow; idle")
                await asyncio.Event().wait()
            tasks.append(asyncio.create_task(self._venue_loop(syms), name="perps-hub-venue"))
            for name in self._liq_names:
                if self._built(name) is not None and "liquidations" in self._built_kinds(name):
                    tasks.append(asyncio.create_task(
                        self._supervise(name, "liquidations", self._liq_attempter(name, syms)),
                        name=f"perps-hub-liq-{name}"))
            tasks.append(asyncio.create_task(self._range_loop(), name="perps-hub-ranges"))
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._stop_all()

    def _stop_all(self) -> None:
        """After the run: held trades are dropped (nothing is delivered after a stop; the next start's
        reconnect backfills the same minutes), and no stream counts as connected."""
        self._epoch += 1
        for st in self._states.values():
            st.holding, st.front_marker, st.live, st.job = False, False, False, None
            st.held.clear()
        self._stream_up = False
        self._liq_up.clear()
        self._liq_heard.clear()

    async def _supervise(self, source: str, kind: str, attempt: Callable[[], Awaitable[None]],
                         on_fail: Callable[[BaseException], None] | None = None,
                         progress: tuple[str, str] | None = None) -> None:
        """Run one feed until the run ends. After a failure it restarts in 1 s doubling to 60 s (back to 1 s
        once it delivered again), at least 30 s after a rate limit (or retry_after). It stops for good when
        the source is blocked in this region (here or by any other call) or turns out not to serve the kind."""
        key = progress or (source, kind)
        delay = BACKOFF_START_S
        while True:
            if self._is_blocked(source):
                h = self._h(source, kind)
                h.ok, h.error = False, self._blocked_text[source]
                return
            before = self._progress.get(key, 0)
            try:
                await attempt()
                exc: BaseException = FeedError(f"{source}: the {kind} feed stopped")
            except asyncio.CancelledError:
                if _cancelling():
                    raise
                exc = FeedError(f"{source}: the {kind} feed was cancelled by the source")
            except Exception as error:
                exc = error
            if self._progress.get(key, 0) != before:
                delay = BACKOFF_START_S
            if on_fail is not None:
                try:
                    on_fail(exc)
                except Exception as error:
                    self._fault(error)
            h = self._h(source, kind)
            h.ok = False
            if isinstance(exc, Blocked):
                self._block(source, exc)
                h.error = self._blocked_text.get(source) or _blocked_detail(exc)
                continue
            if isinstance(exc, NotImplementedError):
                h.error = f"does not serve {kind}"
                return
            h.error = _error_text(exc)
            wait = _wait_after(exc, delay)
            delay = min(delay * 2, BACKOFF_MAX_S)
            await self.sleep(wait)

    def _bump(self, key: tuple[str, str]) -> None:
        self._progress[key] = self._progress.get(key, 0) + 1

    # -- the bar venue ---------------------------------------------------------------------------

    async def _venue_loop(self, syms: list[str]) -> None:
        """Choose a venue when there is none, run its feeds, and switch when the failover rule says so."""
        delay = BACKOFF_START_S
        while True:
            if self.venue is None or self._src(self.venue) is None:
                try:
                    picked = await self.choose_venue()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._fault(exc)
                    picked = None
                if picked is None:
                    await self.sleep(delay)
                    delay = min(delay * 2, BACKOFF_MAX_S)
                    continue
                delay = BACKOFF_START_S
                self._epoch += 1
                self._emit(self._h(picked, "candles"), "on_venue", picked,
                           f"{picked} answered; bars now come from {picked}")
            venue = self.venue
            new, reason = await self._run_venue(venue, syms)
            self._switch(venue, new, reason, syms)

    async def _run_venue(self, venue: str, syms: list[str]) -> tuple[str, str]:
        """Run the venue's trade stream and polls until a switch is due; return (new venue, reason)."""
        epoch = self._epoch
        kinds = self._kinds(venue)
        tasks = [asyncio.create_task(
            self._supervise(venue, "trades", lambda: self._trades_attempt(venue, syms, epoch),
                            on_fail=lambda exc: self._trades_lost(epoch)),
            name="perps-hub-trades")]
        if "ctx" in kinds:
            tasks.append(asyncio.create_task(
                self._supervise(venue, "ctx", lambda: self._ctx_attempt(venue, syms)), name="perps-hub-ctx"))
        if "book" in kinds:
            for symbol in syms:
                tasks.append(asyncio.create_task(
                    self._supervise(venue, "book", self._book_attempter(venue, symbol),
                                    progress=(venue, f"book:{symbol}")),
                    name=f"perps-hub-book-{symbol}"))
        try:
            return await self._watch(venue)
        finally:
            jobs = list(self._jobs)
            for task in tasks + jobs:
                task.cancel()
            await asyncio.gather(*tasks, *jobs, return_exceptions=True)

    async def _watch(self, venue: str) -> tuple[str, str]:
        """Wait until a switch is due: the venue was chosen again, or its trade stream and its REST
        have both failed for venue_failover_s and another venue answers."""
        self._next_failover = 0.0
        while True:
            await self.sleep(WATCH_S)
            current = self.venue
            if current is not None and current != venue and self._src(current) is not None:
                return current, f"bar venue changed from {venue} to {current}"
            now = self.clock()
            if self._is_blocked(venue):
                # blocked for the rest of the run: no reason to wait venue_failover_s for it to come back
                if now < self._next_failover:
                    continue
                new = await self._failover_target(venue)
                if new is not None:
                    return new, f"{venue} is {self._blocked_text[venue]}; bars now come from {new}"
                self._next_failover = self.clock() + self._failover_s
                self._log_once(f"failover:{venue}", logging.WARNING,
                               "perps bar venue %s is blocked in this region and no other venue answers", venue)
                continue
            # the stream keeps failing (not merely quiet on a live connection) and nothing asked REST lately
            if self._stream_down_since is not None and not self._stream_up \
                    and now - (self._rest_seen or 0.0) >= REST_CHECK_S:
                await self._check_rest(venue)
                now = self.clock()
            down, rest = self._stream_down_since, self._rest_down_since
            if down is None or rest is None or now < self._next_failover \
                    or now - down < self._failover_s or now - rest < self._failover_s:
                continue
            new = await self._failover_target(venue)
            if new is not None:
                return new, (f"{venue} trades and REST failed for {int(round(self._failover_s))} s; "
                             f"bars now come from {new}")
            self._next_failover = self.clock() + self._failover_s
            self._log_once(f"failover:{venue}", logging.WARNING,
                           "perps bar venue %s is down and no other venue answers", venue)

    async def _check_rest(self, venue: str) -> None:
        """The stream is down and nothing asked the venue's REST lately: ask it once (a small candles
        request), so the failover rule knows whether REST still answers. The outcome is recorded by _rest."""
        src = self._src(venue)
        if src is None or "candles" not in self._built_kinds(venue):
            return
        end = _minute(self.clock())
        symbol = (self._symbols or self._default_symbols or list(SYMBOLS))[0]
        try:
            await self._rest(venue, "candles", src.candles, symbol, "1m", end - PROBE_BARS * 60, end)
        except asyncio.CancelledError:
            if _cancelling():
                raise
        except Exception:
            pass

    async def _failover_target(self, old: str) -> str | None:
        """The next venue after `old` in sources.bars (wrapping around) that answers a probe."""
        names = self._bar_names
        i = names.index(old) if old in names else -1
        for name in names[i + 1:] + names[:max(i, 0)]:
            if name != old and await self._probe(name):
                return name
        return None

    def _switch(self, old: str, new: str, reason: str, syms: list[str]) -> None:
        """Move every feed to `new`. What the old venue still held is released, every range it can no
        longer fill is reported lost (with the outage of a stream that is down), and the new venue
        starts from a clean state: bars of two venues never meet in one range."""
        now = self.clock()
        stream_down = self._stream_down_since is not None
        lost: list[tuple[str, int, int]] = []
        for symbol in syms:
            st = self._states.get(symbol)
            if st is None:
                continue
            if st.holding:
                minutes = [_minute(item[0].ts) for item in st.held if item is not None]
                lost.append((symbol, st.start, max([st.min_end] + [m + 60 for m in minutes])))
                last, _ = self._drain(symbol, st, old)
                if last is not None:
                    st.mark = last if st.mark is None else max(st.mark, last)
                    st.whole = False
            if stream_down and st.mark is not None:
                hole = st.mark + 60 if st.whole else st.mark
                if _minute(now) > hole:
                    lost.append((symbol, hole, _minute(now)))
        for r in [r for r in self._ranges if r.venue == old]:
            self._ranges.remove(r)
            lost.append((r.symbol, r.start, r.end))
        self._epoch += 1
        self._states = {symbol: _Sym() for symbol in self._states}
        self._stream_up, self._stream_down_since, self._rest_down_since = False, None, None
        self._rest_seen = now                          # the new venue's probe just answered
        self._next_failover = 0.0
        self._book_ok.clear()
        self.venue = new
        log.warning("perps bar venue switched: %s", reason)
        self._emit(self._h(new, "candles"), "on_venue", new, reason)
        for symbol, a, b in _merge(lost, syms):
            self._report_lost(symbol, a, b, old, "the bar venue changed")

    # -- trades ----------------------------------------------------------------------------------

    async def _trades_attempt(self, venue: str, syms: list[str], epoch: int) -> None:
        """One connection of the venue's trade stream for every symbol. A symbol that already has
        a delivered trade treats this connection as a reconnect (its next trade waits for a backfill)."""
        src = self._src(venue)
        self._stream_up = True
        for symbol in syms:
            st = self._states.setdefault(symbol, _Sym())
            st.live = False
            if st.mark is None:
                continue
            if st.holding:
                if not st.held or st.held[-1] is not None:
                    self._hold_append(st, None)
            else:
                st.reconnected = True

        def on_trade(symbol: Any, trade: Any) -> None:     # synchronous; never raises into the source
            try:
                self._on_trade(venue, epoch, symbol, trade)
            except Exception as exc:
                self._fault(exc)

        await src.stream_trades(list(syms), on_trade)

    def _trades_lost(self, epoch: int) -> None:
        if epoch != self._epoch:
            return
        self._stream_up = False
        if self._stream_down_since is None:
            self._stream_down_since = self.clock()
        for st in self._states.values():
            st.live = False

    def _on_trade(self, venue: str, epoch: int, symbol: Any, trade: Any) -> None:
        if epoch != self._epoch:
            return
        now = self.clock()
        st = self._states.get(symbol) if isinstance(symbol, str) and symbol in self._symbols else None
        if st is None:
            self._h(venue, "trades").dropped += 1
            return
        if not _valid_trade(trade, venue, now):
            st.bad += 1
            return
        self._stream_down_since = None
        st.live = True
        self._bump((venue, "trades"))
        ts = float(trade.ts)
        if st.newest is None or ts > st.newest:
            # only a trade newer than every one received measures the venue's lag: one sent again (on
            # subscribe) or late looks minutes old and would push every backfill past its deadline
            st.newest = min(ts, now)
            st.skews.append(max(-SKEW_MAX_S, min(SKEW_MAX_S, now - ts)))
        if st.holding:
            self._hold_append(st, (trade, now))
        elif self._admit(symbol, st, trade, now, epoch, venue) == _HOLD:
            self._hold_append(st, (trade, now))

    def _admit(self, symbol: str, st: _Sym, trade: Trade, recv: float, epoch: int, venue: str) -> str:
        """Deliver a trade, skip it (its minute already came complete from REST), or start a hold:
        after a reconnect, or when it is one or more whole minutes after the last delivered minute."""
        m = _minute(trade.ts)
        if st.mark is None:
            self._deliver(symbol, st, trade, recv, venue)
            st.mark, st.whole, st.anchor_only, st.reconnected = m, False, False, False
            return _DELIVERED
        if st.whole and m <= st.mark:
            # a pending reconnect is kept: a trade from minutes REST already covered, arriving after a
            # reconnect, is one the venue sent again or late, not proof that nothing was missed
            st.superseded += 1
            return _SKIPPED
        if st.reconnected or m - st.mark >= 120:
            first = st.mark + 60 if st.whole else st.mark
            # minutes a failed range already keeps are left to its retries: never two deliveries of one minute
            start = self._past_ranges(symbol, venue, first)
            # after a reconnect the current minute may be missing trades too: wait for it to close. That is
            # the minute the trade came in (venue time), not just its own: a venue may resend older trades
            # on subscribe, and the drop's minute must still be backfilled (6.14: to the current minute)
            min_end = max(m, first, self._venue_minute(st, recv)) + 60 if st.reconnected else m
            if start < min_end:
                self._start_hold(symbol, st, start, max(min_end, start + 60), epoch, venue)
                return _HOLD
            # every missing minute is kept by a failed range, whose retries bring its bars: the trade goes out
            if st.reconnected and m < first:
                self._deliver(symbol, st, trade, recv, venue)   # an old trade: the reconnect still waits
                return _DELIVERED
        self._deliver(symbol, st, trade, recv, venue)
        if m > st.mark:
            st.mark, st.whole = m, False
        st.anchor_only = st.reconnected = False
        return _DELIVERED

    def _deliver(self, symbol: str, st: _Sym, trade: Trade, recv: float, venue: str) -> None:
        st.last_recv = recv
        m = _minute(trade.ts)
        if m != st.noted:                      # a new minute with trades: a range that covers it must show it
            st.noted = m
            self._note_minute(symbol, venue, m)
        self._emit(st, "on_trade", symbol, trade, recv)

    def _past_ranges(self, symbol: str, venue: str, minute: int) -> int:
        """The first minute at or after `minute` that no failed range of this symbol and venue keeps."""
        moved = True
        while moved:
            moved = False
            for r in self._ranges:
                if r.symbol == symbol and r.venue == venue and r.start <= minute < r.end:
                    minute, moved = r.end, True
        return minute

    def _note_minute(self, symbol: str, venue: str, minute: int) -> None:
        """Trades were delivered in `minute`: a retry answer without its bar is incomplete, not an empty minute."""
        for r in self._ranges:
            if r.symbol == symbol and r.venue == venue and r.start <= minute < r.end and len(r.need) < NEED_MAX:
                r.need.add(minute)

    def _start_hold(self, symbol: str, st: _Sym, start: int, min_end: int, epoch: int, venue: str) -> None:
        st.need = {st.mark} if st.mark is not None and not st.whole and st.mark >= start else set()
        st.holding = True
        st.start, st.min_end = int(start), int(min_end)
        st.hold_since = self.clock()
        st.front_marker = st.reconnected = st.anchor_only = False
        task = asyncio.get_running_loop().create_task(self._fill(symbol, st, epoch, venue),
                                                      name=f"perps-hub-fill-{symbol}")
        st.job = task
        self._jobs.add(task)
        task.add_done_callback(self._jobs.discard)

    def _hold_append(self, st: _Sym, item: tuple[Trade, float] | None) -> None:
        """Buffer one trade (or a reconnect marker). At HOLD_MAX the oldest goes, counted, and the range
        widens to cover its minute so the venue's bar replaces what was dropped."""
        while st.held and len(st.held) >= HOLD_MAX:
            old = st.held.popleft()
            if old is None:
                st.front_marker = True
                continue
            st.capped += 1
            minute = _minute(old[0].ts)
            st.min_end = max(st.min_end, minute + 60)
            if minute >= st.start and len(st.need) < NEED_MAX:
                st.need.add(minute)
        st.held.append(item)

    def _lag(self, st: _Sym) -> float:
        """How long after a minute closes (our clock) its bar is asked for: SETTLE_S plus the venue lag."""
        skew = _median(st.skews)
        return SETTLE_S + max(0.0, skew or 0.0)

    def _due(self, st: _Sym) -> float:
        return st.min_end + self._lag(st)

    def _settled_end(self, st: _Sym, now: float) -> int:
        """The current minute (exclusive end) as far as REST can serve it complete."""
        return _minute(now - self._lag(st))

    def _venue_minute(self, st: _Sym, at: float) -> int:
        """The venue's minute at our clock time `at`: venue time runs about one median skew behind ours."""
        return _minute(at - (_median(st.skews) or 0.0))

    async def _fill(self, symbol: str, st: _Sym, epoch: int, venue: str) -> None:
        """Backfill one held range, deliver it, then release the held trades; on a fault, give up."""
        try:
            await self._fill_loop(symbol, st, epoch, venue)
        except asyncio.CancelledError:
            if _cancelling():
                raise
            self._fill_crashed(symbol, st, epoch, venue, FeedError("the backfill was cancelled by the source"))
        except Exception as exc:
            self._fault(exc)
            self._fill_crashed(symbol, st, epoch, venue, exc)
        finally:
            if st.job is asyncio.current_task():
                st.job = None

    def _fill_crashed(self, symbol: str, st: _Sym, epoch: int, venue: str, exc: BaseException) -> None:
        if epoch == self._epoch and st.holding and st.job is asyncio.current_task():
            self._give_up(symbol, st, venue, _error_text(exc))

    async def _fill_loop(self, symbol: str, st: _Sym, epoch: int, venue: str) -> None:
        """Wait until the range's last minute has closed and settled, then ask the venue's REST (the
        stream's venue, never another), retrying with backoff for up to gap_buffer_s; give up by
        releasing the buffer and remembering the range."""
        delay = BACKOFF_START_S
        deadline = max(self.clock(), self._due(st)) + self._buffer_s
        while True:
            now = self.clock()
            due = self._due(st)
            if now < due:
                if due > deadline:
                    self._give_up(symbol, st, venue, "the venue's bars were not ready in time")
                    return
                await self.sleep(due - now)
                if epoch != self._epoch:
                    return
                continue
            end = self._settled_end(st, now)
            try:
                # a call that hangs gives up at the deadline (at least a second for the last attempt)
                bars = await self._fill_fetch(venue, symbol, st, end, min(REST_TIMEOUT_S, max(1.0, deadline - now)))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if epoch != self._epoch:
                    return
                now = self.clock()
                wait = _wait_after(exc, delay)
                delay = min(delay * 2, BACKOFF_MAX_S)
                if now >= deadline or (isinstance(exc, RateLimited) and now + wait > deadline):
                    self._give_up(symbol, st, venue, _error_text(exc))
                    return
                await self.sleep(min(wait, deadline - now))
                if epoch != self._epoch:
                    return
                continue
            if epoch != self._epoch:
                return
            self._filled(symbol, st, venue, bars, end, epoch)
            return

    async def _fill_fetch(self, venue: str, symbol: str, st: _Sym, end: int, limit: float) -> list[Bar]:
        bars, dirty = await self._fetch(venue, symbol, "1m", st.start, end, limit)
        need = {m for m in st.need if st.start <= m < end}
        need.update(m for m in (_minute(item[0].ts) for item in st.held if item is not None) if st.start <= m < end)
        missing = need - {b.t for b in bars}
        if dirty or missing:
            raise _Incomplete(f"{venue}: the 1m answer is incomplete (minutes with trades missing or rows refused)")
        return bars

    def _filled(self, symbol: str, st: _Sym, venue: str, bars: list[Bar], end: int, epoch: int) -> None:
        h = self._h(venue, "candles")
        if bars:
            self._emit(h, "on_bars", symbol, "1m", list(bars), True)
        for a, b in _empty_runs(bars, st.start, end):
            self._emit(h, "on_empty", symbol, a, b)
        st.mark, st.whole, st.anchor_only = end - 60, True, False
        self._release(symbol, st, end, epoch, venue)

    def _release(self, symbol: str, st: _Sym, end: int, epoch: int, venue: str) -> None:
        """After a successful backfill: held trades inside the backfilled minutes are superseded by the
        venue's bars; the rest go out in order, and may start the next hold."""
        st.holding = False
        if st.front_marker:
            st.reconnected, st.front_marker = True, False
        while st.held:
            item = st.held.popleft()
            if item is None:
                st.reconnected = True
                continue
            trade, recv = item
            if _minute(trade.ts) < end:
                # a reconnect stays pending: an old trade after it (a venue may resend recent trades on
                # subscribe) says nothing about when the drop happened or what it missed
                st.superseded += 1
                continue
            if self._admit(symbol, st, trade, recv, epoch, venue) == _HOLD:
                st.held.appendleft(item)
                return

    def _drain(self, symbol: str, st: _Sym, venue: str) -> tuple[int | None, bool]:
        """Deliver every held trade in order, as it came. Returns (latest minute delivered, whether the
        buffer ended with a reconnect)."""
        items = list(st.held)
        st.held.clear()
        st.holding = st.front_marker = False
        last: int | None = None
        for item in items:
            if item is None:
                continue
            trade, recv = item
            self._deliver(symbol, st, trade, recv, venue)
            minute = _minute(trade.ts)
            last = minute if last is None else max(last, minute)
        return last, bool(items) and items[-1] is None

    def _give_up(self, symbol: str, st: _Sym, venue: str, why: str) -> None:
        """The backfill did not succeed within gap_buffer_s: release the buffer and keep the range,
        covering every minute a released trade fell in, for the retry loop."""
        now = self.clock()
        minutes = [_minute(item[0].ts) for item in st.held if item is not None]
        start = st.start
        end = max([st.min_end, self._settled_end(st, now)] + [m + 60 for m in minutes])
        need = set(st.need)
        need.update(m for m in minutes if start <= m < end)
        self._gave_up += 1
        self._log_once(f"giveup:{symbol}", logging.WARNING,
                       "perps %s backfill failed for %.0f s (%s); trades released, range kept for retries",
                       symbol, self._buffer_s, clean_text(why))
        last, tail_marker = self._drain(symbol, st, venue)          # the released minutes are in `need`
        if last is not None:
            st.mark = last if st.mark is None else max(st.mark, last)
            st.whole = False
        st.reconnected, st.anchor_only = tail_marker, False
        self._remember(symbol, start, end, venue, need, why)

    # -- failed ranges ---------------------------------------------------------------------------

    def _remember(self, symbol: str, start: int, end: int, venue: str, need: set, why: str = "") -> None:
        """Keep a range for retries, merged with overlapping ones; a range already out of REST's reach
        is reported lost at once, and past MAX_RANGES the oldest is reported lost."""
        if end <= start:
            return
        now = self.clock()
        self._range_seq += 1
        new = _Range(symbol, int(start), int(end), venue, now + RANGE_RETRY_S, set(need), self._range_seq,
                     error=clean_text(why))
        keep: list[_Range] = []
        for r in self._ranges:
            if r.symbol == symbol and r.venue == venue and r.start <= new.end and new.start <= r.end:
                new.start, new.end = min(new.start, r.start), max(new.end, r.end)
                new.need |= r.need
                new.seq = min(new.seq, r.seq)
            else:
                keep.append(r)
        if len(new.need) > NEED_MAX:
            new.need = set(sorted(new.need)[:NEED_MAX])
        keep.append(new)
        self._ranges = keep
        if now - new.start > self._window(venue):
            self._lose(new, "the venue's REST no longer reaches it")
        while len(self._ranges) > MAX_RANGES:
            self._lose(min(self._ranges, key=lambda r: (r.start, r.seq)), "too many open ranges to keep")

    def _lose(self, r: _Range, why: str) -> None:
        """Report a range lost, exactly once: it leaves the list before the sink hears of it."""
        if not any(x is r for x in self._ranges):
            return
        self._ranges.remove(r)
        self._report_lost(r.symbol, r.start, r.end, r.venue, why)

    def _report_lost(self, symbol: str, start: int, end: int, venue: str, why: str) -> None:
        self._lost.append((symbol, start, end, venue, self.clock()))
        log.warning("perps %s 1m bars %d-%d from %s can never be backfilled (%s)", symbol, start, end, venue, why)
        self._emit(self._h(venue, "candles"), "on_gap_lost", symbol, start, end)

    async def _range_loop(self) -> None:
        """Retry every failed range each RANGE_RETRY_S while REST still reaches its start."""
        while True:
            try:
                await self._retry_due()
            except asyncio.CancelledError:
                if _cancelling():
                    raise
                self._fault(FeedError("a range retry ended cancelled although nobody stopped the hub"))
            except Exception as exc:
                self._fault(exc)
            now = self.clock()
            nxt = min((r.next_try for r in self._ranges), default=now + RANGE_RETRY_S)
            await self.sleep(min(max(nxt - now, 0.001), RANGE_RETRY_S))

    async def _retry_due(self) -> None:
        now = self.clock()
        for r in sorted((r for r in self._ranges if r.next_try <= now), key=lambda r: (r.next_try, r.seq)):
            if not any(x is r for x in self._ranges):
                continue
            if self.clock() - r.start > self._window(r.venue):
                self._lose(r, "the venue's REST no longer reaches it")
                continue
            await self._retry(r)

    async def _retry(self, r: _Range) -> None:
        epoch = self._epoch
        r.tries += 1
        try:
            bars, dirty = await self._fetch(r.venue, r.symbol, "1m", r.start, r.end)
            if dirty or any(m not in {b.t for b in bars} for m in r.need if r.start <= m < r.end):
                raise _Incomplete(f"{r.venue}: the 1m answer is incomplete")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if any(x is r for x in self._ranges):
                r.error = _error_text(exc)
                r.next_try = self.clock() + RANGE_RETRY_S
            return
        if epoch != self._epoch or not any(x is r for x in self._ranges):
            return                                     # the venue changed meanwhile: never mix venues
        self._ranges.remove(r)
        st = self._states.get(r.symbol)
        if st is not None and not st.holding and st.mark is not None and r.venue == self.venue \
                and r.start <= st.mark + (60 if st.whole else 0) and st.mark < r.end:
            # every trade delivered so far lies in minutes this answer covers: they are complete now,
            # so the next gap starts after the range instead of asking for its minutes again
            st.mark, st.whole, st.anchor_only = r.end - 60, True, False
        h = self._h(r.venue, "candles")
        if bars:
            self._emit(h, "on_bars", r.symbol, "1m", bars, True)
        for a, b in _empty_runs(bars, r.start, r.end):
            self._emit(h, "on_empty", r.symbol, a, b)

    # -- polls -----------------------------------------------------------------------------------

    async def _ctx_attempt(self, venue: str, syms: list[str]) -> None:
        """Market context every CTX_POLL_S, one call for every symbol; sink.on_ctx per sound snapshot."""
        src = self._src(venue)
        h = self._h(venue, "ctx")
        while True:
            answer = await self._rest(venue, "ctx", src.ctx, list(syms))
            if not isinstance(answer, dict):
                raise FeedError(f"{venue}: the market context answer is not a mapping")
            now = self.clock()
            for symbol in syms:
                ctx = answer.get(symbol)
                if ctx is None:
                    continue
                if _valid_ctx(ctx, symbol, venue, now):
                    self._emit(h, "on_ctx", ctx)
                else:
                    h.dropped += 1
            self._bump((venue, "ctx"))
            await self.sleep(CTX_POLL_S)

    def _book_attempter(self, venue: str, symbol: str) -> Callable[[], Awaitable[None]]:
        async def attempt() -> None:
            """The order book of one symbol every BOOK_POLL_S; sink.on_book per sound snapshot."""
            src = self._src(venue)
            h = self._h(venue, "book")
            while True:
                book = await self._rest(venue, "book", src.book, symbol)
                now = self.clock()
                if _valid_book(book, symbol, venue, now):
                    self._book_ok[symbol] = now
                    self._emit(h, "on_book", book)
                else:
                    h.dropped += 1
                self._bump((venue, f"book:{symbol}"))
                await self.sleep(BOOK_POLL_S)
        return attempt

    # -- liquidations ----------------------------------------------------------------------------

    def _liq_attempter(self, name: str, syms: list[str]) -> Callable[[], Awaitable[None]]:
        async def attempt() -> None:
            """One connection of a liquidation stream; it counts as connected from its start."""
            src = self._src(name)
            h = self._h(name, "liquidations")
            self._liq_up[name] = self.clock()
            self._liq_heard.discard(name)

            def on_liq(liq: Any) -> None:            # synchronous; never raises into the source
                try:
                    now = self.clock()
                    if not _valid_liq(liq, name, syms, now):
                        h.dropped += 1
                        return
                    self._liq_heard.add(name)
                    h.ok, h.last_ts, h.error = True, now, ""
                    self._bump((name, "liquidations"))
                    self._emit(h, "on_liquidation", liq)
                except Exception as exc:
                    self._fault(exc)

            try:
                await src.stream_liquidations(list(syms), on_liq)
            finally:
                self._liq_up.pop(name, None)
                self._liq_heard.discard(name)
        return attempt

    # -- delivery --------------------------------------------------------------------------------

    def _emit(self, rec: Any, method: str, *args: Any) -> bool:
        """Call one sink method. An exception from the sink (an engine bug) is counted and logged,
        never raised: the feeds keep running whatever the engine does with the data."""
        sink = self.sink
        fn = getattr(sink, method, None) if sink is not None else None
        if fn is None:
            return False
        try:
            out = fn(*args)
            if inspect.isawaitable(out):
                close = getattr(out, "close", None)
                if callable(close):
                    close()
                raise TypeError(f"sink.{method} must be synchronous")
            return True
        except Exception as exc:
            rec.sink_errors += 1
            rec.sink_error = clean_text(f"{type(exc).__name__}: {exc}", 120)
            self._log_once(f"sink:{method}", logging.WARNING, "perps engine raised in %s: %s", method, rec.sink_error)
            return False

    def _fault(self, exc: BaseException) -> None:
        """A fault inside the hub itself: logged (at most once a minute per kind), never raised."""
        self._faults += 1
        self._log_once(f"fault:{type(exc).__name__}", logging.ERROR, "perps feed hub fault: %s", _error_text(exc),
                       exc_info=exc)

    def _log_once(self, key: str, level: int, msg: str, *args: Any, exc_info: BaseException | None = None) -> None:
        now = self.clock()
        last = self._logged.get(key)
        if last is not None and now - last < 60.0:
            return
        if len(self._logged) > 256:
            self._logged.clear()
        self._logged[key] = now
        log.log(level, msg, *args, exc_info=exc_info)

    # -- status rows -----------------------------------------------------------------------------

    def _detail(self, parts: list[str], h: _Health | None = None, src: Any = None, kind: str = "") -> str:
        if h is not None and h.dropped:
            parts.append(f"{h.dropped} bad rows dropped")
        if src is not None and kind and _drops(src, kind):
            parts.append(f"{_drops(src, kind)} malformed rows dropped by the source")
        if h is not None and h.sink_errors:
            parts.append(f"engine error x{h.sink_errors}: {h.sink_error}")
        return clean_text("; ".join(p for p in parts if p))

    @staticmethod
    def _strip(name: str, text: str) -> str:
        return text[len(name) + 2:] if text.startswith(f"{name}: ") else text

    def _candles_row(self, name: str, now: float) -> FeedStatus:
        if name in self._unavailable:
            return FeedStatus(name, "candles", False, None, clean_text(self._unavailable[name]))
        h = self._health.get((name, "candles")) or _Health()
        if self._is_blocked(name, now):
            return FeedStatus(name, "candles", False, h.last_ts, self._blocked_text.get(name, "blocked in this region"))
        if h.error:
            state = self._strip(name, h.error)
        elif name == self.venue:
            state = "bar venue"
        elif h.ok:
            state = "standby: answers"
        else:
            state = "standby: not asked yet"
        parts = [state]
        if name == self.venue:
            mine = [r for r in self._ranges if r.venue == name]
            if mine:
                parts.append(f"{len(mine)} unfilled range(s) being retried")
        lost = sum(1 for item in self._lost if item[3] == name)
        if lost:
            parts.append(f"{lost} range(s) lost")
        return FeedStatus(name, "candles", bool(h.ok), h.last_ts, self._detail(parts, h, self._built(name), "candles"))

    def _trades_row(self, venue: str, symbol: str, now: float) -> FeedStatus:
        st = self._states.get(symbol) or _Sym()
        h = self._health.get((venue, "trades")) or _Health()
        if st.holding:
            state = f"waiting for a backfill ({int(max(0.0, now - st.hold_since))} s)"
        elif st.live:
            state = "streaming"
        elif self._stream_up:
            state = "connected, no trade yet"
        elif self._stream_down_since is not None:
            state = "stream down" + (f": {self._strip(venue, h.error)}" if h.error else "")
        else:
            state = "not connected yet"
        parts = [state]
        if st.bad:
            parts.append(f"{st.bad} bad trades dropped")
        if st.capped:
            parts.append(f"{st.capped} held trades dropped at the buffer cap")
        if st.sink_errors:
            parts.append(f"engine error x{st.sink_errors}: {st.sink_error}")
        ok = st.live and not st.holding
        return FeedStatus(venue, "trades", ok, st.last_recv, clean_text("; ".join(parts)), symbol=symbol)

    def _poll_row(self, venue: str, kind: str, now: float, fresh_s: float | None = None) -> FeedStatus:
        h = self._health.get((venue, kind)) or _Health()
        limit = self._stale.get(kind, 60.0) if fresh_s is None else fresh_s
        fresh = h.last_ts is not None and now - h.last_ts <= limit
        ok = bool(h.ok) and fresh
        if h.error and not h.ok:
            state = self._strip(venue, h.error)
        elif ok:
            state = "polling"
        elif h.last_ts is None:
            state = "no answer yet"
        else:
            state = f"no answer for {int(now - h.last_ts)} s"
        return FeedStatus(venue, kind, ok, h.last_ts, self._detail([state], h, self._built(venue), kind))

    def _book_row(self, venue: str, now: float) -> FeedStatus:
        h = self._health.get((venue, "book")) or _Health()
        limit = self._stale.get("book", 45.0)
        stale = [s for s in self._symbols if s not in self._book_ok or now - self._book_ok[s] > limit]
        ok = not stale
        state = "polling" if ok else f"no fresh book for {', '.join(stale)}"
        if h.error and not h.ok:
            state += f": {self._strip(venue, h.error)}"
        last = max(self._book_ok.values(), default=None)
        return FeedStatus(venue, "book", ok, last, self._detail([state], h, self._built(venue), "book"))

    def _liq_row(self, name: str, now: float) -> FeedStatus:
        if name in self._unavailable:
            return FeedStatus(name, "liquidations", False, None, clean_text(self._unavailable[name]))
        if self._built(name) is not None and "liquidations" not in self._built_kinds(name):
            return FeedStatus(name, "liquidations", False, None, "does not serve liquidations")
        h = self._health.get((name, "liquidations")) or _Health()
        if self._is_blocked(name, now):
            return FeedStatus(name, "liquidations", False, h.last_ts,
                              self._blocked_text.get(name, "blocked in this region"))
        since = self.liq_sources().get(name)
        if since is not None:
            state = f"connected for {int(now - since)} s"
        elif name in self._liq_up:
            state = "connecting"
        elif h.error:
            state = f"reconnecting after: {self._strip(name, h.error)}"
        else:
            state = "not started"
        return FeedStatus(name, "liquidations", since is not None, h.last_ts,
                          self._detail([state], h, self._built(name), "liquidations"))
