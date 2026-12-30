"""The perps backtester (docs/PERPS_SPEC.md 6.18): history replayed through the live code, paper only.

Nothing here places an order. The backtester is a thin driver of the shared `timing.Sequencer` (6.11b) in
backtest mode: it seeds the BarStore and the volume baselines from history up to the seam, warms the store
up to the start, then feeds every minute in order (the settlements first, `begin_minute`, each symbol's 1m
bar or the confirmation that the minute was empty, the ctx sample at a boundary, `close_minute`) and at
the end `finish`. The Sequencer owns the order of the book steps and the decisions; this module owns the
data: what is read, when it becomes known, what is a real gap and what is an empty minute.

Rules kept here, and why:
  * Seeding without look-ahead: the seam U is 00:00 UTC one day before the first replayed day. A seed bar
    must end by U (`tf_end(t, tf) <= U`) and the Backtester raises otherwise; every bar after U comes from
    the 1m chain, so no period straddles the seam.
  * Streaming and bounded memory (rule 8): the 1m bars come one file at a time, merged across symbols
    with `heapq.merge`; open interest and the equity samples sit in compact arrays; nothing larger than the
    bounded BarStore is kept per bar.
  * A minute missing from a complete 1m file (it exists, its checksum marker matches, it was read with no
    malformed row) had no trades: it goes to `Sequencer.empty` in its own turn. A minute of a missing,
    failed, unverified or damaged file is a real gap and blocks entries (6.6 rule 5); it is listed in
    `meta`. The leading run of missing files is "not listed yet": history guesses no listing date (unless
    the symbol has seeded bars: then it was listed and an absent 1m file is missing). A position open across
    a real gap closes risk_off at the worse of its stop and the next open, as live closes a lost gap.
  * OI and funding are known only from their time: a ctx sample at a boundary carries the newest open
    interest whose `known_at <= now` (never older than OI_MAX_AGE_S, else unknown), and a settlement is
    handed to the Sequencer before its minute, at the previous close.
  * `check=True` asserts at every decision that nothing from after `now` was read (bars, OI, funding).
  * `parity()` replays what the live engine stored and diffs the journals, normalizing the differences
    inherent to the two paths and counting each.
"""
from __future__ import annotations

import bisect
import calendar
import hashlib
import heapq
import json
import logging
import math
import os
import re
import sqlite3
import tempfile
import time
from array import array
from collections import Counter, deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

from ctmc.perps import history, stats
from ctmc.perps.bars import BarStore, align, resample, tf_end
from ctmc.perps.book import Book, ShadowBook, link_guides
from ctmc.perps.config import variant_config
from ctmc.perps.events import EventCalendar, load_calendar
from ctmc.perps.features import InputState, readiness
from ctmc.perps.indicators import VolumeBaseline, rolling_volume
from ctmc.perps.journal import Journal, StreamWriter
from ctmc.perps.models import (STOP_REASONS, TF_SECONDS, TIMEFRAMES, Bar, ClosedTrade, Decision, MarketCtx,
                               ShadowOutcome)
from ctmc.perps.signals import Strategy
from ctmc.perps.store import PerpsStore
from ctmc.perps.timing import Report, Sequencer, next_boundary, on_the_hour

__all__ = ["BacktestData", "BacktestResult", "Backtester", "LookAheadError", "diff_journals", "format_losers",
           "load_data", "losers_by_exit", "parity", "write_report"]

log = logging.getLogger(__name__)

DAY = 86400
SEED_TFS = ("5m", "15m", "30m", "1h", "4h", "1d")     # each from its own files; 10m from 5m; 1w, 1M from 1d
OI_MAX_AGE_S = 900.0          # three 5-minute periods: an older open interest is unknown, not "unchanged"
EQUITY_EVERY_S = 300          # mark-to-market equity sample spacing (6.18: 5-minute samples)
MARK_MAX_AGE_S = 900.0        # an open position's mark older than this skips the equity sample
CTX_LEAD_S = 7200             # ctx samples before the start, so oi_1h_ago is known at the first decision
LACKING = ["news", "order book", "liquidations", "polymarket"]   # live-only inputs (6.18 meta, 6.6 rule 7)
UNTRUSTED_WINDOW_S = 12 * 3600   # parity: a disagreement this soon after an untrusted bar is put down to it
PAIR_WINDOW_S = 30 * 60 + 120    # parity: rows of one trigger farther apart are different decisions
_PLAN_CODES = frozenset({"", "stop", "band", "leverage", "cost", "loss_cap", "notional", "room", "moved",
                         "margin"})
_LIVE_ONLY_CODES = frozenset({"security", "cascade", "event"})
_MARKER = history.MARKER_SUFFIX
_PERIOD = re.compile(r"-([0-9]{4})-([0-9]{2})(?:-([0-9]{2}))?\.zip$")


class LookAheadError(AssertionError):
    """A decision read something from after its own time (6.18 no-look-ahead check)."""


# --------------------------------------------------------------------------------------------- #
# compact sequences: a year of 5-minute rows without a tuple per row

class _Pairs(Sequence):
    """(time, value) rows in two float arrays, oldest first; reads like a list of tuples."""

    def __init__(self, rows=()) -> None:
        self.t = array("d")
        self.v = array("d")
        for ts, value in rows:
            self.append(ts, value)

    def append(self, ts: float, value: float) -> None:
        self.t.append(float(ts))
        self.v.append(float(value))

    def __len__(self) -> int:
        return len(self.t)

    def __getitem__(self, i):
        if isinstance(i, slice):
            return [(self.t[k], self.v[k]) for k in range(*i.indices(len(self.t)))]
        return self.t[i], self.v[i]

    def __eq__(self, other) -> bool:
        return isinstance(other, Sequence) and list(self) == list(other)

    def __repr__(self) -> str:
        return f"_Pairs({len(self)} rows)"

    def at_or_before(self, now: float) -> tuple[float, float] | None:
        i = bisect.bisect_right(self.t, now) - 1
        return (self.t[i], self.v[i]) if i >= 0 else None


# --------------------------------------------------------------------------------------------- #
# data

@dataclass
class BacktestData:
    """One symbol's history for a backtest (6.18). `bars_1m` streams the 1m bars from the seam on, in time
    order; `seeds` holds closed bars per timeframe that end by the seam. `complete(t)` says whether minute
    t lies in a complete 1m file (a missing minute there had no trades); None treats every missing minute as
    a real gap. `ctx`, when given (parity), are recorded ctx samples used instead of `oi`."""
    symbol: str
    bars_1m: Callable[[], Iterator[Bar]]
    seeds: dict[str, list[Bar]]
    oi: Sequence[tuple[float, float]] = field(default_factory=list)          # (known_at, open interest)
    funding: list[tuple[float, float, float]] = field(default_factory=list)  # (ts, rate, interval_h)
    seam: int | None = None
    start: float | None = None
    end: float | None = None
    venue: str = "binance"
    complete: Callable[[int], bool] | None = None
    ctx: list[MarketCtx] | None = None
    info: dict = field(default_factory=dict)       # files, gaps, listing: copied into meta


@dataclass
class BacktestResult:
    trades: dict[str, list[ClosedTrade]]
    summary: dict[str, dict]
    equity: dict[str, Sequence[tuple[float, float]]]     # mark-to-market, 5-minute samples
    skips: dict[str, dict[str, int]]                     # per book: skip code -> count
    shadow: list[ShadowOutcome]
    attribution: dict
    meta: dict
    decisions: list[Decision] = field(default_factory=list)   # kept only when asked (parity)
    # the explained journal (6.22), streamed to an unnamed temporary file while the run went: write_report
    # copies it to journal.md. None unless the Backtester was asked for it (journal=True)
    journal: object | None = field(default=None, compare=False, repr=False)


def _minute_up(ts: float) -> int:
    return int(math.ceil(float(ts) / 60.0)) * 60


def _minute_down(ts: float) -> int:
    return int(math.floor(float(ts) / 60.0)) * 60


def seam_of(start: float) -> int:
    """00:00 UTC one day before the first replayed day (6.1, 6.18)."""
    return align(_minute_up(start), "1d") - DAY


def _day_of(ts: float) -> date:
    return datetime.fromtimestamp(ts, tz=timezone.utc).date()


