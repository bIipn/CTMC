"""The 24/7 perps paper desk (docs/PERPS_SPEC.md 6.21): `PerpsEngine`, a thin live driver of the shared
`timing.Sequencer` (6.11b) that the backtester drives too.

Paper only. Nothing here signs, sends or holds an order or a key: every fill is the books' simulation of a
public trade price. The engine

  * starts: refuses anything but paper, writes the disabled heartbeat and sleeps when perps is off, builds
    the books and the shadow run from the store (each Book restores itself), records the start in kv
    `perps_starts` (the last 50), chooses the bar venue, picks the seam U, seeds every timeframe up to U
    from the store topped up from REST (5m .. 1d; 10m resampled with `until=U`; 1w and 1M built by
    `seed("1d")`, never asked for), feeds the seeded 5m bars to the volume baseline, then replays the 1m
    bars from U to now through `Sequencer.begin_replay`, `bar_1m` and `end_replay`: the books act only on
    bars after kv `perps_last_bar`, funding comes from the venue's history (else the last known rate,
    stored as an estimate), and a gap REST can no longer reach closes the affected positions `risk_off`
    with `gap_unreplayable`;
  * then implements `feeds.hub.FeedSink`: trades, venue 1m bars (late ones included), confirmed-empty
    minutes, lost gaps, books, marks, liquidations and venue switches all go through the Sequencer, which
    owns the order of every book call and the decisions as of each boundary;
  * every second (`step`): the tick (flush for the symbols whose trade stream is up, the minute turns, the
    decisions due), the funding settlements due (placed on the hour), the queued store writes (closed
    bars, then `perps_last_bar` in its own transaction), and the periodic tasks: heartbeat and health
    (10 s), feed status, ctx samples, intel digests and health snapshots (1 min), equity (5 min), the
    daily prune in batches, mover alerts (a worker thread; a poll is skipped while one still runs) and
    trade alerts for `alerts.trade_books`;
  * runs the "follow the buyers" account (flow_desk.py) as a task of its own when `flow.enabled` is on;
  * stops on SIGINT or SIGTERM: waiting orders are dropped (entries journaled `shutdown`), positions stay
    open and saved;
  * keeps going unattended: a venue switch that fails is tried again (the hub's venue is followed even when
    it moves again mid-switch), a dead hub or monitor task is started again, a rate-limited REST call waits
    out its limit, unsaved bars wait for the next flush, a clock stepped back never stops the heartbeat, and
    a failure is logged at most once a minute per place.

Memory stays bounded (rule 8, the B1s VM): every history the engine keeps is a deque with a maxlen or is
pruned by time, no pandas, and the BarStore keeps its own fixed windows. The hub calls every sink method
synchronously on its loop and refuses an awaitable, so each method does its work inline; anything that
needs `await` (a venue switch's seeding) is queued for the next `step`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import signal
import time
from collections import deque
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ctmc.perps.bars import BarStore, resample, tf_end
from ctmc.perps.book import Book, ShadowBook, link_guides
from ctmc.perps.config import variant_config
from ctmc.perps.events import EventCalendar, load_calendar
from ctmc.perps.feeds.base import Blocked, RateLimited
from ctmc.perps.features import InputState, build_snapshot, snapshot_inputs
from ctmc.perps.indicators import VolumeBaseline, rolling_volume
from ctmc.perps.journal import JOURNAL_DIR, Journal, JournalWriter
from ctmc.perps.models import TF_SECONDS, Bar, BookSnapshot, Liquidation, MarketCtx, StoreError, Trade
from ctmc.perps.signals import Strategy
from ctmc.perps.timing import Report, Sequencer, on_the_hour

if TYPE_CHECKING:
    from ctmc.perps.feeds.hub import FeedHub
    from ctmc.perps.flow_desk import FlowDesk
    from ctmc.perps.news import NewsMonitor
    from ctmc.perps.polymarket import PolymarketWatch
    from ctmc.perps.store import PerpsStore

__all__ = ["PerpsEngine", "SEED_BARS"]

log = logging.getLogger(__name__)

# Seeding (6.14): enough closed bars for section 5 plus about 10%; 5m fills the volume baseline's slots.
SEED_BARS = {"5m": 7000, "15m": 300, "30m": 300, "1h": 300, "4h": 300, "1d": 800}
SAVED_TFS = ("1m", "5m", "15m", "30m", "1h", "4h", "1d")   # every closed bar of these is saved (6.21)
STARTS_KEPT = 50                  # kv perps_starts keeps the last 50 starts (6.21, the desk reads it)
CTX_KEEP = 500                    # ctx samples per symbol: 2 hours of 15 s polls, plus a little
LIQ_KEEP_S = 6 * 3600 + 300       # liquidation buckets older than 6 hours (and the one filling) go
LIQ_BUCKET_S = 300
HOLD_MAX = 20_000                 # sink events held while a venue switch seeds the new venue
HEARTBEAT_S = 10.0
MINUTE_S = 60.0
EQUITY_S = 300.0
PRUNE_S = 86400.0
PRUNE_FIRST_S = 3600.0            # the first prune waits an hour after the start (the start is busy enough)
PRUNE_BATCH = 5000
MARK_MAX_AGE_S = 120.0            # an equity sample needs every open position's price at most this old
GAP_PRICE_WAIT_S = 60.0           # a lost gap closes at the next trade, else at the last price after this
PARITY_MAX_BYTES = 64 * 1024      # data/perps-parity.json is read at most 64 kB (6.20)
VENUE_RETRY_S = 30.0              # no bar venue answered: ask again this often, beating meanwhile
REPLAY_FETCH_TRIES = 3
HELD_FETCH_TRIES = 6              # the replay of a symbol a book holds: a failure closes its positions risk_off
RATE_FETCH_TRIES = 6             # a rate limit passes by itself: worth more tries than another failure
RATE_WAIT_MIN_S = 5.0             # a rate-limited REST call is asked again after retry_after, at least this ...
RATE_WAIT_MAX_S = 120.0           # ... and at most this
TASK_RESTART_S = 30.0             # a hub, news or Polymarket task that ended is started again after this
WINDOW_1H = 3600.0
DEFAULT_FUNDING_H = {"hyperliquid": 1.0}      # else 8 h; the ctx's own interval wins when known
TREND_TFS = ("1d", "4h", "1h", "15m", "5m", "1m")
BOOKKEEPING_SKIPS = frozenset({"used", "replayed", "shutdown"})
_EVENTS_MAX = 5000                # timestamps kept for the hourly counters (errors, decisions)

# Worker-thread hook for the blocking calls (movers, Telegram); tests replace this module attribute.
_to_thread = asyncio.to_thread


# --------------------------------------------------------------------------------------------- #
# small helpers

def _finite(x: Any) -> bool:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return False
    try:
        return math.isfinite(x)
    except OverflowError:
        return False


def _day_start(t: float) -> int:
    return int(math.floor(t / 86400.0)) * 86400


def _minute(t: float) -> int:
    return int(math.floor(t / 60.0)) * 60


def _json_safe(value: Any) -> Any:
    """A copy that JSON (and the desk) can read: non-finite numbers become null, tuples lists."""
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return value if _finite(value) else None
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, deque, set, frozenset)):
        return [_json_safe(v) for v in value]
    return str(value)


def _num_or_none(x: Any) -> float | None:
    return float(x) if _finite(x) else None


def _rss_mb() -> float | None:
    """Resident memory of this process in MB, from /proc (Linux); None elsewhere."""
    try:
        with open("/proc/self/status", encoding="ascii", errors="replace") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024.0, 1)
    except (OSError, ValueError, IndexError):
        pass
    try:
        import resource                                   # peak, not current, but better than nothing
        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)
    except Exception:
        return None


def _cpu_seconds() -> float:
    t = os.times()
    return float(t.user + t.system)


def _paper_only(pcfg: Mapping, env: Mapping) -> None:
    """Rule 1: perps is paper only. A settings dict or environment that asks for anything else is refused."""
    if not isinstance(pcfg, Mapping):
        raise ValueError("perps settings must be a mapping (the validated perps section)")
    if pcfg.get("paper", True) is not True or pcfg.get("live") or str(pcfg.get("mode", "paper")).lower() != "paper":
        raise ValueError("perps runs on paper only: there is no live mode, and no order is ever sent")
    flag = str(env.get("CTMC_PERPS_LIVE", "") or "").strip().lower()
    if flag not in ("", "0", "false", "no", "off"):
        raise ValueError("perps runs on paper only: CTMC_PERPS_LIVE is set, and there is no live mode")


def _telegram_ready(env: Mapping) -> bool:
    """The owner settings alerts need (6.19 checks them again before every send)."""
    return all(str(env.get(key) or "").strip() for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_OWNER_ID",
                                                         "TELEGRAM_CHAT_ID"))


# --------------------------------------------------------------------------------------------- #
# the engine

class PerpsEngine:
    """The live paper desk: one Sequencer fed by the FeedHub (6.21). Implements feeds.hub.FeedSink."""

    def __init__(self, pcfg: dict, store: PerpsStore, hub: FeedHub | None = None,
                 news: NewsMonitor | None = None, poly: PolymarketWatch | None = None, *,
                 clock: Callable[[], float] = time.time, sleep=asyncio.sleep,
                 notify: Callable[[str], bool] | None = None,
                 movers: Callable[[], list[dict]] | None = None, env: Mapping = os.environ,
                 flow: FlowDesk | None = None) -> None:
        _paper_only(pcfg, env)
        self.pcfg = pcfg
        self.store = store
        self.hub = hub
        self.news = news
        self.poly = poly
        self.clock = clock
        self.sleep = sleep
        self.notify = notify
        self.movers = movers
        self.env = env
        self.flow = flow                                        # the "follow the buyers" account, if it is on
        if flow is not None:
            flow.say = self._say
        self.enabled = pcfg.get("enabled", True) is True
        self.symbols: tuple[str, ...] = tuple(pcfg.get("symbols") or ())
        self.version = str(env.get("CTMC_VERSION") or "")[:40]
        self.started_at: float | None = None
        self.setup_since: float | None = None                   # when this setup first ran (_record_setup)
        self.venue: str | None = None
        self.books: list[Book] = []
        self.shadow: ShadowBook | None = None
        self.seq: Sequencer | None = None
        self.bars: BarStore | None = None
        self.baselines: dict[str, VolumeBaseline] = {}
        self.state: InputState | None = None
        self.strategy: Strategy | None = None
        self.calendar: EventCalendar | None = None
        self.replayed_min = 0
        self.mover_skipped = 0
        self.alerts_sent = 0
        self.alerts_failed = 0
        self._started = False
        self._stopping = False
        self._disabled_logged = False
        self._last_bar: dict[str, int] = {}
        self._last_bar_dirty = False
        self._pending_bars: dict[tuple[str, str], dict[int, Bar]] = {}
        self._last_px: dict[str, tuple[float, float]] = {}     # symbol -> (price, venue time) of the last trade
        self._spread: dict[str, float | None] = {}
        self._ctx_last: dict[str, MarketCtx] = {}
        self._ctx_saved: dict[str, float] = {}
        self._fund_next: dict[str, float] = {}
        self._gap_close: dict[str, tuple[int, float]] = {}      # symbol -> (end of the lost range, when told)
        self._lost: deque = deque(maxlen=32)                    # (symbol, start, end, told at)
        self._switch_to: tuple[str, str] | None = None
        self._switching: str | None = None                      # the venue a running switch is seeding
        self._switch_at = -math.inf                             # a failed switch is tried again from then
        self._held: deque | None = None
        self._held_dropped = 0
        self._errors: deque[float] = deque(maxlen=_EVENTS_MAX)
        self._err_logged: dict[str, tuple[float, int]] = {}    # where -> (last logged at, failures not logged)
        self._decisions: deque[float] = deque(maxlen=_EVENTS_MAX)
        self._skips: deque[tuple] = deque(maxlen=500)           # (ts, symbol, side, score, reason) of base skips
        self._lags: deque[float] = deque(maxlen=60)
        self._cpu: deque[tuple[float, float]] = deque(maxlen=400)   # (monotonic, cpu seconds), 10 s apart
        self._snaps: dict[str, Any] = {}                        # symbol -> the latest health snapshot
        self._alerts: deque[str] = deque(maxlen=200)
        self._alert_task: asyncio.Future | None = None
        self._mover_task: asyncio.Future | None = None
        self._prune_task: asyncio.Future | None = None
        self._tasks: list[asyncio.Future] = []
        self._supervised: dict[str, tuple[Callable[[], Any], asyncio.Future]] = {}   # hub, news, Polymarket, flow
        self._restart_at: dict[str, float] = {}
        self._due = {"health": -math.inf, "minute": -math.inf, "equity": -math.inf, "prune": math.inf,
                     "movers": -math.inf, "feeds": -math.inf}
        acfg = pcfg.get("alerts") or {}
        self._acfg = acfg
        self._trade_books = set(acfg.get("trade_books") or ())
        self.alerts_on = bool(acfg.get("enabled", True)) and notify is not None and _telegram_ready(env)
        self.parity_path = (Path(store.path).resolve().parent / "perps-parity.json"
                            if getattr(store, "path", ":memory:") not in ("", ":memory:") else None)
        # the explained journal (6.22): data/perps-journal/YYYY-MM-DD.md and .jsonl beside the store
        self.explain_on = acfg.get("explain", True) is not False
        self.journal: Journal | None = None
        self.journal_writer: JournalWriter | None = None
        if self.parity_path is not None:
            keep = int((pcfg.get("retention_days") or {}).get("decisions", 90) or 90)
            self.journal_writer = JournalWriter(self.parity_path.parent / JOURNAL_DIR, pcfg.get("timezone"),
                                                keep_days=keep)
        if hub is not None:
            hub.bind(self)

    # ------------------------------------------------------------------------------- start

    async def start(self, now: float) -> None:
        """Restore, choose the venue, seed, replay the downtime (6.21 Start). The hub is started by run()
        only after this returns. A store this code may not use raises StoreError with its message."""
        if self._started:
            return
        if not self.enabled:
            self._write_disabled(now)
            return
        pcfg = self.pcfg
        tz = (pcfg.get("volume_baseline") or {}).get("tz") or pcfg["timezone"]
        self.strategy = Strategy(pcfg["strategy"], pcfg["risk"], pcfg["costs"], pcfg["decision_tf"], tz=tz)
        self.calendar = EventCalendar(pcfg["events"], static=load_calendar(self._events_file()))
        # Each Book restores its broker and its used trigger ids from the store as it is built (6.11).
        self.books = [Book(variant_config(pcfg, name), pcfg, store=self.store, clock=self.clock)
                      for name in pcfg["variants"]]
        link_guides(self.books, pcfg)
        self.shadow = ShadowBook(pcfg, self.books, store=self.store)
        self.journal = Journal(pcfg, self.books,
                               emit=self.journal_writer.add if self.journal_writer is not None else None)
        self.journal.track()
        self.started_at = float(now)
        self._record_start(now)
        self.setup_since = self._record_setup(now)
        venue = await self._choose_venue()
        self.venue = venue
        self._last_bar = self._load_last_bar()
        yday = _day_start(now) - 86400
        seam = yday
        open_syms = sorted({sym for b in self.books for sym in b.broker.positions})
        needs: dict[str, float] = {}
        for sym in open_syms:
            last = self._last_bar.get(sym)
            if last is None:                       # never recorded: from the earliest open position's last check
                times = [max(p.checked_t or 0, _minute(p.opened_at) - 60)     # checked_t is 0 before any bar
                         for b in self.books for s, p in b.broker.positions.items() if s == sym]
                last = min(times) if times else None
            if last is not None:
                needs[sym] = float(last)
                seam = min(seam, _day_start(last))
        reach = self._reach(venue)
        unreplayable: set[str] = set()
        if seam < yday and reach is not None and now - seam > reach:
            unreplayable = {sym for sym, last in needs.items() if now - _day_start(last) > reach}
            seam = min([yday] + [_day_start(needs[s]) for s in needs if s not in unreplayable])
            log.warning("perps: the downtime of %s cannot be replayed from %s (REST reaches %.0f h); "
                        "their positions close risk_off", ", ".join(sorted(unreplayable)), venue, reach / 3600)
        bars, baselines, state = await self._seed(venue, seam, now)
        self._install(venue, bars, baselines, state)
        self.replayed_min = await self._replay(venue, seam, now, self._replay_from(now, open_syms),
                                               unreplayable)
        self._absorb(self.seq.end_replay(self.clock()))
        # live settlements start where the replay's funding window [seam, now) ended, a minute early for a row
        # placed on its hour (one already paid is taken once): a replay that ran past an hour loses none
        self._next_funding(now - MINUTE_S)
        self._flush()
        log.info("perps: replayed %d min after restart (venue %s, seam %s)", self.replayed_min, venue,
                 time.strftime("%Y-%m-%d", time.gmtime(seam)))
        self._started = True
        t = self.clock()
        self._due.update(health=t, minute=t, equity=t + EQUITY_S, prune=t + PRUNE_FIRST_S, movers=t, feeds=t)
        self._refresh_minute(t)
        self._write_health(t)

    def _events_file(self) -> Path | None:
        name = (self.pcfg.get("events") or {}).get("file")
        if not name:
            return None
        path = Path(name)
        if not path.is_absolute() and not path.exists():
            alt = Path(__file__).resolve().parents[2] / path        # relative to the repository root
            if alt.exists():
                return alt
        return path

    def _record_start(self, now: float) -> None:
        """kv perps_starts: start times, oldest first, the last 50 (6.21)."""
        starts = self.store.get("perps_starts", [])
        if not isinstance(starts, list):
            starts = []
        starts = [s for s in starts if _finite(s) or isinstance(s, Mapping)]
        starts.append(float(now))
        self.store.put("perps_starts", starts[-STARTS_KEPT:])

    def _record_setup(self, now: float) -> float:
        """kv perps_setups: which settings ran on which code from when, oldest first, the last 50; one row each
        time perps.setup or the version changes. Returns when the setup of now first ran: new code under the
        same name does not start it over, and settings without a name start over with each version."""
        mine = (self.pcfg["setup"], self.version)
        rows = self.store.get("perps_setups", [])
        rows = [dict(r) for r in rows if isinstance(r, Mapping) and _finite(r.get("since"))] \
            if isinstance(rows, list) else []
        if not rows or (rows[-1].get("name"), rows[-1].get("version")) != mine:
            rows.append({"name": mine[0], "version": mine[1], "since": float(now)})
            self.store.put("perps_setups", rows[-STARTS_KEPT:])
        since = rows[-1]["since"]
        for row in reversed(rows):
            if row.get("name") != mine[0] or (not mine[0] and row.get("version") != mine[1]):
                break
            since = row["since"]
        return float(since)

    async def _choose_venue(self) -> str:
        if self.hub is None:
            stored = self.store.get("perps_venue")
            bars = list((self.pcfg.get("sources") or {}).get("bars") or [])
            return stored if isinstance(stored, str) and stored in bars else (bars[0] if bars else "")
        while True:
            venue = await self.hub.choose_venue()
            if venue:
                self.store.put("perps_venue", venue)
                return venue
            log.warning("perps: no bar venue answered (%s); asking again in %.0f s",
                        ", ".join(self.pcfg["sources"]["bars"]), VENUE_RETRY_S)
            self._write_health(self.clock(), waiting="no bar venue answers yet")
            if self._stopping:
                raise asyncio.CancelledError
            await self.sleep(VENUE_RETRY_S)

    def _reach(self, venue: str) -> float | None:
        """How far back the bar venue's REST serves 1m bars; None = no limit known (no hub: the store)."""
        hub = self.hub
        if hub is None:
            return None
        try:
            value = hub.rest_reach_s(venue)
        except Exception:
            return None
        return float(value) if _finite(value) and value > 0 else None

    def _replay_from(self, now: float, open_syms) -> dict[str, int | None]:
        """The replay's last processed bar per symbol: kv perps_last_bar for a symbol some book holds (its
        downtime is checked bar by bar), and the last minute before now for a symbol no book holds, since
        there is nothing to manage there (no position, no waiting order after a restart, no open shadow
        trade). The BarStore and the baselines take every bar either way."""
        out: dict[str, int | None] = {}
        for sym in self.symbols:
            if sym in open_syms:
                out[sym] = self._last_bar.get(sym)
            else:
                out[sym] = max(self._last_bar.get(sym, -1), _minute(now) - 60)
        return out

    def _load_last_bar(self) -> dict[str, int]:
        raw = self.store.get("perps_last_bar", {})
        out: dict[str, int] = {}
        if isinstance(raw, Mapping):
            for sym, t in raw.items():
                if sym in self.symbols and _finite(t):
                    out[sym] = int(t)
        return out

    def _events_state(self, t: float) -> dict | None:
        """EventCalendar.state(t, news.upcoming(t)), None passed on unchanged (6.21 requirement 5)."""
        upcoming = None
        if self.news is not None:
            try:
                upcoming = self.news.upcoming(t)
            except Exception as exc:
                log.warning("perps: the calendar could not be read (%s)", type(exc).__name__)
                upcoming = None
        return self.calendar.state(t, upcoming)

    def _install(self, venue: str, bars: BarStore, baselines: dict, state: InputState) -> None:
        self.venue = venue
        self.bars, self.baselines, self.state = bars, baselines, state
        self.seq = Sequencer(self.pcfg, self.books, self.shadow, bars, baselines, state, self.strategy,
                             self._events_state, mode="live", sink=self._on_entry)

    # ------------------------------------------------------------------------------- seeding and replay

    async def _rest(self, symbol: str, tf: str, start: float, end: float,
                    tries: int = REPLAY_FETCH_TRIES) -> list[Bar] | None:
        """Closed bars of the bar venue in [start, end) from REST, or None when REST failed or there is none.
        A rate limit is waited out (retry_after, at least RATE_WAIT_MIN_S, at most RATE_WAIT_MAX_S) instead of
        being asked again two seconds later, and a venue that refuses this region is not asked again."""
        if self.hub is None or end <= start:
            return None if self.hub is None else []
        for attempt in range(max(tries, RATE_FETCH_TRIES)):
            try:
                return list(await self.hub.backfill(symbol, tf, start, end))
            except (asyncio.CancelledError, KeyboardInterrupt):
                raise
            except Exception as exc:
                most = max(tries, RATE_FETCH_TRIES) if isinstance(exc, RateLimited) else tries
                last = attempt + 1 >= most or isinstance(exc, Blocked) or self._stopping
                log.warning("perps: REST %s %s bars failed (%s: %s)%s", symbol, tf, type(exc).__name__,
                            str(exc)[:160], "" if last else "; trying again")
                if last:
                    break
                wait = 2.0 * (attempt + 1)
                if isinstance(exc, RateLimited):
                    after = getattr(exc, "retry_after", None)
                    wait = max(wait, RATE_WAIT_MIN_S, float(after) if _finite(after) else 0.0)
                await self.sleep(min(wait, RATE_WAIT_MAX_S))
        return None

    async def _seed(self, venue: str, seam: int, now: float) -> tuple[BarStore, dict, InputState]:
        """A BarStore, volume baselines and InputState for `venue`, every timeframe seeded up to the seam
        from the store topped up from REST (6.14). The 1m replay comes next (_replay)."""
        pcfg = self.pcfg
        bars = BarStore(self.symbols, venue=venue)
        vb = pcfg["volume_baseline"]
        tz = vb.get("tz") or pcfg["timezone"]
        baselines = {sym: VolumeBaseline(tz, vb["weekday_samples"], vb["weekend_samples"], vb["min_samples"])
                     for sym in self.symbols}
        state = InputState(venue=venue)
        state.ctx = {sym: deque(maxlen=CTX_KEEP) for sym in self.symbols}
        for sym in self.symbols:
            seeded_5m: list[Bar] = []
            for tf in ("1d", "4h", "1h", "30m", "15m", "5m"):
                got = await self._seed_bars(venue, sym, tf, seam)
                bars.seed(sym, tf, got, until=seam)
                if tf == "5m":
                    seeded_5m = got
            bars.seed(sym, "10m", resample(seeded_5m, "10m", until=seam), until=seam)
            closed5 = [b for b in seeded_5m if b.closed and tf_end(b.t, "5m") <= seam]
            for i in range(2, len(closed5)):          # every seeded 5m bar feeds the baseline, in order
                found = rolling_volume(closed5[i - 2:i + 1])
                if found is not None:
                    baselines[sym].add(*found)
            try:                                     # ctx of the last 2 h (oi an hour ago survives a restart)
                for c in self.store.ctx_series(sym, now - 2 * 3600):
                    if c.source == venue or not c.source:
                        state.ctx[sym].append(c)
            except Exception as exc:
                log.warning("perps: stored ctx for %s could not be read (%s)", sym, type(exc).__name__)
            try:
                rows = self.store.settlements(sym, now - 7 * 86400)
                known = [r for r in rows if r[0] <= now]
                if known:
                    state.settled[sym] = tuple(known[-1])
            except Exception as exc:
                log.warning("perps: stored settlements for %s could not be read (%s)", sym, type(exc).__name__)
        return bars, baselines, state

    async def _seed_bars(self, venue: str, sym: str, tf: str, seam: int) -> list[Bar]:
        step = TF_SECONDS[tf]
        lo = seam - SEED_BARS[tf] * step
        have = [b for b in self.store.bars(sym, tf, since=lo, src=venue) if tf_end(b.t, tf) <= seam]
        complete = len(have) >= int(0.9 * SEED_BARS[tf]) and have and tf_end(have[-1].t, tf) == seam
        if complete or self.hub is None:
            return have
        rest = await self._rest(sym, tf, lo, seam)
        if not rest:
            return have
        rest = [b for b in rest if b.closed and tf_end(b.t, tf) <= seam]
        self._queue_bars(sym, tf, rest)
        merged = {b.t: b for b in have}
        merged.update({b.t: b for b in rest})        # the venue's REST answer wins over an older copy
        return [merged[t] for t in sorted(merged)]

    async def _replay(self, venue: str, seam: int, now: float, last_bar: Mapping[str, int | None],
                      unreplayable: set[str] = frozenset()) -> int:
        """The 1m bars from the seam to now, the symbols merged by time, through begin_replay / bar_1m /
        end_replay (the caller ends it): books act only after last_bar; funding from the venue's history,
        else the last known rate (stored as an estimate). Returns the minutes the books acted on."""
        seq = self.seq
        seq.begin_replay(dict(last_bar))
        events: list[tuple] = []
        closes: dict[str, dict[int, float]] = {}
        acted = 0
        order = {sym: i for i, sym in enumerate(self.symbols)}
        open_syms = {sym for b in self.books for sym in b.broker.positions}
        # the first price a risk_off may use: after the last check, and never before a position opened
        floor = {sym: max([last_bar.get(sym) if last_bar.get(sym) is not None else -math.inf]
                          + [p.opened_at for b in self.books for s, p in b.broker.positions.items() if s == sym])
                 for sym in self.symbols}
        for sym in self.symbols:
            stored = {b.t: b for b in self.store.bars(sym, "1m", since=seam, src=venue) if b.t + 60 <= now}
            held = sym in open_syms and sym not in unreplayable
            rest = await self._rest(sym, "1m", seam, _minute(now), tries=HELD_FETCH_TRIES if held else
                                    REPLAY_FETCH_TRIES)
            if rest is None and self.hub is not None and held and now - floor[sym] > 120:
                unreplayable = set(unreplayable) | {sym}           # REST failed: the hole cannot be checked
                log.warning("perps: REST could not replay %s's downtime; its positions close risk_off", sym)
            merged = dict(stored)
            rest = [b for b in (rest or []) if b.closed and b.t + 60 <= now]
            merged.update({b.t: b for b in rest})
            self._queue_bars(sym, "1m", rest)
            closes[sym] = {t: b.c for t, b in merged.items()}
            for t in sorted(merged):
                events.append((t, order[sym], 1, sym, merged[t]))
            if rest:                                   # minutes inside the REST answer without a bar: empty
                have = {b.t for b in rest}
                run_start = None
                for t in range(rest[0].t, rest[-1].t + 60, 60):
                    if t in have or t in merged:
                        if run_start is not None:
                            events.append((run_start, order[sym], 0, sym, t))
                            run_start = None
                    elif run_start is None:
                        run_start = t
            last = last_bar.get(sym)
            acted = max(acted, sum(1 for t in merged if last is None or t > last))
        for sym in sorted(unreplayable, key=order.get):
            first = min((e for e in events if e[3] == sym and e[2] == 1 and e[0] > floor[sym]), default=None,
                        key=lambda e: e[0])
            if first is not None:
                px, ts = float(first[4].o), float(first[0])
            else:
                px, ts = self._fallback_price(sym), float(self.clock())
            if px is not None:
                self._absorb(seq.risk_off(sym, px, ts))
        await self._replay_funding(venue, seam, now, last_bar, closes)
        events.sort(key=lambda e: (e[0], e[1], e[2]))
        for t, _, kind, sym, payload in events:
            if kind == 1:
                self._absorb(seq.bar_1m(sym, payload, now=self.clock()))
            else:
                self._absorb(seq.empty(sym, t, payload, now=self.clock()))
            if len(self._pending_bars) and sum(len(v) for v in self._pending_bars.values()) > 2000:
                self._flush()
        return acted

    def _fallback_price(self, sym: str) -> float | None:
        rows = self.store.bars(sym, "1m", since=self.clock() - 7 * 86400, src=self.venue)
        if rows:
            return float(rows[-1].c)
        stops = [p.stop for b in self.books for s, p in b.broker.positions.items() if s == sym]
        return float(stops[0]) if stops else None

    async def _replay_funding(self, venue: str, seam: int, now: float, last_bar: Mapping,
                              closes: Mapping[str, Mapping[int, float]]) -> None:
        if not self.pcfg["costs"].get("funding", True):
            return
        for sym in self.symbols:
            rows: list[tuple[float, float, float]] | None = None
            if self.hub is not None:
                try:
                    rows = list(await self.hub.funding_history(sym, seam, now))
                except (asyncio.CancelledError, KeyboardInterrupt):
                    raise
                except Exception as exc:
                    log.warning("perps: %s funding history unavailable (%s); using the last known rate",
                                sym, type(exc).__name__)
                    rows = None
            estimated = rows is None
            if rows is None:
                rows = self._estimated_settlements(sym, seam, now, last_bar.get(sym))
            for ts, rate, ih in rows:
                when = on_the_hour(ts)                       # Hyperliquid rows come a few ms late (req. 8)
                mark = self._close_before(closes.get(sym, {}), when)
                if mark is None:
                    continue
                try:
                    self.seq.funding(sym, when, rate, ih, mark)
                    self.store.record_settlement(sym, when, rate, ih, venue, estimated)
                except ValueError as exc:
                    log.warning("perps: settlement %s at %s refused (%s)", sym, when, exc)

    def _estimated_settlements(self, sym: str, seam: int, now: float, last: int | None) -> list[tuple]:
        known = self.state.settled.get(sym) if self.state else None
        if not known:
            log.warning("perps: no funding rate known for %s; its downtime settlements are not paid", sym)
            return []
        _, rate, ih = known
        step = float(ih) * 3600.0
        start = max(seam, last or seam)
        t = (math.floor(start / step) + 1) * step
        out = []
        while t <= now:
            out.append((t, rate, ih))
            t += step
        return out

    @staticmethod
    def _close_before(closes: Mapping[int, float], when: float) -> float | None:
        """The close of the last 1m bar that ended at or before `when` (the mark a settlement pays at)."""
        best_t = None
        for t in closes:
            if t + 60 <= when and (best_t is None or t > best_t):
                best_t = t
        return closes[best_t] if best_t is not None else None

    # ------------------------------------------------------------------------------- run, step, stop

    async def run(self) -> None:
        """start(), then the hub and the periodic tasks until SIGINT/SIGTERM (or stop())."""
        loop = asyncio.get_running_loop()
        handled = []
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.stop)
                handled.append(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
        try:
            if not self.enabled:
                await self._run_disabled()
                return
            try:
                await self.start(self.clock())
            except StoreError as exc:
                log.error("perps: %s", exc)
                raise
            if self.hub is not None:
                self._supervise("hub", lambda: self.hub.run(self.symbols))
            for name, monitor in (("news", self.news), ("polymarket", self.poly)):
                if monitor is not None and getattr(monitor, "http", None) is not None:
                    self._supervise(name, monitor.run)
            if self.flow is not None:
                self._supervise("flow", self.flow.run)
            while not self._stopping:
                t0 = self.clock()
                await self.step(t0)
                target = t0 + 1.0
                wait = max(0.0, target - self.clock())
                await self.sleep(wait)
                self._lags.append(max(0.0, self.clock() - target) * 1000.0)
        finally:
            for sig in handled:
                try:
                    loop.remove_signal_handler(sig)
                except Exception:
                    pass
            await self.shutdown()

    async def _run_disabled(self) -> None:
        while not self._stopping:
            self._write_disabled(self.clock())
            for _ in range(int(MINUTE_S)):
                if self._stopping:
                    break
                await self.sleep(1.0)

    def stop(self) -> None:
        """Ask run() to stop after the current step (the SIGINT/SIGTERM handler)."""
        self._stopping = True

    async def shutdown(self) -> None:
        """A clean stop: the open boundary settled, waiting orders dropped (entries journaled shutdown),
        positions left open and saved, the writes flushed, the tasks cancelled."""
        self._stopping = True
        if self.seq is not None:
            try:
                self._absorb(self.seq.shutdown(self.clock()))
            except Exception as exc:
                self._error("shutdown", exc)
            if self.journal is not None:
                try:
                    self.journal.finish()
                except Exception as exc:
                    self._error("journal", exc)
            try:
                self._flush()
            except Exception as exc:
                self._error("store", exc)
            try:
                self._write_health(self.clock())
            except Exception as exc:
                self._error("health", exc)
        tasks = [t for t in self._tasks + [self._alert_task, self._mover_task, self._prune_task]
                 if t is not None and not t.done()]
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        self._tasks = []

    async def step(self, now: float) -> None:
        """One second: a pending venue switch, lost-gap closes, funding due, the tick (flush, turns,
        decisions), the queued writes, then whatever periodic task is due."""
        if not self.enabled:
            if now >= self._due["health"]:
                self._write_disabled(now)
                self._due["health"] = now + MINUTE_S
            return
        if not self._started:
            return
        if self._switch_to is not None and now >= self._switch_at:
            try:
                await self._switch(now)
            except Exception as exc:
                self._error("venue switch", exc)
        try:
            self._pre()
            self._gap_closes(now, at_trade=None)
            self._funding_due(now)
            self._absorb(self.seq.tick(now, flush=self._streaming()))
        except Exception as exc:
            self._error("tick", exc)
        try:
            self._flush()
        except Exception as exc:
            self._error("store", exc)
        self._unjump(now)
        if now >= self._due["minute"]:
            self._due["minute"] = now + MINUTE_S
            try:
                self._refresh_minute(now)
            except Exception as exc:
                self._error("minute", exc)
        if now >= self._due["health"]:
            self._due["health"] = now + HEARTBEAT_S
            self._cpu.append((time.monotonic(), _cpu_seconds()))
            try:
                self._write_health(now)
            except Exception as exc:
                self._error("health", exc)
        if now >= self._due["equity"]:
            self._due["equity"] = now + EQUITY_S
            try:
                self._record_equity(now)
            except Exception as exc:
                self._error("equity", exc)
        if now >= self._due["prune"]:
            self._due["prune"] = now + PRUNE_S
            if self._prune_task is None or self._prune_task.done():
                self._prune_task = asyncio.ensure_future(self._prune(now))
        if self._supervised:
            self._check_tasks(now)
        if self.alerts_on and now >= self._due["movers"]:
            self._due["movers"] = now + float(self._acfg.get("poll_s", 300))
            if self._mover_task is not None and not self._mover_task.done():
                self.mover_skipped += 1
                log.info("perps: mover poll skipped: the previous one is still running")
            else:
                self._mover_task = asyncio.ensure_future(self._poll_movers(now))
        if self._alerts and (self._alert_task is None or self._alert_task.done()):
            self._alert_task = asyncio.ensure_future(self._send_alerts())

    # ------------------------------------------------------------------------------- FeedSink

    def on_trade(self, symbol: str, trade: Trade, recv_ts: float) -> None:
        if self.seq is None or symbol not in self.symbols:
            return
        if self._held is not None:
            self._hold(("on_trade", symbol, trade, recv_ts))
            return
        try:
            self._pre()
            ts, px = getattr(trade, "ts", None), getattr(trade, "px", None)
            if _finite(ts) and _finite(px) and px > 0:
                self._gap_closes(self.clock(), at_trade=(symbol, float(px), float(ts)))
                self._funding_due(float(ts))
            self._absorb(self.seq.trade(symbol, trade, recv_ts, now=self.clock(),
                                        spread_frac=self._spread.get(symbol)))
            if _finite(ts) and _finite(px) and px > 0:
                prev = self._last_px.get(symbol)
                if prev is None or ts >= prev[1]:
                    self._last_px[symbol] = (float(px), float(ts))
        except Exception as exc:
            self._error("trade", exc)
            raise

    def on_ctx(self, ctx: MarketCtx) -> None:
        if self.seq is None:
            return
        if self._held is not None:
            self._hold(("on_ctx", ctx))
            return
        try:
            sym = getattr(ctx, "symbol", None)
            if sym not in self.symbols or not _finite(getattr(ctx, "ts", None)):
                return
            rows = self.state.ctx.setdefault(sym, deque(maxlen=CTX_KEEP))
            rows.append(ctx)
            prev = self._ctx_last.get(sym)
            if prev is None or ctx.ts >= prev.ts:
                self._ctx_last[sym] = ctx
            if _finite(ctx.mark) and ctx.mark > 0:
                self._pre()
                self._funding_due(float(ctx.ts))
                self._absorb(self.seq.mark(sym, float(ctx.mark), float(ctx.ts), now=self.clock()))
        except Exception as exc:
            self._error("ctx", exc)
            raise

    def on_book(self, book: BookSnapshot) -> None:
        if self.seq is None:
            return
        if self._held is not None:
            self._hold(("on_book", book))
            return
        try:
            sym = getattr(book, "symbol", None)
            if sym not in self.symbols:
                return
            self.seq.note_book(book)
            self._spread[sym] = book.spread_frac
        except Exception as exc:
            self._error("book", exc)
            raise

    def on_liquidation(self, liq: Liquidation) -> None:
        """Totalled by the venue's time, never by arrival (6.21 requirement 1): a record that comes 20 or 90
        minutes late goes into the bucket of its own time, and one older than 6 hours is dropped."""
        if self.state is None:
            return
        try:
            sym, ts, side = getattr(liq, "symbol", None), getattr(liq, "ts", None), getattr(liq, "side", None)
            if sym not in self.symbols or side not in ("long", "short") or not _finite(ts):
                return
            usd = liq.usd
            if not _finite(usd) or usd < 0:
                return
            now = self.clock()
            bucket = int(math.floor(ts / LIQ_BUCKET_S)) * LIQ_BUCKET_S
            if bucket < now - LIQ_KEEP_S:
                return
            rows = self.state.liq.setdefault((liq.source, sym, side), deque(maxlen=128))
            for row in rows:
                if row[0] == bucket:
                    row[1] += float(usd)
                    break
            else:
                rows.append([bucket, float(usd)])
                if len(rows) > 1 and rows[-2][0] > bucket:            # a late record: keep the buckets in order
                    ordered = sorted(rows, key=lambda r: r[0])
                    rows.clear()
                    rows.extend(ordered)
            while rows and rows[0][0] < now - LIQ_KEEP_S:
                rows.popleft()
        except Exception as exc:
            self._error("liquidation", exc)
            raise

    def on_bars(self, symbol: str, tf: str, bars: list[Bar], replayed: bool) -> None:
        if self.seq is None or symbol not in self.symbols:
            return
        if self._held is not None:
            self._hold(("on_bars", symbol, tf, bars, replayed))
            return
        if tf != "1m":
            return
        try:
            self._pre()
            self._queue_bars(symbol, "1m", [b for b in bars if getattr(b, "closed", False)])   # late ones too
            for bar in sorted(bars, key=lambda b: getattr(b, "t", 0)):
                if _finite(getattr(bar, "t", None)):
                    self._funding_due(float(bar.t))
                self._absorb(self.seq.bar_1m(symbol, bar, now=self.clock()))
        except Exception as exc:
            self._error("bars", exc)
            raise

    def on_empty(self, symbol: str, start: int, end: int) -> None:
        if self.seq is None or symbol not in self.symbols:
            return
        if self._held is not None:
            self._hold(("on_empty", symbol, start, end))
            return
        try:
            self._pre()
            self._absorb(self.seq.empty(symbol, start, end, now=self.clock()))
        except Exception as exc:
            self._error("empty", exc)
            raise

    def on_gap_lost(self, symbol: str, start: int, end: int) -> None:
        """A range that can never be backfilled: every book's position on the symbol opened before its end
        closes risk_off (gap_unreplayable) at the worse of its stop and the next price (6.14)."""
        now = self.clock()
        self._lost.append((symbol, int(start), int(end), float(now)))
        log.warning("perps: %s minutes %s-%s can never be backfilled; positions opened before close risk_off",
                    symbol, start, end)
        prev = self._gap_close.get(symbol)
        self._gap_close[symbol] = (max(int(end), prev[0]) if prev else int(end), prev[1] if prev else float(now))

    def on_venue(self, venue: str, reason: str) -> None:
        """The hub moved to another bar venue: the switch (a new BarStore, baseline, InputState and Sequencer
        with the same books, seeded from the store and REST) runs at the next step; meanwhile every sink
        event is held, in order, and entries are blocked (venue_switch). The venue compared is the one the
        engine is on or moving to, so a hub that moves back before (or while) the switch runs is followed;
        events held for a venue the hub has already left are dropped (the next switch's replay covers their
        minutes from the venue the hub is on)."""
        if not isinstance(venue, str) or not venue:
            return
        target = self._switch_to[0] if self._switch_to is not None else (self._switching or self.venue)
        if venue == target:
            return
        log.warning("perps: bar venue %s -> %s (%s)", target, venue, reason)
        self._switch_to = (venue, str(reason or ""))
        self._switch_at = -math.inf
        if self._held is None:
            self._held = deque()
            self._held_dropped = 0
        elif self._held:
            self._held_dropped += len(self._held)
            self._held.clear()
        if self.state is not None:
            self.state.stale_extra.add("venue_switch")

    # ------------------------------------------------------------------------------- internals

    def _pre(self) -> None:
        """Before any call that may decide: the liquidation sources as the hub sees them now (6.21
        requirement 6), so a source counts only after its 6-hour warm-up of the current connection."""
        if self.hub is not None and self.state is not None:
            try:
                self.state.liq_since = dict(self.hub.liq_sources())
            except Exception as exc:
                self._error("liq_sources", exc)

    def _hold(self, item: tuple) -> None:
        if len(self._held) >= HOLD_MAX:
            self._held.popleft()
            self._held_dropped += 1
        self._held.append(item)

    def _streaming(self) -> list[str]:
        """The symbols whose trade stream is up: only those are flushed (6.1, 6.14)."""
        if self.hub is None:
            return list(self.symbols)
        try:
            rows = self.hub.status()
        except Exception as exc:
            self._error("hub status", exc)
            return []
        up = {getattr(r, "symbol", "") for r in rows if getattr(r, "kind", "") == "trades" and getattr(r, "ok", False)}
        return [s for s in self.symbols if s in up]

    def _gap_closes(self, now: float, at_trade: tuple[str, float, float] | None) -> None:
        if not self._gap_close:
            return
        if at_trade is not None:
            sym, px, ts = at_trade
            item = self._gap_close.pop(sym, None)
            if item is not None:
                self._absorb(self.seq.risk_off(sym, px, ts, opened_before=item[0], now=now))
            return
        for sym, (end, told) in list(self._gap_close.items()):
            if now - told < GAP_PRICE_WAIT_S:
                continue
            last = self._last_px.get(sym)
            px = last[0] if last else (self.bars.last_price(sym) if self.bars else None)
            if px is None:
                continue
            self._gap_close.pop(sym, None)
            self._absorb(self.seq.risk_off(sym, px, now, opened_before=end, now=now))

    def _interval_h(self, sym: str) -> float:
        ctx = self._ctx_last.get(sym)
        if ctx is not None and _finite(ctx.funding_interval_h) and 0 < ctx.funding_interval_h <= 24:
            return float(ctx.funding_interval_h)
        settled = self.state.settled.get(sym) if self.state else None
        if settled and _finite(settled[2]) and 0 < settled[2] <= 24:
            return float(settled[2])
        return DEFAULT_FUNDING_H.get(self.venue or "", 8.0)

    def _next_funding(self, now: float) -> None:
        for sym in self.symbols:
            step = self._interval_h(sym) * 3600.0
            self._fund_next[sym] = (math.floor(now / step) + 1) * step

    def _funding_due(self, upto: float) -> None:
        """Hand every settlement due by `upto` to the Sequencer before its minute's turn (6.14 Funding):
        at UTC multiples of the venue's interval, with the latest rate seen before it; a rate older than
        stale_after_s.ctx (or only the last settled rate) is stored as an estimate."""
        if not self.pcfg["costs"].get("funding", True) or self.seq is None:
            return
        for sym in self.symbols:
            nxt = self._fund_next.get(sym)
            while nxt is not None and nxt <= upto:
                self._settle_live(sym, nxt)
                step = self._interval_h(sym) * 3600.0
                nxt = (math.floor(nxt / step) + 1) * step
                self._fund_next[sym] = nxt

    def _settle_live(self, sym: str, when: float) -> None:
        limit = float(self.pcfg["stale_after_s"].get("ctx", 60))
        rate = ih = None
        estimated = True
        mark = None
        rows = self.state.ctx.get(sym) or ()
        best = None
        for c in rows:
            if _finite(c.ts) and c.ts < when and c.funding_rate is not None and _finite(c.funding_rate):
                if best is None or c.ts >= best.ts:
                    best = c
        if best is not None:
            rate = float(best.funding_rate)
            ih = best.funding_interval_h if _finite(best.funding_interval_h) else None
            estimated = when - best.ts > limit
            if _finite(best.mark) and best.mark > 0 and when - best.ts <= limit:
                mark = float(best.mark)
        if rate is None:
            settled = self.state.settled.get(sym)
            if settled:
                rate, ih = float(settled[1]), float(settled[2])
        if ih is None:
            ih = self._interval_h(sym)
        if mark is None:
            last = self._last_px.get(sym)
            mark = last[0] if last else (self.bars.last_price(sym) if self.bars else None)
        if rate is None or mark is None:
            log.warning("perps: no funding rate or mark for %s at %s; that settlement is not paid", sym, when)
            return
        try:
            self.seq.funding(sym, when, rate, ih, mark)
            self.store.record_settlement(sym, when, rate, ih, self.venue or "", estimated)
        except ValueError as exc:
            log.warning("perps: settlement %s at %s refused (%s)", sym, when, exc)

    def _queue_bars(self, sym: str, tf: str, bars) -> None:
        if tf not in SAVED_TFS or not bars:
            return
        slot = self._pending_bars.setdefault((sym, tf), {})
        for b in bars:
            if getattr(b, "closed", False) and _finite(getattr(b, "t", None)):
                slot[int(b.t)] = b

    def _absorb(self, rep: Report) -> None:
        """A Sequencer Report: its closed bars queued for saving, perps_last_bar moved from `checked`.
        Entries were already handled one by one through the sink (_on_entry)."""
        for sym, out in rep.bars:
            for tf, rows in out.items():
                self._queue_bars(sym, tf, rows)
        for sym, t in rep.checked:
            if t > self._last_bar.get(sym, -1):
                self._last_bar[sym] = int(t)
                self._last_bar_dirty = True
        for batch in rep.batches:
            for sym, snap in batch.snaps.items():
                self._snaps[sym] = snap

    def _flush(self) -> None:
        """Queued writes: the closed bars (src = the venue), then perps_last_bar in its own transaction,
        after every book and the shadow processed those bars (6.12)."""
        if self._pending_bars:
            pending, self._pending_bars = self._pending_bars, {}
            try:
                while pending:
                    (sym, tf), rows = next(iter(pending.items()))
                    self.store.save_bars(sym, tf, [rows[t] for t in sorted(rows)])
                    del pending[(sym, tf)]
            except BaseException:
                for key, rows in pending.items():          # unsaved: the next flush tries again (newer copy wins)
                    self._pending_bars[key] = {**rows, **self._pending_bars.get(key, {})}
                raise
        if self._last_bar_dirty:
            self._last_bar_dirty = False
            self.store.put("perps_last_bar", dict(self._last_bar))
        self._flush_journal()

    def _flush_journal(self) -> None:
        """The explained journal's lines of this second (6.22): skip groups and finished hours, then one
        append per day file. A failure here is logged and never stops the desk (the journal only reads)."""
        if self.journal is None:
            return
        now = self.clock()
        try:
            self.journal.tick(now)
            if self.journal_writer is not None:
                self.journal_writer.flush(now)
        except Exception as exc:
            self._error("journal", exc)

    def _on_entry(self, entry: tuple) -> None:
        """The Sequencer's sink: every book and shadow result the moment it happens."""
        book, sym, kind, obj = entry
        now = self.clock()
        note = None
        if self.journal is not None:
            try:
                note = self.journal.on_entry(entry)
            except Exception as exc:
                self._error("journal", exc)
        explain = note.short if note is not None and self.explain_on else None
        if kind == "decision":
            self._decisions.append(now)
            if book == "base" and getattr(obj, "action", "") == "skip" and obj.code not in BOOKKEEPING_SKIPS \
                    and _finite(obj.score):
                self._skips.append((now, obj.symbol, obj.side, float(obj.score), obj.reason))
        elif kind == "opened":
            if self.alerts_on and book in self._trade_books:
                self._queue_alert("open", book, obj, explain)
        elif kind == "closed":
            if self.alerts_on and book in self._trade_books:
                row = obj if getattr(obj, "partial", False) else self._combined(book, obj)
                self._queue_alert("close", book, row, explain)

    def _combined(self, book_name: str, piece):
        """The position's combined row (piece 0) for a final close, else the piece itself (6.21 Alerts)."""
        for b in self.books:
            if b.name == book_name:
                try:
                    for row in reversed(b.broker.recent_positions(5)):
                        if row.id == piece.id:
                            return row
                except Exception:
                    pass
        return piece

    def _queue_alert(self, kind: str, book: str, item, explain: str | None = None) -> None:
        try:
            from ctmc import alerts
            self._alerts.append(alerts.trade_alert(kind, book, item, explain=explain))
        except Exception as exc:
            self._error("trade alert", exc)

    def _say(self, text: str) -> None:
        """Queue a message for Telegram; without alerts it goes nowhere."""
        if self.alerts_on:
            self._alerts.append(text)

    async def _send_alerts(self) -> None:
        while self._alerts:
            text = self._alerts.popleft()
            await self._deliver(text)

    async def _deliver(self, text: str) -> bool:
        """notify(text) in a worker thread; a failed send is logged and dropped, never retried (6.21)."""
        try:
            ok = bool(await _to_thread(self.notify, text))
        except (asyncio.CancelledError, KeyboardInterrupt):
            raise
        except Exception as exc:
            log.warning("perps: an alert could not be sent (%s)", type(exc).__name__)
            ok = False
        if ok:
            self.alerts_sent += 1
        else:
            self.alerts_failed += 1
            log.warning("perps: an alert was not confirmed; it is dropped")
        return ok

    async def _poll_movers(self, now: float) -> None:
        """movers() in a worker thread, then alerts.mover_alerts with kv alert_state, the new state written
        back and each text delivered (6.21 Alerts)."""
        try:
            from ctmc import alerts
            rows = []
            if self.movers is not None:
                rows = await _to_thread(self.movers) or []
            state = self.store.get("alert_state", {})
            texts, new_state = alerts.mover_alerts(list(rows), self._perps_market(), state if isinstance(state, dict)
                                                   else {}, now, dict(self._acfg))
            self.store.put("alert_state", new_state)
            for text in texts:
                await self._deliver(text)
        except (asyncio.CancelledError, KeyboardInterrupt):
            raise
        except Exception as exc:
            self._error("movers", exc)

    async def _prune(self, now: float) -> None:
        total = 0
        try:
            while not self._stopping:
                n = self.store.prune(now, self.pcfg["retention_days"], batch=PRUNE_BATCH)
                total += n
                if n == 0:
                    break
                await asyncio.sleep(0)
            if total:
                log.info("perps: pruned %d old rows", total)
        except (asyncio.CancelledError, KeyboardInterrupt):
            raise
        except Exception as exc:
            self._error("prune", exc)

    async def _switch(self, now: float) -> None:
        """The venue switch contract (6.14): new BarStore, baseline and InputState seeded from the store and
        REST to a new seam, a new Sequencer with the same books, the downtime replayed (exits only, after
        perps_last_bar), then the held sink events released in order. A switch that fails is tried again
        after VENUE_RETRY_S (the events stay held, entries stay blocked); one the hub overtook (it moved
        again while this one seeded) keeps holding for the next."""
        venue, reason = self._switch_to
        self._switch_to = None
        self._switching = venue
        try:
            await self._switch_to_venue(venue, reason, now)
        except BaseException:
            if self._switch_to is None:
                self._switch_to = (venue, reason)
            self._switch_at = self.clock() + VENUE_RETRY_S
            raise
        finally:
            self._switching = None

    async def _switch_to_venue(self, venue: str, reason: str, now: float) -> None:
        old_state = self.state
        try:
            self._absorb(self.seq.tick(now))                 # anything still due on the old venue
        except Exception as exc:
            self._error("tick", exc)
        self._flush()
        seam = _day_start(now) - 86400
        bars, baselines, state = await self._seed(venue, seam, now)
        state.stale_extra.add("venue_switch")
        if old_state is not None:
            state.liq = old_state.liq                         # liquidation sources do not depend on the bar venue
            state.liq_since = dict(old_state.liq_since)
        self._install(venue, bars, baselines, state)
        self.store.put("perps_venue", venue)
        self._snaps = {}
        replay_now = self.clock()
        open_syms = {sym for b in self.books for sym in b.broker.positions}
        await self._replay(venue, seam, replay_now, self._replay_from(replay_now, open_syms))
        self._absorb(self.seq.end_replay(self.clock()))
        self._next_funding(replay_now - MINUTE_S)
        self._flush()
        if self._switch_to is not None:
            log.warning("perps: the hub moved on to %s while %s was seeded; switching again", self._switch_to[0],
                        venue)
            return
        state.stale_extra.discard("venue_switch")
        held, self._held = self._held or deque(), None
        if self._held_dropped:
            log.warning("perps: %d events dropped while switching venues", self._held_dropped)
        log.info("perps: now on %s (%s); releasing %d held events", venue, reason, len(held))
        for item in held:
            try:
                getattr(self, item[0])(*item[1:])
            except Exception:
                pass                                         # counted in _error by the method itself

    def _supervise(self, name: str, factory: Callable[[], Any]) -> None:
        task = asyncio.ensure_future(factory())
        self._supervised[name] = (factory, task)
        self._tasks = [t for t in self._tasks if not t.done()] + [task]

    def _check_tasks(self, now: float) -> None:
        """The hub's and the monitors' run() never end by contract; one that does (a bug) is logged and
        started again after TASK_RESTART_S, so the feeds never stay dead behind a beating heartbeat."""
        for name, (factory, task) in list(self._supervised.items()):
            if self._stopping or not task.done():
                continue
            at = self._restart_at.get(name)
            if at is None or at - now > TASK_RESTART_S + 1.0:
                if at is None:
                    exc = None if task.cancelled() else task.exception()
                    self._error(f"{name} task", exc if exc is not None else RuntimeError("it ended"))
                self._restart_at[name] = now + TASK_RESTART_S
            elif now >= at:
                del self._restart_at[name]
                log.warning("perps: starting the %s task again", name)
                self._supervise(name, factory)

    def _unjump(self, now: float) -> None:
        """A clock stepped back (NTP at boot, a VM resume) leaves every periodic task due far in the future:
        the heartbeat would stop until the clock caught up. A task due later than one period from now is due
        now."""
        periods = {"health": HEARTBEAT_S, "minute": MINUTE_S, "equity": EQUITY_S, "feeds": MINUTE_S,
                   "prune": max(PRUNE_S, PRUNE_FIRST_S), "movers": float(self._acfg.get("poll_s", 300))}
        for key, period in periods.items():
            due = self._due.get(key)
            if due is not None and math.isfinite(due) and due - now > period + 1.0:
                self._due[key] = now
        if self._switch_to is not None and self._switch_at - now > VENUE_RETRY_S + 1.0:
            self._switch_at = now

    def _error(self, where: str, exc: BaseException) -> None:
        """Count a failure (health errors_1h) and log it, at most once a minute per place: a bug hit on every
        trade must not fill the disk of a small VM with log lines."""
        now = self.clock()
        self._errors.append(now)
        last, quiet = self._err_logged.get(where, (-math.inf, 0))
        if now - last < MINUTE_S and now >= last:
            self._err_logged[where] = (last, quiet + 1)
            return
        if len(self._err_logged) > 256:
            self._err_logged.clear()
        self._err_logged[where] = (now, 0)
        log.warning("perps engine: %s failed (%s: %s)%s", where, type(exc).__name__, str(exc)[:200],
                    f" ({quiet} more in the last minute)" if quiet else "")

    # ------------------------------------------------------------------------------- periodic tasks

    def _refresh_minute(self, now: float) -> None:
        """Each minute: the ctx samples saved (one per symbol per minute), the intel digests the snapshots
        read, the feed status rows saved, the health snapshots."""
        for sym in self.symbols:
            ctx = self._ctx_last.get(sym)
            if ctx is not None and ctx.ts > self._ctx_saved.get(sym, -math.inf):
                self.store.record_ctx(ctx)
                self._ctx_saved[sym] = ctx.ts
        if self.news is not None:
            try:
                self.state.news = {sym: self.news.features(sym, now) for sym in self.symbols}
            except Exception as exc:
                self._error("news", exc)
                self.state.news = None
        if self.poly is not None:
            try:
                self.state.polymarket = self.poly.features(now)
            except Exception as exc:
                self._error("polymarket", exc)
                self.state.polymarket = None
        for st in self._statuses():
            try:
                self.store.set_feed_status(st)
            except Exception as exc:
                self._error("feed status", exc)
                break
        view = self.seq.inputs_as_of(now)
        for sym in self.symbols:
            try:
                kw = snapshot_inputs(view, sym, now, self.pcfg)
                self._snaps[sym] = build_snapshot(sym, now, self.bars, self.pcfg, self.baselines.get(sym), **kw)
            except Exception as exc:
                self._error("snapshot", exc)

    def _statuses(self) -> list:
        rows: list = []
        for src in (self.hub, self.news, self.poly):
            if src is None:
                continue
            try:
                rows.extend(src.status())
            except Exception as exc:
                self._error("status", exc)
        return rows

    def _marks(self, now: float) -> dict[str, tuple[float, float]]:
        out = dict(self._last_px)
        if self.bars is not None:
            for sym in self.symbols:
                if sym not in out:
                    px, last = self.bars.last_price(sym), self.bars.last_1m(sym)
                    if px is not None and last is not None:
                        out[sym] = (px, float(last + 60))
        return out

    def _record_equity(self, now: float) -> None:
        marks = self._marks(now)
        for b in self.books:
            eq = b.broker.equity(marks, now, MARK_MAX_AGE_S)
            if eq is None:
                continue
            realized = b.broker.realized
            self.store.record_equity(now, b.name, eq, realized, eq - b.broker.starting_equity - b.broker.topups - realized,
                                     len(b.broker.positions))

    # ------------------------------------------------------------------------------- health

    def _write_disabled(self, now: float) -> None:
        if not self._disabled_logged:
            log.info("perps disabled in config.yaml")
            self._disabled_logged = True
        self.store.put("perps_health", {"ts": float(now), "paper": True, "disabled": True})

    def _write_health(self, now: float, waiting: str | None = None) -> None:
        h = self.health(now)
        if waiting:
            h["waiting"] = waiting
        self.store.put("perps_health", _json_safe(h))

    def _perps_market(self) -> dict[str, dict]:
        """The heartbeat's market rows with `held`: open positions on the symbol in alerts.trade_books."""
        out = {}
        now = self.clock()
        market = self._market(now)
        for sym, row in market.items():
            held = sum(1 for b in self.books if b.name in self._trade_books and sym in b.broker.positions)
            out[sym] = {**row, "held": held}
        return out

    def _market(self, now: float) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for sym in self.symbols:
            snap = self._snaps.get(sym)
            last = self._last_px.get(sym)
            price = last[0] if last else (self.bars.last_price(sym) if self.bars else None)
            row: dict[str, Any] = {"price": _num_or_none(price), "chg_1h": None, "chg_24h": None,
                                   "trends": {tf: None for tf in TREND_TFS}, "funding_8h": None,
                                   "oi_chg_1h": None, "buy_ratio_1h": None, "volume_z": None, "regime": None,
                                   "liq_1h": None, "readiness": None,
                                   "skew_s": _num_or_none(self.bars.skew(sym)) if self.bars else None}
            if snap is not None:
                trends = {}
                for tf in TREND_TFS:
                    st = snap.trends.get(tf)
                    trends[tf] = int(st.direction) if st is not None and st.known else None
                liq = snap.liq if isinstance(snap.liq, Mapping) and snap.liq else None
                funding = snap.funding_8h if snap.funding_8h is not None else snap.funding_now_8h
                row.update(chg_1h=_num_or_none(snap.price_change_1h), chg_24h=_num_or_none(snap.price_change_24h),
                           trends=trends, funding_8h=_num_or_none(funding),
                           oi_chg_1h=_num_or_none(snap.oi_change_1h),
                           buy_ratio_1h=_num_or_none((snap.flow or {}).get("buy_ratio_1h")),
                           volume_z=_num_or_none(snap.volume_z),
                           regime=snap.regime if snap.regime and snap.regime != "unknown" else None,
                           liq_1h=({"long_usd": _num_or_none(liq.get("long_usd_1h")),
                                    "short_usd": _num_or_none(liq.get("short_usd_1h"))} if liq else None),
                           readiness=list(snap.readiness))
                if row["price"] is None:
                    row["price"] = _num_or_none(snap.price)
            out[sym] = row
        return out

    def _books_health(self, now: float) -> dict[str, dict]:
        marks = self._marks(now)
        tz = self.pcfg["timezone"]
        out = {}
        for b in self.books:
            br = b.broker
            try:
                equity = br.equity(marks, now, MARK_MAX_AGE_S)
            except Exception:
                equity = None
            try:
                paused = b.gate.status(br, now)
            except Exception as exc:
                paused = f"status unknown ({type(exc).__name__})"
            out[b.name] = {"equity": _num_or_none(equity), "open": len(br.positions),
                           "open_risk": _num_or_none(br.open_risk()), "day_net": _num_or_none(br.day_net(now, tz)),
                           "paused": paused, "trades": len(getattr(br, "_finished", ())), "opens": b.opens}
        return out

    def _intel(self, now: float) -> dict:
        intel: dict[str, Any] = {"next_event": None, "headline": None, "polymarket": None}
        event = None
        if self.news is not None:
            try:
                ahead = self.news.upcoming(now, hours=24 * 7)
                for row in ahead or ():
                    if row["ts"] >= now:
                        event = {"title": row["title"], "ts": row["ts"], "kind": row["kind"], "source": "forexfactory"}
                        break
                top = self.news.recent(1)
                if top:
                    intel["headline"] = {"title": top[0]["title"], "first_seen": top[0]["first_seen"],
                                         "assets": top[0]["assets"]}
            except Exception as exc:
                self._error("intel", exc)
        if event is None and self.seq is not None:
            try:
                st = self.seq.event_state(float(_minute(now)))
                if isinstance(st, Mapping) and _finite(st.get("next_ts")):
                    event = {"title": st.get("next_title"), "ts": st.get("next_ts"), "kind": st.get("kind"),
                             "source": st.get("source")}
            except Exception as exc:
                self._error("intel", exc)
        intel["next_event"] = event
        if self.poly is not None:
            try:
                intel["polymarket"] = [{"question": r.get("question"), "price": r.get("price"), "d24h": r.get("d24h")}
                                       for r in self.poly.top(now, 3)]
            except Exception as exc:
                self._error("intel", exc)
        return intel

    def _feeds(self, now: float, rows: list) -> list[dict]:
        out = []
        for st in rows:
            last = getattr(st, "last_ts", None)
            out.append({"source": getattr(st, "source", ""), "kind": getattr(st, "kind", ""),
                        "symbol": getattr(st, "symbol", "") or "", "ok": bool(getattr(st, "ok", False)),
                        "age_s": round(now - last, 1) if _finite(last) else None,
                        "detail": str(getattr(st, "detail", "") or "")})
        return out

    @staticmethod
    def _rate_limited(feeds: list[dict]) -> list[dict]:
        """Rows that say a venue asked us to slow down (HTTP 429, 418, Binance's WAF 403): seen before a ban."""
        marks = ("429", "418", "rate limit", "rate-limit", "waf", "slow down", "too many")
        out = []
        for f in feeds:
            text = f["detail"].lower()
            if any(m in text for m in marks):
                out.append({"source": f["source"], "kind": f["kind"], "symbol": f["symbol"], "detail": f["detail"]})
        return out

    def _parity(self) -> dict | None:
        path = self.parity_path
        if path is None:
            return None
        try:
            with open(path, "rb") as fh:
                data = fh.read(PARITY_MAX_BYTES + 1)
        except OSError:
            return None
        if len(data) > PARITY_MAX_BYTES:
            return None
        try:
            obj = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        if not isinstance(obj, Mapping):
            return None
        agreement = obj.get("agreement")
        if _finite(agreement) and 0 <= agreement <= 1:
            return {"ts": _num_or_none(obj.get("ts")), "agreement": float(agreement)}
        return None

    def _cpu_pct(self) -> float | None:
        if len(self._cpu) < 2:
            return None
        now_m, now_c = self._cpu[-1]
        first = next(((m, c) for m, c in self._cpu if now_m - m <= WINDOW_1H), self._cpu[0])
        wall = now_m - first[0]
        if wall <= 0:
            return None
        return round(100.0 * (now_c - first[1]) / wall, 2)

    def health(self, now: float) -> dict:
        """kv perps_health (6.21): units as the spec says, null for anything unknown."""
        rows = self._statuses()
        feeds = self._feeds(now, rows)
        cut = now - WINDOW_1H
        skips = [s for s in self._skips if s[0] >= cut]
        best = max(skips, key=lambda s: s[3]) if skips else None
        lag = max(self._lags) if self._lags else None
        notes = [f["detail"] for f in feeds if "page 2 failed" in f["detail"]]
        h: dict[str, Any] = {
            "ts": float(now), "version": self.version, "started_at": self.started_at, "paper": True,
            "setup": self.pcfg["setup"], "setup_since": self.setup_since,
            "disabled": False, "venue": self.venue,
            "books": self._books_health(now) if self._started else {},
            "flow": self.flow.status(now) if self.flow is not None else None,
            "market": self._market(now) if self.bars is not None else {},
            "intel": self._intel(now),
            "feeds": feeds,
            "errors_1h": sum(1 for t in self._errors if t >= cut),
            "loop_lag_ms": round(lag, 1) if lag is not None else None,
            "decisions_1h": sum(1 for t in self._decisions if t >= cut),
            "cpu_pct_1h": self._cpu_pct(),
            "rss_mb": _rss_mb(),
            "best_skip_1h": ({"symbol": best[1], "side": best[2], "score": best[3], "reason": best[4]}
                             if best else None),
            "parity": self._parity(),
            # beyond the keys the desk reads (6.21 allows them)
            "blocked": dict(self.hub.blocked()) if self.hub is not None else {},
            "rate_limits": self._rate_limited(feeds),
            "notes": notes,
            "lost_gaps": [{"symbol": s, "start": a, "end": b, "at": t} for s, a, b, t in self._lost],
            "late": ({"bars": self.bars.late_bars, "trades": self.bars.late_trades} if self.bars else None),
            "replayed_min": self.replayed_min,
            "deferred": self.seq.deferred() if self.seq is not None else 0,
            "switching": self._switch_to is not None or self._held is not None,
            "alerts": {"on": self.alerts_on, "sent": self.alerts_sent, "failed": self.alerts_failed,
                       "mover_polls_skipped": self.mover_skipped},
        }
        return h

