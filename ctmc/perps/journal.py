"""The explained journal (docs/PERPS_SPEC.md 6.22): every book result the Sequencer reports, turned into
plain English by `explain.py` and written where the owner can read it.

`Journal` is the collector: it is fed each Report entry (`on_entry`, the engine's sink and the backtester's
absorb), pairs an enter Decision with the Position it opened, keeps a reference to each open Position (the
broker changes that object in place, so the exit can read its stop history and flags), tells a waiting
order's end from a skip at the decision, groups a setup's skips across books into one line, dedupes a setup
that repeats within the hour, and rolls the skip counts up by hour. It does no I/O itself: every finished
Note goes to `emit` (a writer's `add`). Memory is bounded: open positions, waiting orders and pieces are
dropped when they end, and every buffer has a cap.

`JournalWriter` appends the Notes to `<folder>/YYYY-MM-DD.md` and a JSONL twin, one file pair per day of
the desk's time zone (`pcfg["timezone"]`, the day the owner lives in), newest at the bottom. It writes in
`flush()`, which the engine calls in the flush it already runs each second, so the event loop never waits
on more than one second of lines; files older than `keep_days` are pruned once a day, and a day file that
reaches `max_bytes` stops taking skip lines and roll-ups (entries and exits go on up to a hard cap), with
one line saying so. `StreamWriter` appends a backtest's Notes to one stream (journal.md). `read_journal`
reads the recent day files back for `perps journal`.

The journal only reads: no decision, fill or exit depends on it, and a failure in it is logged, never
raised into the trading path (the callers wrap it).
"""
from __future__ import annotations

import json
import logging
import re
from collections import Counter, OrderedDict
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, TextIO
from zoneinfo import ZoneInfo

from ctmc.perps.config import variant_config
from ctmc.perps.explain import (GLOSS_R, EntryInfo, Note, explain_entry, explain_exit, explain_order_end,
                                explain_partial, explain_rollup, explain_skips)

__all__ = ["Journal", "JournalWriter", "StreamWriter", "read_journal", "JOURNAL_DIR", "day_file"]

log = logging.getLogger(__name__)

JOURNAL_DIR = "perps-journal"
ORDER_END_CODES = frozenset({"expired", "moved"})     # these skip codes only ever end a waiting order
QUIET_CODES = frozenset({"used", "replayed", "shutdown"})   # bookkeeping: counted in the roll-up, never a line
REPEAT_S = 3600.0                  # a setup with the same verdicts within this long is not listed again
MAX_GROUPS = 2000                  # skip groups buffered between flushes (past that: counted, not listed)
MAX_SEEN = 4096                    # setups remembered for the repeat check
MAX_BUFFER = 20_000                # notes waiting for the writer's flush
KEEP_DAYS = 90
MAX_DAY_BYTES = 16 * 1024 * 1024   # a day file past this takes no more skip lines or roll-ups ...
HARD_DAY_BYTES = 24 * 1024 * 1024  # ... and past this nothing more that day
_DAY_NAME = re.compile(r"^(\d{4}-\d{2}-\d{2})\.(md|jsonl)$")
_ITEM = re.compile(r"^- \d{2}:\d{2}")         # a one-line item (a skip, an order's end, a roll-up) starts with its time