def _epoch_day(d: date) -> int:
    return calendar.timegm(d.timetuple())


def _iso(ts) -> str | None:
    if ts is None or not isinstance(ts, (int, float)) or not math.isfinite(ts):
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _file_period(rel: str) -> tuple[int, int] | None:
    """[start, end) in epoch seconds of a history file named as the site names it."""
    m = _PERIOD.search(rel)
    if m is None:
        return None
    if m[3]:
        first = date(int(m[1]), int(m[2]), int(m[3]))
        last = first
    else:
        first = date(int(m[1]), int(m[2]), 1)
        last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
    return _epoch_day(first), _epoch_day(last) + DAY


def _kind(rel: str) -> str | None:
    parts = rel.split("/")
    if len(parts) >= 4 and parts[1] == "klines":
        return parts[3]
    if len(parts) >= 3 and parts[1] == "metrics":
        return "metrics"
    if len(parts) >= 3 and parts[1] == "fundingRate":
        return "funding"
    return None


def _verified(path: Path) -> bool:
    """The file's sha256 matches the marker download() wrote after checking the published checksum."""
    marker = path.with_name(path.name + _MARKER)
    try:
        want = marker.read_text(encoding="ascii").strip().lower()
    except (OSError, UnicodeDecodeError):
        return False
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return False
    return h.hexdigest() == want


@dataclass
class _File:
    rel: str
    path: Path
    start: int
    end: int
    status: str            # ok | unverified | missing | not_listed | incomplete


def _scan(root: Path, rels: list[str]) -> list[_File]:
    """The files of one kind in time order with their status. The leading run of absent files (before the
    first file there) is `not_listed`: history guesses no listing date (6.16, 6.18)."""
    out: list[_File] = []
    seen_any = False
    for rel in rels:
        period = _file_period(rel)
        if period is None:
            continue
        path = root / rel
        if path.is_file():
            seen_any = True
            status = "ok" if _verified(path) else "unverified"
        else:
            status = "missing" if seen_any else "not_listed"
        out.append(_File(rel, path, period[0], period[1], status))
    return out


def _month_days(year: int, month: int) -> list[date]:
    return [date(year, month, d) for d in range(1, calendar.monthrange(year, month)[1] + 1)]


def _resolve(root: Path, rels: list[str]) -> list[str]:
    """The kline files to read for the files history listed: a month whose daily files are not all there is
    read from its monthly file when that one is (a year downloaded at once, a shorter window replayed), and
    a monthly file that is not there from the daily files of that month that are (a range downloaded in
    daily pieces). Anything else is kept as listed, so a file that is simply missing still shows as missing."""
    out: list[str] = []
    groups: dict[tuple, list[str]] = {}
    order: list[tuple] = []
    for rel in rels:
        parts = rel.split("/")
        m = _PERIOD.search(rel)
        if len(parts) != 5 or parts[1] != "klines" or m is None:
            key: tuple = ("as", rel)
        else:
            key = ("klines", parts[2], parts[3], int(m[1]), int(m[2]))
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(rel)
    for key in order:
        rows = groups[key]
        if key[0] == "as":
            out.extend(rows)
            continue
        _, pair, tf, year, month = key
        monthly = f"monthly/klines/{pair}/{tf}/{pair}-{tf}-{year:04d}-{month:02d}.zip"
        dailies = [f"daily/klines/{pair}/{tf}/{pair}-{tf}-{d:%Y-%m-%d}.zip" for d in _month_days(year, month)]
        there = [r for r in rows if (root / r).is_file()]
        if len(there) == len(rows):
            out.extend(rows)
        elif rows != [monthly] and (root / monthly).is_file():
            out.append(monthly)
        elif rows == [monthly] and any((root / r).is_file() for r in dailies):
            out.extend(dailies)
        else:
            out.extend(rows)
    return out


def _needed(kind: str, rel: str, seam: int) -> bool:
    """Whether a listed file can matter: seed timeframes only up to the seam (every later bar comes from the
    1m chain), 1m files only from the seam, metrics from two hours before it. Funding files all count (the
    rate known at the seam comes from the last settlement before it)."""
    period = _file_period(rel)
    if period is None:
        return False
    start, end = period
    if kind in SEED_TFS:
        return start < seam
    if kind == "1m":
        return end > seam
    if kind == "metrics":
        return end > seam - CTX_LEAD_S
    return True


def _file_report(files: list[_File]) -> dict:
    counts = Counter(f.status for f in files)
    return {"files": len(files), "ok": counts["ok"], "unverified": [f.rel for f in files if f.status == "unverified"],
            "missing": [f.rel for f in files if f.status == "missing"], "not_listed": counts["not_listed"],
            "incomplete": [f.rel for f in files if f.status == "incomplete"]}


class _OneMinute:
    """One symbol's 1m files: streams their bars from the seam (each file read once, whole, with
    read_klines, so the same read says whether the file was complete) and answers `complete(t)`."""

    def __init__(self, files: list[_File], seam: int, end: int, info: dict) -> None:
        self.files = files
        self.seam = seam
        self.end = end
        self.info = info
        self.starts = [f.start for f in files]
        self.read: set[int] = set()                # indexes of files read whole and complete

    def complete(self, t: int) -> bool:
        i = bisect.bisect_right(self.starts, t) - 1
        return i >= 0 and self.files[i].start <= t < self.files[i].end and i in self.read

    def __call__(self) -> Iterator[Bar]:
        last: int | None = None
        for i, f in enumerate(self.files):
            if f.end <= self.seam or f.start >= self.end or f.status in ("missing", "not_listed"):
                continue
            res = history.read_klines([f.path])
            whole = res.bad_files == 0 and res.malformed == 0 and len(res) > 0
            if not whole and f.status != "incomplete":
                f.status = "incomplete"
                self.info.setdefault("incomplete", []).append(f.rel)
            if whole and f.status == "ok":
                self.read.add(i)
            for bar in res:
                if bar.t < self.seam or (last is not None and bar.t <= last):
                    continue
                if bar.t >= self.end:
                    return
                last = bar.t
                yield bar
            del res


def load_data(dir: Path, symbols, start: float, end: float, warmup_days: int) -> dict[str, BacktestData]:
    """Each symbol's history under `dir`, in the layout `history.download(history.backtest_files(...))`
    writes (the site's own paths under the destination). `start` is the first replayed time and `end` the
    end (exclusive), epoch seconds. Raises ValueError when a symbol has no 1m file at all."""
    root = Path(dir)
    s, e = _minute_up(start), _minute_down(end)
    if not e > s:
        raise ValueError(f"the backtest needs an end after its start, got {start!r} .. {end!r}")
    seam = seam_of(s)
    first_day, last_day = _day_of(s), _day_of(e - 1)
    out: dict[str, BacktestData] = {}
    for symbol in symbols:
        rels = [rel for _, rel in history.backtest_files(symbol, first_day, last_day, warmup_days)]
        by_kind: dict[str, list[str]] = {}
        for rel in rels:
            kind = _kind(rel)
            if kind is not None:
                by_kind.setdefault(kind, []).append(rel)
        scanned = {kind: _scan(root, [r for r in sorted(_resolve(root, rows), key=lambda r: (_file_period(r) or (0, 0)))
                                      if _needed(kind, r, seam)])
                   for kind, rows in by_kind.items()}
        m1 = scanned.get("1m", [])
        if not any(f.status in ("ok", "unverified") for f in m1):
            raise ValueError(f"no 1m history for {symbol} under {root}: run `perps download` first")
        info: dict = {"files": {}, "gaps": []}
        seeds: dict[str, list[Bar]] = {}
        for tf in SEED_TFS:
            files = scanned.get(tf, [])
            there = [f.path for f in files if f.status in ("ok", "unverified")]
            got = history.read_klines(there) if there else []
            seeds[tf] = [b for b in got if b.closed and tf_end(b.t, tf) <= seam]
        if any(seeds.values()):
            # listed by the seam (its seeded bars say so): an absent 1m file from the seam on is missing
            # data, a real gap, never "not listed yet"
            for f in m1:
                if f.status == "not_listed":
                    f.status = "missing"
        oi = _Pairs()
        for known_at, value in history.read_metrics(
                [f.path for f in scanned.get("metrics", []) if f.status in ("ok", "unverified")]):
            if seam - CTX_LEAD_S <= known_at < e + 300:
                oi.append(known_at, value)
        funding = [row for row in history.read_funding(
            [f.path for f in scanned.get("funding", []) if f.status in ("ok", "unverified")]) if row[0] < e]
        for kind, files in scanned.items():
            info["files"][kind] = _file_report(files)
            for f in files:
                if f.status == "missing":
                    info["gaps"].append({"kind": kind, "file": f.rel, "from": _iso(f.start), "to": _iso(f.end)})
        info["not_listed"] = {kind: n for kind, files in scanned.items()
                              if (n := sum(1 for f in files if f.status == "not_listed"))}
        stream = _OneMinute(m1, seam, e, info)
        out[symbol] = BacktestData(symbol=symbol, bars_1m=stream, seeds=seeds, oi=oi, funding=funding, seam=seam,
                                   start=float(s), end=float(e), venue=history.SRC, complete=stream.complete,
                                   info=info)
    return out


# --------------------------------------------------------------------------------------------- #
# the backtester

class Backtester:
    """Replays BacktestData through the Sequencer in backtest mode (6.11b, 6.18). `books` names the books
    to run, and each of them opens trades whatever open_books says (None: every configured book, as the desk
    runs them, so a book left out of open_books opens nothing); `calendar` is the static release calendar
    (events.load_calendar rows), else the fixed windows apply; `check` asserts the no-look-ahead rule at
    every decision."""

    def __init__(self, pcfg: dict, data: dict[str, BacktestData], books: list[str] | None = None,
                 start: float | None = None, end: float | None = None, calendar: list[dict] | None = None,
                 check: bool = False, *, keep_decisions: bool = False, journal: bool = False) -> None:
        symbols = [sym for sym in pcfg["symbols"] if sym in data]
        if not symbols:
            raise ValueError("the backtest has no data for any configured symbol")
        self.pcfg = dict(pcfg, symbols=symbols, open_books=None if books is not None else pcfg.get("open_books"))
        self.data = data
        self.symbols = tuple(symbols)
        names = list(books) if books is not None else list(pcfg["variants"])
        unknown = [b for b in names if b not in pcfg["variants"]]
        if unknown or not names:
            raise ValueError(f"unknown or no books: {unknown or names}")
        self.book_names = names
        s = start if start is not None else max(d.start for d in data.values() if d.start is not None) \
            if any(d.start is not None for d in data.values()) else None
        e = end if end is not None else min(d.end for d in data.values() if d.end is not None) \
            if any(d.end is not None for d in data.values()) else None
        if s is None or e is None:
            raise ValueError("the backtest needs a start and an end")
        self.start, self.end = _minute_up(s), _minute_down(e)
        if not self.end > self.start:
            raise ValueError("the backtest needs an end after its start")
        short = [sym for sym in symbols if data[sym].end is not None and self.end > data[sym].end]
        if short:              # unstreamed minutes in a complete file would read as confirmed empty
            raise ValueError(f"the backtest end {_iso(self.end)} is past the data loaded for {', '.join(short)}")
        self.seam = seam_of(self.start)
        self.calendar = list(calendar or [])
        self.check = bool(check)
        self.keep_decisions = keep_decisions
        self.journal = bool(journal)
        self._journal: Journal | None = None
        self.step = TF_SECONDS[self.pcfg["decision_tf"]]
        self._oi: dict[str, _Pairs] = {}
        for sym in self.symbols:
            self._check_seeds(data[sym])
            oi = data[sym].oi
            self._oi[sym] = oi if isinstance(oi, _Pairs) else _Pairs(sorted((float(t), float(v)) for t, v in oi))

    # ------------------------------------------------------------------------------- seeds

    def _check_seeds(self, d: BacktestData) -> None:
        """6.18: seeds end by the seam; no 1w or 1M keys (seed("1d") builds them)."""
        if d.seam is not None and d.seam != self.seam:
            raise ValueError(f"{d.symbol}: the data's seam {_iso(d.seam)} is not the backtest's {_iso(self.seam)}")
        for tf, bars in d.seeds.items():
            if tf in ("1m", "1w", "1M") or tf not in TF_SECONDS:
                raise ValueError(f"{d.symbol}: no {tf!r} seeds (1m comes from the replay, 1w and 1M from 1d)")
            for b in bars:
                if tf_end(b.t, tf) > self.seam:
                    raise ValueError(f"look-ahead in the seeds: {d.symbol} {tf} bar at {_iso(b.t)} ends after the "
                                     f"seam {_iso(self.seam)}")

    # ------------------------------------------------------------------------------- run

    def run(self) -> BacktestResult:
        pcfg = self.pcfg
        tz = pcfg["timezone"]
        venue = next((d.venue for d in self.data.values()), history.SRC)
        self._now = float(self.seam)
        clock = lambda: self._now                                          # noqa: E731
        books = [Book(variant_config(pcfg, name), pcfg, store=None, clock=clock) for name in self.book_names]
        link_guides(books, pcfg)
        shadow = ShadowBook(pcfg, books)
        store = BarStore(self.symbols, venue=venue)
        vb = pcfg["volume_baseline"]
        vtz = vb.get("tz") or tz
        baselines = {sym: VolumeBaseline(vtz, vb["weekday_samples"], vb["weekend_samples"], vb["min_samples"])
                     for sym in self.symbols}
        recorded = any(self.data[s].ctx is not None for s in self.symbols)
        keep = 256 if recorded else CTX_LEAD_S // self.step + 2
        state = InputState(venue=venue)
        state.ctx = {sym: deque(maxlen=keep) for sym in self.symbols}
        strategy = Strategy(pcfg["strategy"], pcfg["risk"], pcfg["costs"], pcfg["decision_tf"], tz=vtz)
        cal = EventCalendar(pcfg["events"], static=self.calendar or None)
        seq = Sequencer(pcfg, books, shadow, store, baselines, state, strategy,
                        lambda t: cal.state(t, None), mode="backtest")
        self._seq, self._store, self._state, self._books = seq, store, state, books
        self._shadow_book = shadow
        self._baselines = baselines
        jfile = None
        if self.journal:            # the explained journal streams to disk: memory stays bounded (6.22)
            jfile = tempfile.TemporaryFile(mode="w+", encoding="utf-8")
            writer = StreamWriter(jfile, title=f"Perps backtest journal {_iso(self.start)} to {_iso(self.end)}")
            self._journal = Journal(pcfg, books, emit=writer.add)

        self._trades: dict[str, list[ClosedTrade]] = {b: [] for b in self.book_names}
        self._skips: dict[str, Counter] = {b: Counter() for b in self.book_names}
        self._shadow: list[ShadowOutcome] = []
        self._decisions: list[Decision] = []
        self._counts = Counter()
        self._equity = {b: _Pairs() for b in self.book_names}
        self._oi_used: dict[tuple[str, int], float] = {}
        self._first: dict | None = None
        self._checked = 0
        cov = {sym: {"bars_1m": 0, "cleared_minutes": 0, "gap_minutes": 0, "listed_from": None}
               for sym in self.symbols}

        for sym in self.symbols:
            _seed(store, baselines[sym], self.data[sym], self.seam)
        seeded = {sym: {tf: len(store.closed(sym, tf)) for tf in TIMEFRAMES} for sym in self.symbols}

        # settlements: the last one by the seam is the known rate; the rest go through the Sequencer in time
        due: list[tuple[float, str, float, float]] = []
        for sym in self.symbols:
            for ts, rate, ih in sorted(self.data[sym].funding):
                when = on_the_hour(ts)
                if when <= self.seam:
                    state.settled[sym] = (when, rate, ih)
                else:
                    due.append((when, sym, rate, ih))
        due.sort(key=lambda r: (r[0], self.symbols.index(r[1])))
        di = 0
        ctx_rows = {sym: (self.data[sym].ctx or []) for sym in self.symbols}
        ctx_i = {sym: 0 for sym in self.symbols}

        last: dict[str, Bar] = {}
        hole: dict[str, int] = {}                          # symbol -> first minute of a real gap not yet closed
        listed = {sym: any(self.data[sym].seeds.values()) for sym in self.symbols}   # it traded by the seam
        merged = heapq.merge(*[_tagged(self.data[sym].bars_1m(), i) for i, sym in enumerate(self.symbols)],
                             key=lambda item: (item[0], item[1]))
        head = next(merged, None)
        seq.begin_replay({sym: self.start - 60 for sym in self.symbols})
        replaying = True
        for t in range(self.seam, self.end, 60):
            self._now = float(t)
            if replaying and t >= self.start:
                seq.end_replay(self.start)
                replaying = False
                ready = {sym: readiness(store, sym, pcfg, baselines[sym], now=self.start) for sym in self.symbols}
            # every settlement due by t, at the previous close, before the minute's turn
            while di < len(due) and due[di][0] <= t:
                when, sym, rate, ih = due[di]
                di += 1
                prev = last.get(sym)
                if replaying or prev is None:
                    state.settled[sym] = (when, rate, ih)
                else:
                    seq.funding(sym, when, rate, ih, prev.c)
            if not replaying:
                self._absorb(seq.begin_minute(t))
            got: dict[str, Bar] = {}
            while head is not None and head[0] <= t:
                if head[0] == t:
                    got[self.symbols[head[1]]] = head[2]
                head = next(merged, None)
            for sym in self.symbols:
                bar = got.get(sym)
                if bar is not None:
                    if hole.pop(sym, None) is not None and not replaying:
                        # minutes nobody saw (a missing, unverified or damaged file): the stop may have been
                        # hit in them, so a position open across them closes risk_off at the worse of its
                        # stop and this open, as the live engine closes a gap it can never backfill (6.14)
                        rep = seq.risk_off(sym, float(bar.o), float(t), opened_before=float(t))
                        self._counts["gap_closes"] += len(rep.closed)
                        self._absorb(rep)
                    self._absorb(seq.bar_1m(sym, bar))
                    if sym not in last and bar.t > self.seam and not listed[sym]:
                        cov[sym]["listed_from"] = _iso(bar.t)        # its history starts after the seam
                    last[sym] = bar
                    cov[sym]["bars_1m"] += 1
                    continue
                if sym not in last and not listed[sym]:
                    continue                    # before the symbol's first bar: not listed yet, nothing to clear
                complete = self.data[sym].complete
                if complete is not None and complete(t):
                    self._absorb(seq.empty(sym, t, t + 60))
                    cov[sym]["cleared_minutes"] += 1
                else:
                    cov[sym]["gap_minutes"] += 1
                    hole.setdefault(sym, t)
            now = t + 60
            self._add_ctx(state, now, ctx_rows, ctx_i)
            if not replaying:
                self._absorb(seq.close_minute(t))
                self._journal_tick(float(now))
                if now % EQUITY_EVERY_S == 0 and now < self.end:
                    self._sample_equity(now, last, MARK_MAX_AGE_S)
        self._now = float(self.end)
        self._absorb(seq.finish({sym: (b.c, float(b.t + 60)) for sym, b in last.items()}))
        self._sample_equity(float(self.end), last, math.inf)      # every position is closed: the final equity
        if self._journal is not None:
            try:
                self._journal.finish()
                jfile.flush()
            except Exception:
                log.warning("the backtest journal could not be finished", exc_info=True)

        summary, starting = {}, {}
        for name in self.book_names:
            starting[name] = variant_config(pcfg, name)["risk"]["starting_equity"]
            summary[name] = stats.summarize(self._trades[name], starting[name], tz, equity_series=self._equity[name])
            summary[name]["slippage_stress"] = {str(k): v for k, v in
                                                stats.slippage_stress(self._trades[name], pcfg["costs"]).items()}
            summary[name]["starting_equity"] = starting[name]
        if "base" in self.book_names:
            others = [b for b in self.book_names if b != "base"]
            level = 1 - 0.05 / len(others) if others else 0.95
            for name in others:
                summary[name]["compare"] = stats.compare(self._trades[name], self._trades["base"], level=level)
                summary[name]["compare"]["judged_on"] = "shared" if name in stats.EXIT_BOOKS else "base_only vs book_only"
        meta = self._meta(venue, seeded, ready, cov)
        return BacktestResult(trades=self._trades, summary=summary, equity=self._equity,
                              skips={b: dict(sorted(c.items())) for b, c in self._skips.items()},
                              shadow=self._shadow, attribution=stats.attribution(self._shadow), meta=meta,
                              decisions=self._decisions, journal=jfile)

    # ------------------------------------------------------------------------------- inputs

    def _oi_at(self, symbol: str, now: float) -> tuple[float, float] | None:
        """(known_at, open interest) of the newest metrics row known by now, or None when there is none or
        it is older than OI_MAX_AGE_S."""
        row = self._oi[symbol].at_or_before(now)
        if row is None or now - row[0] > OI_MAX_AGE_S:
            return None
        return row

    def _add_ctx(self, state: InputState, now: int, rows: dict, idx: dict) -> None:
        """6.6 rule 6: a ctx sample at each boundary (history: OI known by now, no funding rate, no mark);
        a parity replay appends the recorded samples stamped by now instead."""
        for sym in self.symbols:
            if self.data[sym].ctx is not None:
                rec = rows[sym]
                while idx[sym] < len(rec) and rec[idx[sym]].ts <= now:
                    state.ctx[sym].append(rec[idx[sym]])
                    idx[sym] += 1
            elif now % self.step == 0 and now >= self.start - CTX_LEAD_S:
                row = self._oi_at(sym, now)
                if row is not None:
                    self._oi_used[(sym, now)] = row[0]
                state.ctx[sym].append(MarketCtx(sym, float(now), "history",
                                                open_interest=row[1] if row is not None else None,
                                                funding_rate=None))
        if now % self.step == 0:
            for key in [k for k in self._oi_used if k[1] < now - 2 * CTX_LEAD_S]:
                del self._oi_used[key]

    # ------------------------------------------------------------------------------- results

    def _journal_tick(self, now: float) -> None:
        if self._journal is not None:
            try:
                self._journal.tick(now)
            except Exception:
                log.warning("the backtest journal stopped after an error; the results are unaffected", exc_info=True)
                self._journal = None

    def _absorb(self, rep: Report) -> None:
        if self._journal is not None:
            try:
                for entry in rep.entries:
                    self._journal.on_entry(entry)
            except Exception:
                log.warning("the backtest journal stopped after an error; the results are unaffected", exc_info=True)
                self._journal = None
        for book, _sym, kind, obj in rep.entries:
            if kind == "closed":
                self._trades[book].append(obj)
            elif kind == "decision":
                self._counts["decisions"] += 1
                if obj.action == "skip":
                    self._skips[book][obj.code] += 1
                    self._counts["skips"] += 1
                else:
                    self._counts["enters"] += 1
                if self.keep_decisions:
                    self._decisions.append(obj)
            elif kind == "shadow":
                self._shadow.append(_compact(obj))
            elif kind == "opened":
                self._counts["opened"] += 1
        self._counts["replayed"] += len(rep.skipped)
        for batch in rep.batches:
            if self._first is None:
                self._first = self._describe_first(batch)
            if self.check:
                self._check_batch(batch)

    def _describe_first(self, batch) -> dict:
        out = {"ts": batch.now, "at": _iso(batch.now), "symbols": {}}
        for sym in self.symbols:
            row = {"bars": {tf: len(self._store.closed(sym, tf, until=batch.now)) for tf in TIMEFRAMES}}
            snap = batch.snaps.get(sym)
            if snap is not None:
                row["readiness"] = list(snap.readiness)
                row["trends_known"] = [tf for tf, ts in snap.trends.items() if getattr(ts, "known", False)]
                row["atr_known"] = [tf for tf, v in snap.atr.items() if v is not None]
                row["vwap_24h"] = snap.vwap_24h is not None
                row["volume_z"] = snap.volume_z is not None
                row["stale"] = list(snap.stale)
            else:
                row["readiness"] = readiness(self._store, sym, self.pcfg, self._baselines[sym], now=batch.now)
            out["symbols"][sym] = row
        return out

    def _check_batch(self, batch) -> None:
        """6.18: every bar a decision reads ends by now, the OI used was known by now, the funding rate used
        was settled by now."""
        now = batch.now
        for sym in batch.symbols:
            for tf in TIMEFRAMES:
                tail = self._store.closed(sym, tf, 1)
                if tail and tf_end(tail[-1].t, tf) > now:
                    raise LookAheadError(f"{sym} {tf} bar at {_iso(tail[-1].t)} is in the store at the "
                                         f"{_iso(now)} decision")
            cur = self._store.series(sym, "1m").current
            if cur is not None and cur.t < now:
                raise LookAheadError(f"{sym} has a forming 1m bar at the {_iso(now)} decision")
            snap = batch.snaps.get(sym)
            if snap is None or snap.ts != now:
                raise LookAheadError(f"{sym} was decided on a snapshot not taken at {_iso(now)}")
            kw = batch.inputs.get(sym, {})
            ctx = kw.get("ctx")
            if ctx is not None and not ctx.ts <= now:
                raise LookAheadError(f"{sym} ctx stamped {_iso(ctx.ts)} used at {_iso(now)}")
            if ctx is not None and ctx.open_interest is not None and self.data[sym].ctx is None:
                known = self._oi_used.get((sym, int(ctx.ts)))
                if known is None or not known <= now:
                    raise LookAheadError(f"{sym} open interest known at {_iso(known)} used at {_iso(now)}")
            fs = kw.get("funding_settled")
            if fs is not None and not fs[0] <= now:
                raise LookAheadError(f"{sym} funding settled at {_iso(fs[0])} used at {_iso(now)}")
            self._checked += 1

    def _sample_equity(self, now: float, last: Mapping[str, Bar], max_age: float) -> None:
        """Each book's equity at its marks (the last 1m close of each symbol); a sample whose open position
        has no mark at most `max_age` old is skipped, never guessed."""
        marks = {sym: (b.c, float(b.t + 60)) for sym, b in last.items()}
        for book in self._books:
            series = self._equity[book.name]
            if len(series) and series.t[-1] >= now:
                continue
            eq = book.broker.equity(marks, now, max_age)
            if eq is not None:
                series.append(now, eq)

    def _meta(self, venue: str, seeded: dict, ready: dict, cov: dict) -> dict:
        evs = [e for e in self.calendar if isinstance(e, Mapping) and isinstance(e.get("ts"), (int, float))
               and self.start <= e["ts"] < self.end]
        name = Path(str(self.pcfg["events"].get("file") or "us_events.csv")).name
        events = ({"source": "file", "file": name, "count": len(evs), "event_exits": True} if evs else
                  {"source": "fixed_windows", "file": None, "count": 0, "event_exits": False})
        coverage = {}
        for sym in self.symbols:
            d = self.data[sym]
            coverage[sym] = {
                **cov[sym], "seeds": seeded[sym], "files": d.info.get("files", {}),
                "gaps": list(d.info.get("gaps", [])) + [{"kind": "1m", "file": rel, "why": "damaged or unreadable"}
                                                        for rel in d.info.get("incomplete", [])],
                "not_listed_files": d.info.get("not_listed", {}),
                "oi": _segments([t for t, _ in d.oi] if d.ctx is None else [c.ts for c in d.ctx
                                                                              if c.open_interest is not None],
                                OI_MAX_AGE_S, self.seam, self.end),
                "funding": _segments([on_the_hour(r[0]) for r in d.funding],
                                     max((r[2] for r in d.funding), default=8.0) * 3600 * 1.5, self.seam, self.end),
            }
        return {
            "paper_only": True, "venue": venue, "symbols": list(self.symbols), "books": list(self.book_names),
            "decision_tf": self.pcfg["decision_tf"],
            "period": {"start": self.start, "end": self.end, "seam": self.seam, "start_utc": _iso(self.start),
                       "end_utc": _iso(self.end), "seam_utc": _iso(self.seam)},
            "coverage": coverage, "readiness_at_start": ready, "first_decision": self._first, "events": events,
            "inputs_lacking": list(LACKING), "check": {"enabled": self.check, "decisions_checked": self._checked},
            "counts": dict(sorted(self._counts.items())), "settings": _jsonable(self.pcfg),
            "shadow_left_out": self._shadow_book.left_out,     # setups the full shadow run could not follow
        }