def _zone(tz: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(tz or "UTC")
    except Exception:
        return ZoneInfo("UTC")


def day_file(ts: float, tz: str | None) -> str:
    """YYYY-MM-DD: the day of `ts` in the desk's time zone."""
    return datetime.fromtimestamp(float(ts), _zone(tz)).strftime("%Y-%m-%d")


class Journal:
    """Turns Report entries into Notes (6.22). `books` are the live Book objects (for the waiting orders,
    the open positions after a restart and the combined row of a finished position); `emit` gets each Note
    when it is final."""

    def __init__(self, pcfg: Mapping, books: Sequence = (), *, emit: Callable[[Note], None] | None = None) -> None:
        self.pcfg = pcfg
        self.tz = pcfg.get("timezone")
        self.books = list(books)
        self.emit = emit or (lambda note: None)
        self._vcfg: dict[str, dict] = {}
        for name in (pcfg.get("variants") or {}):
            try:
                self._vcfg[name] = variant_config(dict(pcfg), name)
            except Exception:
                pass
        self._enter: dict[tuple[str, str], Any] = {}             # (book, symbol) -> the enter Decision
        self._open: dict[str, Any] = {}                          # position id -> Position (the live object)
        self._info: dict[str, EntryInfo] = {}                    # position id -> what the entry knew
        self._pieces: dict[str, list] = {}                       # position id -> pieces seen
        self._waiting: dict[tuple[str, str], tuple[str, float, bool]] = {}   # (book, symbol) -> (tid, created, retest)
        self._groups: OrderedDict[tuple, list] = OrderedDict()   # (ts, trigger) -> skip Decisions
        self._seen: OrderedDict[tuple, float] = OrderedDict()    # (trigger, verdicts) -> last listed at
        self._hours: dict[int, Counter] = {}                      # hour start -> Counter[(book, code)]
        self._repeats: Counter = Counter()                        # hour start -> setups not listed again
        self.dropped_groups = 0
        self._snapped: tuple | None = None                        # the last (time, symbol) looked at
        self.last: dict[str, Note] = {}                           # position id -> its latest entry/exit note

    # ------------------------------------------------------------------------------- feeding

    def vcfg(self, book: str) -> dict:
        return self._vcfg.get(book) or {"name": book}

    def on_entry(self, entry: tuple) -> Note | None:
        """One Report entry (book, symbol, kind, object). Returns the Note of an opened position or a close
        (for the trade alert), else None. Decisions and skips come out through `emit` at the next tick."""
        book, symbol, kind, obj = entry
        if kind == "decision":
            self._decision(book, symbol, obj)
            return None
        if kind == "opened":
            return self._opened(book, symbol, obj)
        if kind == "closed":
            return self._closed(book, symbol, obj)
        return None

    def track(self) -> None:
        """Remember every open position the books hold (a restart restores new objects)."""
        for b in self.books:
            for pos in list(getattr(getattr(b, "broker", None), "positions", {}).values()):
                pid = getattr(pos, "id", None)
                if pid:
                    self._open[pid] = pos

    def tick(self, now: float) -> None:
        """Emit the buffered skip lines, and the roll-up of every hour that ended by `now`; note the books'
        waiting entries and open positions as they stand (so an order's end and a restored position's exit
        are known later), and forget positions that no book holds any more."""
        self._flush_groups()
        self._snapped = None
        if self._waiting or any(getattr(b, "pending", None) for b in self.books):
            for symbol in self.pcfg.get("symbols") or ():
                self._snapshot(symbol)
        if self.books and (self._open or any(getattr(getattr(b, "broker", None), "positions", None)
                                             for b in self.books)):
            held = {getattr(p, "id", None) for b in self.books
                    for p in getattr(getattr(b, "broker", None), "positions", {}).values()}
            for pid in [k for k in self._open if k not in held]:
                self._open.pop(pid, None)
                self._info.pop(pid, None)
                self._pieces.pop(pid, None)
                self.last.pop(pid, None)
            self.track()
        hour = int(now // 3600 * 3600)
        for start in sorted(h for h in self._hours if h < hour):
            self._emit_rollup(start)

    def finish(self) -> None:
        """Everything still buffered, and the open hours' roll-ups (a backtest's end, a shutdown)."""
        self._flush_groups()
        for start in sorted(self._hours):
            self._emit_rollup(start)

    # ------------------------------------------------------------------------------- internals

    def _snapshot(self, symbol: str, ts: float | None = None) -> None:
        """Note each book's waiting entry for `symbol`. Decisions of one moment for one symbol come out of
        one batch, during which no waiting order changes, so one look per (time, symbol) is enough."""
        if ts is not None:
            if self._snapped == (ts, symbol):
                return
            self._snapped = (ts, symbol)
        for b in self.books:
            po = getattr(b, "pending", {}).get(symbol)
            key = (b.name, symbol)
            if po is not None and getattr(po, "kind", "") == "entry" and getattr(po, "setup", None) is not None:
                self._waiting[key] = (po.setup.trigger_id, float(po.created_at), po.limit is not None)
            else:
                self._waiting.pop(key, None)

    def _decision(self, book: str, symbol: str, d) -> None:
        key = (book, symbol)
        waited = self._waiting.get(key)
        if d.action == "enter":
            self._enter[key] = (d, waited)
            self._snapped = None
            self._snapshot(symbol)
            return
        hour = int(float(d.ts) // 3600 * 3600)
        self._hours.setdefault(hour, Counter())[(book, d.code)] += 1
        ends = d.code in ORDER_END_CODES or (waited is not None and d.trigger_id and waited[0] == d.trigger_id
                                             and float(d.ts) >= waited[1])
        if ends and d.code != "replayed":
            self.emit(explain_order_end(d, self.tz, created_at=waited[1] if waited else None,
                                        retest=waited[2] if waited else None))
        elif d.code not in QUIET_CODES:
            gkey = (float(d.ts), d.trigger_id or f"{symbol}:{d.side}:{d.kind}")
            if gkey not in self._groups and len(self._groups) >= MAX_GROUPS:
                self.dropped_groups += 1
            else:
                self._groups.setdefault(gkey, []).append(d)
        self._snapshot(symbol, float(d.ts))

    def _flush_groups(self) -> None:
        while self._groups:
            (ts, trigger), ds = self._groups.popitem(last=False)
            verdicts = tuple(sorted((d.variant, d.code) for d in ds))
            seen_key = (trigger, verdicts)
            last = self._seen.get(seen_key)
            if last is not None and 0 <= ts - last < REPEAT_S:
                self._repeats[int(ts // 3600 * 3600)] += 1
                continue
            self._seen[seen_key] = ts
            self._seen.move_to_end(seen_key)
            while len(self._seen) > MAX_SEEN:
                self._seen.popitem(last=False)
            queued = sorted(b for (b, sym), w in self._waiting.items() if w[0] == trigger and sym == ds[0].symbol)
            self.emit(explain_skips(ds, self.tz, queued))

    def _emit_rollup(self, start: int) -> None:
        counts = self._hours.pop(start, None)
        repeats = self._repeats.pop(start, 0)
        if counts:
            self.emit(explain_rollup(start, start + 3600, counts, self.tz, repeats))

    def _opened(self, book: str, symbol: str, pos) -> Note | None:
        pid = getattr(pos, "id", "")
        self._open[pid] = pos
        found = self._enter.pop((book, symbol), None)
        if found is None:
            return None
        d, waited = found
        waited_s = float(pos.opened_at) - waited[1] if waited else None
        note, info = explain_entry(d, pos, self.vcfg(book), self.pcfg, waited_s=waited_s,
                                   retest=waited[2] if waited else None)
        self._info[pid] = info
        self.last[pid] = note
        self.emit(note)
        return note

    def _closed(self, book: str, symbol: str, piece) -> Note | None:
        pid = getattr(piece, "id", "")
        pos = self._open.get(pid)
        if pos is None:
            self.track()
            pos = self._open.get(pid)
        if getattr(piece, "partial", False):
            self._pieces.setdefault(pid, []).append(piece)
            note = explain_partial(piece, pos, self.vcfg(book), self.pcfg)
            self.emit(note)
            return note
        row = self._combined(book, piece)
        note = explain_exit(row, pos, self.vcfg(book), self.pcfg, self._info.pop(pid, None))
        self._open.pop(pid, None)
        self._pieces.pop(pid, None)
        self.last.pop(pid, None)
        self.emit(note)
        return note

    def _combined(self, book: str, piece):
        """The finished position's combined row (piece 0) from the book, else the last piece."""
        for b in self.books:
            if b.name != book:
                continue
            try:
                for row in reversed(b.broker.recent_positions(5)):
                    if row.id == piece.id:
                        return row
            except Exception:
                pass
        return piece


# --------------------------------------------------------------------------------------------- #
# writers

def _header(day: str, tz: str | None) -> str:
    return (f"# Perps paper journal · {day} ({tz or 'UTC'})\n\nPaper only: nothing here is a real order. Newest at "
            f"the bottom. Every entry says why it was taken and how it was sized, every exit why it closed and "
            f"what it teaches, and skipped setups say why not. {GLOSS_R}\n\n")


def _json_line(note: Note) -> str:
    """One JSONL row: the note's data with its type; a row that cannot be written as strict JSON (a value
    that is not finite slipped in) falls back to its type, time and short text."""
    try:
        return json.dumps(dict(note.data, type=note.kind), ensure_ascii=False, allow_nan=False, default=str) + "\n"
    except (TypeError, ValueError):
        return json.dumps({"type": note.kind, "ts": note.ts, "book": note.book, "symbol": note.symbol,
                           "short": note.short}, ensure_ascii=False, default=str) + "\n"


class JournalWriter:
    """Day files under `folder`: YYYY-MM-DD.md and YYYY-MM-DD.jsonl in the desk's time zone (6.22)."""

    def __init__(self, folder: Path | str, tz: str | None, *, keep_days: int = KEEP_DAYS,
                 max_bytes: int = MAX_DAY_BYTES, hard_bytes: int | None = None) -> None:
        self.folder = Path(folder)
        self.tz = tz
        self.keep_days = max(1, int(keep_days))
        self.max_bytes = int(max_bytes)
        self.hard_bytes = int(hard_bytes) if hard_bytes is not None else int(max_bytes * 1.5)
        self._buffer: list[Note] = []
        self.dropped = 0
        self._sizes: dict[str, int] = {}
        self._capped: set[str] = set()
        self._pruned_day: str | None = None
        self._failed_logged = False

    def add(self, note: Note) -> None:
        if len(self._buffer) >= MAX_BUFFER:
            self.dropped += 1
            return
        self._buffer.append(note)

    def flush(self, now: float | None = None) -> int:
        """Append the buffered notes to their day files; prune once a day. Returns the notes written. A write
        error is logged once and the notes are dropped (never raised: the journal only reads)."""
        notes, self._buffer = self._buffer, []
        written = 0
        if notes:
            by_day: dict[str, list[Note]] = {}
            for note in notes:
                try:
                    by_day.setdefault(day_file(note.ts, self.tz), []).append(note)
                except (OverflowError, OSError, ValueError):
                    self.dropped += 1
            try:
                self.folder.mkdir(parents=True, exist_ok=True)
                for day, rows in by_day.items():
                    written += self._write_day(day, rows)
                self._failed_logged = False
            except OSError as exc:
                self.dropped += len(notes) - written
                if not self._failed_logged:
                    log.warning("perps journal: could not write under %s (%s)", self.folder, type(exc).__name__)
                    self._failed_logged = True
        today = None
        try:
            if now is not None:
                today = day_file(now, self.tz)
            elif notes:
                today = day_file(notes[-1].ts, self.tz)
        except (OverflowError, OSError, ValueError):
            today = None
        if today is not None and today != self._pruned_day:
            self._pruned_day = today
            self.prune(today)
        return written

    def _write_day(self, day: str, rows: list[Note]) -> int:
        md, js = self.folder / f"{day}.md", self.folder / f"{day}.jsonl"
        size = self._sizes.get(day)
        if size is None:
            size = md.stat().st_size if md.exists() else 0
        md_parts: list[str] = []
        js_parts: list[str] = []
        if size == 0:
            head = _header(day, self.tz)
            md_parts.append(head)
            size += len(head.encode("utf-8"))
        n = 0
        for note in rows:
            if size >= self.hard_bytes:
                self.dropped += 1
                continue
            if size >= self.max_bytes and note.kind in ("skips", "rollup", "order"):
                if day not in self._capped:
                    self._capped.add(day)
                    msg = (f"- The journal for {day} reached {self.max_bytes // (1024 * 1024)} MB: skip lines, "
                           f"waiting-order lines and roll-ups stop here for the day; entries and exits go on.\n")
                    md_parts.append(msg)
                    size += len(msg.encode("utf-8"))
                self.dropped += 1
                continue
            text = note.full if note.full.endswith("\n") else note.full + "\n"
            md_parts.append(text)
            js_parts.append(_json_line(note))
            size += len(text.encode("utf-8"))
            n += 1
        if md_parts:
            with md.open("a", encoding="utf-8") as fh:
                fh.write("".join(md_parts))
        if js_parts:
            with js.open("a", encoding="utf-8") as fh:
                fh.write("".join(js_parts))
        self._sizes[day] = size
        return n

    def prune(self, today: str) -> list[Path]:
        """Delete day files more than keep_days before `today` (the newest kept is today)."""
        try:
            cut = date.fromisoformat(today) - timedelta(days=self.keep_days)
        except ValueError:
            return []
        gone = []
        try:
            entries = list(self.folder.iterdir()) if self.folder.is_dir() else []
        except OSError:
            return []
        for p in entries:
            m = _DAY_NAME.match(p.name)
            if not m:
                continue
            try:
                if date.fromisoformat(m.group(1)) < cut:
                    p.unlink()
                    gone.append(p)
                    self._sizes.pop(m.group(1), None)
            except (ValueError, OSError):
                continue
        return gone


class StreamWriter:
    """A backtest's journal: every Note appended to one text stream as it comes (journal.md), so a long run
    never holds its lines in memory. Past `max_bytes` skip lines and roll-ups stop (one line says so); past
    `hard_bytes` nothing more is written."""

    def __init__(self, fh: TextIO, *, title: str = "", max_bytes: int = 64 * 1024 * 1024,
                 hard_bytes: int = 128 * 1024 * 1024) -> None:
        self.fh = fh
        self.size = 0
        self.max_bytes, self.hard_bytes = int(max_bytes), int(hard_bytes)
        self.capped = False
        self.dropped = 0
        head = (f"# {title or 'Perps backtest journal'} · paper only\n\nEvery entry says why it was taken and how it "
                f"was sized, every exit why it closed and what it teaches, and skipped setups say why not, with an "
                f"hourly roll-up of the skip counts. {GLOSS_R}\n\n")
        self._write(head)

    def _write(self, text: str) -> None:
        self.fh.write(text)
        self.size += len(text.encode("utf-8"))

    def add(self, note: Note) -> None:
        if self.size >= self.hard_bytes:
            self.dropped += 1
            return
        if self.size >= self.max_bytes and note.kind in ("skips", "rollup", "order"):
            if not self.capped:
                self.capped = True
                self._write(f"- The journal reached {self.max_bytes // (1024 * 1024)} MB: skip lines, waiting-order "
                            f"lines and roll-ups stop here; entries and exits go on.\n")
            self.dropped += 1
            return
        self._write(note.full if note.full.endswith("\n") else note.full + "\n")


# --------------------------------------------------------------------------------------------- #
# reading back

def read_journal(folder: Path | str, now: float, tz: str | None, days: float = 1.0,
                 book: str | None = None) -> list[str]:
    """The explained journal of the last `days` days (today counts as one), oldest first. With `book`, only
    that book's entries, exits, partials and waiting-order lines, plus the skip lines and roll-ups that name
    it."""
    folder = Path(folder)
    today = date.fromisoformat(day_file(now, tz))
    n = max(1, int(-(-float(days) // 1)))
    out: list[str] = []
    for i in range(n - 1, -1, -1):
        p = folder / f"{(today - timedelta(days=i)).isoformat()}.md"
        if not p.is_file():
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        if book is None:
            out.extend(text.rstrip("\n").split("\n"))
            continue
        out.extend(_only_book(text, book))
    return out


def _only_book(text: str, book: str) -> list[str]:
    """Keep the day header, the blocks (### ...) of this book and the one-line items that name it."""
    out: list[str] = []
    keep_block = False
    tag = f" · {book} · "
    for line in text.rstrip("\n").split("\n"):
        if line.startswith("# "):
            out.append(line)
            keep_block = False
        elif line.startswith("### "):
            keep_block = tag in line or line.endswith(f" · {book}")
            if keep_block:
                out.append(line)
        elif _ITEM.match(line) and keep_block:
            keep_block = False
            if tag in line or f"[{book}" in line or f", {book}" in line or f" {book}: " in line \
                    or f"queued an entry: {book}" in line:
                out.append(line)
        elif line.startswith("- ") and not keep_block:
            if tag in line or f"[{book}" in line or f", {book}" in line or f" {book}: " in line \
                    or f"queued an entry: {book}" in line:
                out.append(line)
        elif keep_block:
            out.append(line)
    return out