def _seed(store: BarStore, baseline: VolumeBaseline, d: BacktestData, seam: int) -> None:
    """Seed one symbol at the seam (6.1, 6.18): each timeframe from its own bars, 10m resampled from 5m
    (the last period before the seam closes even without its last 5m bar), then the seeded 5m bars feed the
    volume baseline in order, as every closed 5m bar does later."""
    seeds = d.seeds
    for tf in SEED_TFS:
        if seeds.get(tf):
            store.seed(d.symbol, tf, seeds[tf], until=seam)
    ten = seeds.get("10m")
    if ten is None and seeds.get("5m"):
        ten = resample(seeds["5m"], "10m", until=seam)
    if ten:
        store.seed(d.symbol, "10m", ten, until=seam)
    five = [b for b in seeds.get("5m", ()) if b.closed and tf_end(b.t, "5m") <= seam]
    for i in range(2, len(five)):
        found = rolling_volume(five[i - 2:i + 1])
        if found is not None:
            baseline.add(*found)


_SHADOW_KEEP = ("bias", "coverage", "regime", "level", "level_kind", "target_kind", "volume_z", "oi_change_1h",
                "funding_8h", "stop_pct", "news_count_1h", "news_sentiment_1h", "fed_cut_next", "fed_cut_d24h")


def _compact(o: ShadowOutcome) -> ShadowOutcome:
    """A shadow outcome slimmed for a long run (rule 8: a year can hold tens of thousands): its features keep
    what the attribution and the reports read (the keys above, any stop_pct_<basis>, and the base book's plan
    in features["books"]); every book's verdict stays in `verdicts`."""
    feats = o.features if isinstance(o.features, dict) else {}
    keep = {k: feats[k] for k in _SHADOW_KEEP if k in feats}
    keep.update({k: v for k, v in feats.items() if isinstance(k, str) and k.startswith("stop_pct_")})
    books = feats.get("books")
    if isinstance(books, Mapping) and "base" in books:
        keep["books"] = {"base": books["base"]}
    o.features = keep
    return o


def _tagged(bars: Iterator[Bar], i: int) -> Iterator[tuple[int, int, Bar]]:
    """(time, symbol index, bar): the merge key across symbols (each symbol's times are strictly rising)."""
    for b in bars:
        yield b.t, i, b


def _segments(times: Sequence[float], max_gap: float, lo: float, hi: float) -> list[dict]:
    """Coverage of a series as separate segments: a pause longer than max_gap starts a new one."""
    out: list[list[float]] = []
    for t in times:
        if not lo - max_gap <= t < hi:
            continue
        if out and t - out[-1][1] <= max_gap:
            out[-1][1] = t
        else:
            out.append([t, t])
    return [{"from": _iso(a), "to": _iso(b), "rows_span_h": round((b - a) / 3600.0, 2)} for a, b in out]


def _jsonable(value, depth: int = 0):
    if depth > 12:
        return None
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = sorted(value, key=str) if isinstance(value, (set, frozenset)) else value
        return [_jsonable(v, depth + 1) for v in items]
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if hasattr(value, "__dataclass_fields__"):
        return {k: _jsonable(getattr(value, k), depth + 1) for k in value.__dataclass_fields__}
    return str(value)


# --------------------------------------------------------------------------------------------- #
# how the losers ended

_GROUPS = ("stop_hit", "liquidated", "other")


def _group_of(reason: str) -> str:
    if reason in STOP_REASONS:
        return "stop_hit"
    if reason == "liquidation":
        return "liquidated"
    return "other"


def _loss_table(losers: list[ClosedTrade]) -> dict:
    out = {}
    for g in _GROUPS:
        rows = [p for p in losers if _group_of(p.reason) == g]
        rs = [p.r_multiple for p in rows if isinstance(p.r_multiple, (int, float)) and math.isfinite(p.r_multiple)]
        out[g] = {"n": len(rows), "net": math.fsum(p.net for p in rows if math.isfinite(p.net)),
                  "avg_r": math.fsum(rs) / len(rs) if rs else None,
                  "reasons": dict(sorted(Counter(p.reason for p in rows).items()))}
    return out


def losers_by_exit(trades: Mapping[str, Sequence[ClosedTrade]]) -> dict:
    """How each book's losing positions ended, overall and per symbol: hit their stop (any stop reason:
    initial, breakeven, trail, trend flip), got liquidated, or closed another way (time, event, risk off,
    end of data, ...). A position is all its pieces (stats.positions_from_pieces); its ending is its last
    piece's reason; a loser is a position whose outcome is "loss"."""
    out = {}
    for book, rows in trades.items():
        pos = stats.positions_from_pieces(rows)
        losers = [p for p in pos if p.outcome == "loss"]
        symbols = sorted({p.symbol for p in losers})
        out[book] = {"positions": len(pos), "losers": len(losers), "by_exit": _loss_table(losers),
                     "by_symbol": {sym: {"losers": sum(1 for p in losers if p.symbol == sym),
                                         "by_exit": _loss_table([p for p in losers if p.symbol == sym])}
                                   for sym in symbols}}
    return out


def _r(v) -> str:
    return "n/a" if v is None or not math.isfinite(v) else f"{v:+.2f}R"


def format_losers(table: Mapping[str, dict]) -> str:
    """Plain text for the terminal and report.md: one line per book, one per symbol under it."""
    lines = ["How the losers ended (positions closed at a loss)"]
    for book, row in table.items():
        ex = row["by_exit"]
        others = ", ".join(f"{k} {n}" for k, n in ex["other"]["reasons"].items())
        lines.append(f"{book}: {row['losers']} losers of {row['positions']} positions · stop hit {ex['stop_hit']['n']} "
                     f"(avg {_r(ex['stop_hit']['avg_r'])}) · liquidated {ex['liquidated']['n']} "
                     f"(avg {_r(ex['liquidated']['avg_r'])}) · other {ex['other']['n']}"
                     + (f" ({others})" if others else ""))
        for sym, srow in row["by_symbol"].items():
            sx = srow["by_exit"]
            lines.append(f"  {sym}: {srow['losers']} · stop hit {sx['stop_hit']['n']} · liquidated "
                         f"{sx['liquidated']['n']} · other {sx['other']['n']}")
    return "\n".join(lines)


# --------------------------------------------------------------------------------------------- #
# the report

def _money(v) -> str:
    return "n/a" if v is None or not isinstance(v, (int, float)) or not math.isfinite(v) else f"{'+' if v >= 0 else '-'}${abs(v):,.2f}"


def _usd(v) -> str:
    return "n/a" if v is None or not isinstance(v, (int, float)) or not math.isfinite(v) else f"${v:,.2f}"


def _num(v, fmt: str = ".2f") -> str:
    return "n/a" if v is None or not isinstance(v, (int, float)) or not math.isfinite(v) else format(v, fmt)


def _events_line(meta: Mapping) -> str:
    ev = meta.get("events") or {}
    if ev.get("source") == "file":
        return f"events: file {ev.get('file')} ({ev.get('count')} events)"
    return "events: fixed windows (entries only), event exits off: no calendar"


def _book_lines(name: str, s: Mapping, skips: Mapping) -> list[str]:
    ci = s.get("expectancy_r_ci")
    interval = (f"95% interval {_r(ci[0])} to {_r(ci[1])}" if isinstance(ci, (list, tuple)) and len(ci) == 2
                else "interval n/a (under 10 positions with an R, or one day)")
    viable = s.get("viable")
    conc = s.get("concentration")
    stress = s.get("slippage_stress") or {}
    out = [f"### {name}", "",
           f"- Expectancy: **{_r(s.get('expectancy_r'))}** per position ({interval}); "
           f"{_money(s.get('expectancy'))} per position",
           f"- Verdict: {s.get('verdict')} ({s.get('trades')} positions, {s.get('losses')} losses, win rate "
           f"{_num(s['win_rate'] * 100, '.0f') + '%' if isinstance(s.get('win_rate'), (int, float)) else 'n/a'})",
           f"- Viable: {'yes' if viable else 'no' if viable is False else 'n/a'} (gross "
           f"{_num(s.get('gross_bps'), '.1f')} bps vs costs {_num(s.get('cost_bps'), '.1f')} bps per position)",
           "- Concentration: " + (f"{conc['symbol']} carries {conc['share'] * 100:.0f}% of the positive net"
                                  + (" (concentrated)" if s.get("concentrated") else "") if conc else "none"),
           f"- Net {_money(s.get('net'))}; at 1.5x slippage {_money(stress.get('1.5'))}; at 2x "
           f"{_money(stress.get('2.0'))}",
           f"- Max drawdown {_usd(s.get('max_drawdown'))} ({_num(s.get('max_drawdown_pct'), '.1f')}%, "
           f"{s.get('drawdown_basis')}); liquidations {s.get('liquidations')}; fees {_usd(s.get('fees'))}; "
           f"funding paid {_money(s.get('funding'))}"]
    if skips:
        top = sorted(skips.items(), key=lambda kv: (-kv[1], kv[0]))[:8]
        out.append("- Skips: " + ", ".join(f"{code} {n}" for code, n in top))
    cmp_ = s.get("compare")
    if cmp_:
        if cmp_.get("judged_on") == "shared":
            sh = cmp_["shared"]
            ci2 = sh.get("ci")
            out.append(f"- Against base (same entries): {sh['n']} shared, mean difference {_r(sh.get('mean_diff_r'))}"
                       + (f" ({sh.get('level', 0.95) * 100:.1f}% interval {_r(ci2[0])} to {_r(ci2[1])})"
                          if ci2 else " (interval n/a)"))
        else:
            bo, ko = cmp_["base_only"], cmp_["book_only"]
            out.append(f"- Against base: base took {bo['n']} it refused (mean {_r(bo.get('mean_r'))}); it took "
                       f"{ko['n']} base did not (mean {_r(ko.get('mean_r'))})")
    out.append("")
    return out


def write_report(result: BacktestResult, out: Path) -> list[Path]:
    """summary.json, report.md and equity.png (left out when matplotlib cannot draw it) in `out`, and
    journal.md when the run kept the explained journal (6.22)."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    meta = result.meta
    losers = losers_by_exit(result.trades)
    period = meta.get("period", {})
    books = list(result.summary)
    doc = {"meta": meta, "books": {b: {"summary": result.summary[b], "skips": result.skips.get(b, {}),
                                       "equity_last": (result.equity[b][-1] if len(result.equity.get(b, ())) else None)}
                                   for b in books},
           "attribution": result.attribution, "losers": losers, "shadow_outcomes": len(result.shadow)}
    paths = []
    sj = out / "summary.json"
    _atomic_write(sj, json.dumps(_jsonable(doc), indent=1, sort_keys=True, allow_nan=False))
    paths.append(sj)

    lines = ["# Perps backtest · paper only", "",
             f"Period: {period.get('start_utc')} to {period.get('end_utc')} (seam {period.get('seam_utc')}) · "
             f"venue {meta.get('venue')} · symbols {', '.join(meta.get('symbols', []))} · decisions on "
             f"{meta.get('decision_tf')} bars",
             "", _events_line(meta), "",
             f"Inputs the backtest lacks compared with live: {', '.join(meta.get('inputs_lacking', []))}.", ""]
    gaps = [(sym, g) for sym, c in (meta.get("coverage") or {}).items() for g in c.get("gaps", [])]
    for sym, c in (meta.get("coverage") or {}).items():
        lines.append(f"- {sym}: {c.get('bars_1m', 0)} 1m bars, {c.get('cleared_minutes', 0)} empty minutes "
                     f"confirmed, {c.get('gap_minutes', 0)} gap minutes"
                     + (f"; history starts {c['listed_from']} (not listed before)" if c.get("listed_from") else "")
                     + ("; files not listed yet: " + ", ".join(f"{k} {n}" for k, n in c["not_listed_files"].items())
                        if c.get("not_listed_files") else ""))
    if gaps:
        lines.append(f"- Missing or damaged files (real gaps, entries blocked around them): {len(gaps)}")
        for sym, g in gaps[:20]:
            lines.append(f"  - {sym} {g.get('kind')}: {g.get('file')}")
    lines += ["", "## Books", "",
              "R per position after fees, slippage and funding comes first; dollars beside it. A book is judged "
              "only with at least 100 positions and 30 losses.", ""]
    for b in books:
        lines += _book_lines(b, result.summary[b], result.skips.get(b, {}))
    lines += ["## How the losers ended", "", "```", format_losers(losers), "```", ""]
    lines += _attribution_lines(result.attribution, int(meta.get("shadow_left_out") or 0))
    md = out / "report.md"
    _atomic_write(md, "\n".join(lines) + "\n")
    paths.append(md)

    picture = None
    try:
        from ctmc.perps import charts
        picture = charts.equity_chart({b: list(result.equity[b]) for b in books if len(result.equity.get(b, ()))},
                                        "Backtest equity by book · paper", meta.get("settings", {}).get("timezone")
                                        or "UTC")
    except Exception:                                   # charts logs its own failures; a report never fails on a picture
        log.warning("the equity chart could not be drawn", exc_info=True)
    if picture:
        png = out / "equity.png"
        _atomic_write(png, picture)
        paths.append(png)
    if result.journal is not None:
        jp = out / "journal.md"
        _copy_journal(result.journal, jp, result.skips)
        paths.append(jp)
    return paths


def _copy_journal(src, path: Path, skips: Mapping[str, Mapping[str, int]]) -> None:
    """Stream the run's journal into `path` (a temporary file, then os.replace), with the run's skip totals
    by code at the end."""
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".part", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            src.flush()
            src.seek(0)
            while True:
                chunk = src.read(1 << 20)
                if not chunk:
                    break
                fh.write(chunk)
            src.seek(0, os.SEEK_END)
            fh.write("\n## Skips over the whole run, by code\n\n")
            for book, codes in skips.items():
                text = ", ".join(f"{c} {n}" for c, n in sorted(codes.items(), key=lambda kv: (-kv[1], kv[0])))
                fh.write(f"- {book}: {text or 'none'}\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def _attribution_lines(attr: Mapping, left_out: int = 0) -> list[str]:
    lines = ["## Filter attribution (shadow run)", ""]
    if left_out:
        lines += [f"{left_out:,} setup{' was' if left_out == 1 else 's were'} left out because the shadow run was "
                  "full; every shadow trade it opened was followed to its end.", ""]
    blockers = (attr or {}).get("blockers") or {}
    if not blockers:
        return lines + ["No shadow outcomes yet.", ""]
    rankable = {c: r for c, r in blockers.items() if r.get("removed", 0) >= 100 and r.get("removed_losses", 0) >= 30}
    if not rankable:
        lines += ["Too early to rank filters (a filter is ranked with at least 100 removed setups including 30 "
                  "losses).", ""]
    lines += ["| code | removed | removed losses | removed mean R | kept | kept mean R |", "|---|---|---|---|---|---|"]
    order = sorted(blockers, key=lambda c: ((rankable[c].get("removed_mean_r") or 0.0) if c in rankable else math.inf, c))
    for code in order:
        r = blockers[code]
        lines.append(f"| {code} | {r.get('removed')} | {r.get('removed_losses')} | {_r(r.get('removed_mean_r'))} | "
                     f"{r.get('kept')} | {_r(r.get('kept_mean_r'))} |")
    lines.append("")
    books = (attr or {}).get("books") or {}
    if books:
        lines += ["| book | refused | refused losses | refused mean R | kept | kept mean R |", "|---|---|---|---|---|---|"]
        for b, r in books.items():
            lines.append(f"| {b} | {r.get('removed')} | {r.get('removed_losses')} | {_r(r.get('removed_mean_r'))} | "
                         f"{r.get('kept')} | {_r(r.get('kept_mean_r'))} |")
        lines.append("")
    return lines


def _atomic_write(path: Path, data: str | bytes) -> None:
    """A temporary file in the same directory, flushed, then os.replace: a reader sees the old file or the
    new one, never half of one."""
    path = Path(path)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".part", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data.encode("utf-8") if isinstance(data, str) else data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


# --------------------------------------------------------------------------------------------- #
# parity: replay the live store and diff the journals

_READY_TF = re.compile(r"\b(5m|10m|15m|30m|1h|4h|1d|1w|1M)\b")


def _seam_missing(store: BarStore, baselines: Mapping[str, VolumeBaseline], pcfg: dict, seam: int) -> list[str]:
    """The timeframes whose seeded bars cannot make the symbol ready at the seam. The 1m items (24h VWAP,
    taker flow) are built by the warm-up and do not count; the volume baseline counts as 5m."""
    missing: set[str] = set()
    for sym in pcfg["symbols"]:
        for item in readiness(store, sym, pcfg, baselines[sym], now=seam):
            if item.startswith(("24h VWAP", "taker flow")):
                continue
            if item.startswith("volume baseline"):
                missing.add("5m")
                continue
            if item.startswith("prior day"):
                missing.add("1d")
                continue
            if item.startswith("prior week"):
                missing.add("1w")
                continue
            m = _READY_TF.search(item)
            if m:
                missing.add(m[1])
    return [tf for tf in TIMEFRAMES if tf in missing]


def _boundary(ts: float, step: int) -> int:
    return int(math.floor(ts / step)) * step


def diff_journals(live: Sequence[Decision], replay: Sequence[Decision], step: int,
                  untrusted: Mapping[str, Sequence[int]] | None = None, *,
                  window_s: float | None = None) -> dict:
    """The live journal against the replay's, by (book, trigger_id, action) (6.18). Decisions without a
    trigger id (a `replayed` note) are not compared, but a live `replayed` note marks its boundary as one
    where a stream outage turned bars into a late batch. Rows pair in time order, but only within
    `window_s` of each other (default: the 30-minute retest window plus 120 s): a trigger id comes back
    after a rearm, so rows farther apart are different decisions and each is compared on its own. Each
    difference inherent to the two paths is normalized and counted; the rest are disagreements."""
    untrusted = untrusted or {}
    window = float(window_s) if window_s is not None else PAIR_WINDOW_S
    diffs = Counter({"retest_fills": 0, "late_boundary_fills": 0, "untrusted_bars": 0, "live_only_inputs": 0,
                     "late_batch_after_outage": 0})
    outage = {(d.variant, _boundary(d.ts, step)) for d in live if d.code == "replayed"}
    outage_any = {b for _, b in outage}

    def key(d: Decision) -> tuple:
        return d.variant, d.trigger_id, d.action

    groups: dict[tuple, tuple[list, list]] = {}
    for d in sorted((d for d in live if d.trigger_id), key=lambda d: d.ts):
        groups.setdefault(key(d), ([], []))[0].append(d)
    for d in sorted((d for d in replay if d.trigger_id), key=lambda d: d.ts):
        groups.setdefault(key(d), ([], []))[1].append(d)
    by_id: dict[tuple, dict[str, list]] = {}
    for d in live:
        if d.trigger_id:
            by_id.setdefault((d.variant, d.trigger_id), {"live": [], "replay": []})["live"].append(d)
    for d in replay:
        if d.trigger_id:
            by_id.setdefault((d.variant, d.trigger_id), {"live": [], "replay": []})["replay"].append(d)

    agreed = 0
    mismatches: list[dict] = []

    def maker(d: Decision) -> bool:
        return getattr(d.plan, "maker", False) is True

    def spread_known(d: Decision) -> bool:
        v = (d.features or {}).get("spread_frac") if isinstance(d.features, Mapping) else None
        return isinstance(v, (int, float)) and not isinstance(v, bool)

    def explain(d: Decision, side: str) -> str | None:
        b = _boundary(d.ts, step)
        if (d.variant, b) in outage or (side == "replay" and b in outage_any):
            return "late_batch_after_outage"
        other = [x for x in by_id.get((d.variant, d.trigger_id), {}).get("replay" if side == "live" else "live", [])
                 if abs(x.ts - d.ts) <= window]          # the other side of this row: near it, never days away
        lv = [d] if side == "live" else other
        if any(x.code in _LIVE_ONLY_CODES or set(x.blockers or {}) & _LIVE_ONLY_CODES for x in lv):
            return "live_only_inputs"
        if other and any(spread_known(x) for x in lv) and d.code in _PLAN_CODES and \
                all(x.code in _PLAN_CODES for x in other):
            return "live_only_inputs"
        for t in untrusted.get(d.symbol, ()):
            if t <= d.ts <= t + UNTRUSTED_WINDOW_S:
                return "untrusted_bars"
        return None

    for k, (lrows, rrows) in groups.items():
        pairs, lone_l, lone_r = _pair_in_window(lrows, rrows, window)
        for a, b in pairs:
            if a.action == "enter" and _minute_down(a.ts) != _minute_down(b.ts):
                if maker(a) or maker(b):
                    diffs["retest_fills"] += 1
                elif abs(a.ts - b.ts) <= 120:
                    diffs["late_boundary_fills"] += 1
                else:
                    mismatches.append({"side": "both", "book": a.variant, "symbol": a.symbol,
                                       "trigger_id": a.trigger_id, "action": a.action, "code": a.code,
                                       "live_ts": a.ts, "replay_ts": b.ts, "why": "fill time differs"})
                    continue
            agreed += 1
        for side, rows in (("live", lone_l), ("replay", lone_r)):
            for d in rows:
                why = explain(d, side)
                if why is not None:
                    diffs[why] += 1
                else:
                    mismatches.append({"side": side, "book": d.variant, "symbol": d.symbol,
                                       "trigger_id": d.trigger_id, "action": d.action, "code": d.code, "ts": d.ts})
    compared = agreed + len(mismatches)
    return {"agreed": agreed, "disagreements": len(mismatches), "compared": compared,
            "agreement": agreed / compared if compared else None, "differences": dict(diffs),
            "mismatches": sorted(mismatches, key=lambda m: (m.get("ts") or m.get("live_ts") or 0, m["book"]))}


def _pair_in_window(lrows: list, rrows: list, window: float) -> tuple[list, list, list]:
    """Pair two time-ordered lists in order, a pair only when its rows are at most `window` apart; the rest
    stay unpaired on their side."""
    pairs, lone_l, lone_r = [], [], []
    i = j = 0
    while i < len(lrows) and j < len(rrows):
        a, b = lrows[i], rrows[j]
        if abs(a.ts - b.ts) <= window:
            pairs.append((a, b))
            i += 1
            j += 1
        elif a.ts < b.ts:
            lone_l.append(a)
            i += 1
        else:
            lone_r.append(b)
            j += 1
    lone_l.extend(lrows[i:])
    lone_r.extend(rrows[j:])
    return pairs, lone_l, lone_r


def _copy_store(src: Path, dst: Path) -> None:
    """A consistent copy of the live store, read through a read-only connection (its log included), so the
    live file is never opened for writing."""
    PerpsStore(src, readonly=True).close()             # refuses a missing, empty or foreign file (StoreError)
    real = Path(src).resolve()
    log_there = real.with_name(real.name + "-wal").exists()
    uri = real.as_uri() + ("?mode=ro" if log_there else "?mode=ro&immutable=1")   # as store.py reads it
    source = sqlite3.connect(uri, uri=True, timeout=3)
    try:
        target = sqlite3.connect(str(dst))
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()


def parity(pcfg: dict, store_path: Path, start: float, end: float, out: Path | None = None, *,
           clock: Callable[[], float] = time.time, calendar: list[dict] | None = None) -> dict:
    """Replay the 1m bars, ctx samples and settlements the live engine stored for [start, end) through the
    Backtester and diff its decisions against the live journal (6.18). The store is copied read-only first.
    `calendar` is the static release calendar (None: events.load_calendar of pcfg events.file, a path
    relative to the working directory). With `out`, the result is written atomically (the desk reads
    `agreement` and `ts`, or `status` "insufficient_seeds" with `missing`)."""
    with tempfile.TemporaryDirectory(prefix="ctmc-parity-") as tmp:
        copy = Path(tmp) / "perps.sqlite"
        _copy_store(Path(store_path), copy)
        store = PerpsStore(copy, readonly=True)
        try:
            result = _parity(pcfg, store, start, end, clock, calendar)
        finally:
            store.close()
    if out is not None:
        _atomic_write(Path(out), json.dumps(_jsonable(result), indent=1, sort_keys=True, allow_nan=False))
    return result


def _parity(pcfg: dict, store: PerpsStore, start: float, end: float, clock, calendar) -> dict:
    s, e = _minute_up(start), _minute_down(end)
    if not e > s:
        raise ValueError("parity needs an end after its start")
    seam = seam_of(s)
    symbols = list(pcfg["symbols"])
    srcs = Counter()
    m1: dict[str, list[Bar]] = {}
    for sym in symbols:
        rows = [b for b in store.bars(sym, "1m", since=seam) if b.t < e]
        m1[sym] = rows
        srcs.update(b.src for b in rows if b.t >= s)
    if not srcs:
        return {"status": "insufficient_seeds", "missing": ["1m"], "ts": clock()}
    venue = srcs.most_common(1)[0][0]
    warm = int(pcfg["backtest"]["warmup_days"])
    data: dict[str, BacktestData] = {}
    bars = BarStore(symbols, venue=venue)
    vb = pcfg["volume_baseline"]
    baselines = {sym: VolumeBaseline(vb.get("tz") or pcfg["timezone"], vb["weekday_samples"], vb["weekend_samples"],
                                     vb["min_samples"]) for sym in symbols}
    untrusted: dict[str, list[int]] = {}
    empty_minutes = 0
    for sym in symbols:
        seeds = {}
        for tf in SEED_TFS:
            since = seam - (1700 if tf == "1d" else warm) * DAY
            seeds[tf] = [b for b in store.bars(sym, tf, since=since, src=venue) if tf_end(b.t, tf) <= seam]
        rows = [b for b in m1[sym] if b.src == venue]
        untrusted[sym] = [b.t for b in rows if not (min(b.o, b.c) >= b.l and max(b.o, b.c) <= b.h)]
        if rows:
            empty_minutes += (e - rows[0].t) // 60 - len(rows)
        ctx = [c for c in store.ctx_series(sym, seam - CTX_LEAD_S) if c.ts < e]
        funding = [r for r in store.settlements(sym, seam - 3 * DAY) if r[0] < e]
        data[sym] = BacktestData(symbol=sym, bars_1m=(lambda rows=rows: iter(rows)), seeds=seeds, funding=funding,
                                 seam=seam, start=float(s), end=float(e), venue=venue,
                                 complete=lambda t: True, ctx=ctx, info={})
        _seed(bars, baselines[sym], data[sym], seam)
    missing = _seam_missing(bars, baselines, dict(pcfg, symbols=symbols), seam)
    if missing:
        return {"status": "insufficient_seeds", "missing": missing, "ts": clock(), "venue": venue}

    if calendar is None:
        path = pcfg["events"].get("file")
        calendar = load_calendar(Path(path)) if path else []
    cal = calendar
    result = Backtester(pcfg, data, start=s, end=e, calendar=cal, keep_decisions=True).run()
    books = set(result.trades)
    first = next_boundary(s, pcfg["decision_tf"])                 # the replay decides from this boundary on
    live = [d for d in store.decisions(since=first, limit=None) if d.ts < e and d.variant in books]
    replay = [d for d in result.decisions if first <= d.ts < e]   # the same window: a decision at e has no live row
    retest = max(int(variant_config(pcfg, b)["strategy"]["retest_minutes"]) for b in books)
    diff = diff_journals(live, replay, TF_SECONDS[pcfg["decision_tf"]], untrusted,
                         window_s=retest * 60 + 120)
    held = {(t.variant, t.id) for t in store.trades(since=s) if t.opened_at < s}
    held |= {(p.variant, p.id) for p in store.positions() if p.opened_at < s}
    open_at_start = Counter(book for book, _ in held)             # the replay starts flat: say so
    status = "ok" if diff["compared"] else "no_decisions"
    out = {"status": status, "ts": clock(), "agreement": diff["agreement"], "start": s, "end": e, "seam": seam,
           "venue": venue, "compared": diff["compared"], "agreed": diff["agreed"],
           "disagreements": diff["disagreements"], "differences": diff["differences"],
           "mismatches": diff["mismatches"][:50], "live_decisions": len(live),
           "replay_decisions": len(replay), "empty_minutes": max(0, empty_minutes),
           "untrusted_bars": sum(len(v) for v in untrusted.values()),
           "positions_open_at_start": dict(sorted(open_at_start.items())),
           "events": result.meta["events"]}
    return out
