"""Economic calendar for the perps paper desk (docs/PERPS_SPEC.md 6.5).

Which high-impact US release comes next, and whether `now` sits inside its blackout window. Pure apart
from load_calendar's one file read: no clock, no network, no randomness and no memory of earlier calls,
so the live engine and the backtester get the same answer from the same inputs.

Where the events come from, in this order (EventCalendar.state):
  1. `live` is a list (NewsMonitor.upcoming(now), 6.15): the fresh Forex Factory calendar, source
     "forexfactory". An empty list means fresh with nothing in range: no blackout, every next_* None.
     A row that cannot be read (not a mapping, or no finite epoch "ts") is a release at an unknown time,
     so steps 2 and 3 apply as well, and the readable rows still count: the state blocks whenever either
     side does (unknown never helps). A real release covering `now` is described before a guessed fixed
     window, and with no blackout the soonest real release is named, so open positions still act on it.
  2. the static file (load_calendar, passed in as `static`) when it covers `now`: source "file".
  3. otherwise the fixed US data windows `events.fixed_windows_et` (weekdays only, wall-clock time in
     `tz` through zoneinfo, no holiday list): source "fixed_windows", kind None. Missing calendar data
     blocks the busiest minutes instead of trading through them (rule 2).

Windows. An event at ts with (before, after) minutes from `events.windows_min` blocks the closed interval
[ts - before, ts + after]: the first and the last second both count as inside, so a boundary gets the
conservative answer. The state describes one window: the one covering `now` that started first, else the
next one to start. A tie on the start goes to the window that ends later, then to the order of
models.EVENT_KINDS (FOMC first, other last), then to the title. Inside a window `blackout` is True,
`next_ts` is that window's start (already past) and `minutes_to_next` is 0.0. Every event the calendar is
given is a window: NewsMonitor already keeps only high-impact USD rows, and the file lists only releases.

When the file covers `now`. Consecutive releases (by New York date, `tz`) at most 35 days apart form one
stretch, which runs from 00:00 on its first release day to 24:00 on its last, widened to its first
window's start and its last window's end where those cross midnight; both ends are inclusive. US
releases come at least monthly, so a longer silence means the file is missing data there, not that
nothing happens: a typo'd year or a skipped month falls back to the fixed windows instead of reading as
weeks without releases. A file state names a next window only inside the stretch that covers `now`.

Only a real calendar moves positions: features.exit_inputs and the Book read minutes and kind only when
the source is in REAL_SOURCES; fixed windows block new entries and nothing else (6.5, 6.6).
"""
from __future__ import annotations

import bisect
import csv
import logging
import math
import re
import unicodedata
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple
from zoneinfo import ZoneInfo

from ctmc.perps.models import EVENT_KINDS

log = logging.getLogger(__name__)

# The sources whose events are real releases. Only these may move an open position (event policy,
# event slippage, the flat_events book); a guessed fixed window blocks entries only (spec 6.5).
REAL_SOURCES: frozenset[str] = frozenset({"forexfactory", "file"})

_MAX_TITLE = 200           # characters kept from a title: untrusted text that ends up in Telegram
_MAX_ROWS = 20_000         # rows read from the file or accepted in one live list (bounded work)
_MAX_GAP_DAYS = 35         # a longer silence between two file releases is missing data
_DAY_CACHE = 64            # local days whose fixed windows are kept
_TS_LO = datetime(2000, 1, 1, tzinfo=timezone.utc).timestamp()     # file rows outside 2000-2100 are typos
_TS_HI = datetime(2101, 1, 1, tzinfo=timezone.utc).timestamp()
_RANK = {kind: i for i, kind in enumerate(EVENT_KINDS)}
_KIND_BY_LOWER = {kind.lower(): kind for kind in EVENT_KINDS}

# Title words per kind, checked in EVENT_KINDS order, whole words, any case (spec 6.5). A title that
# names the FOMC gets its window (minutes, projections): the conservative reading.
_KIND_WORDS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("FOMC", re.compile(r"\b(?:fomc|fed(?:eral)?\s+funds|rate\s+decision|statement|press\s+conference)\b", re.I)),
    ("CPI", re.compile(r"\b(?:cpi|consumer\s+price\s+index)\b", re.I)),
    ("NFP", re.compile(r"\b(?:nfp|non[\s-]?farm\s+(?:payrolls?|employment)|employment\s+situation)\b", re.I)),
    ("PCE", re.compile(r"\b(?:pce|personal\s+consumption\s+expenditures?)\b", re.I)),
    ("PPI", re.compile(r"\b(?:ppi|producer\s+price\s+index)\b", re.I)),
)
_ADP = re.compile(r"\badp\b", re.I)          # ADP's private payroll count is not the BLS release
_ISO_START = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")
_HHMM = re.compile(r"(\d{2}):(\d{2})")


class _Window(NamedTuple):
    start: float            # epoch seconds: the window opens (ts - before)
    end: float              # epoch seconds: the window closes (ts + after), inclusive
    kind: str | None        # an EVENT_KINDS code; None for a fixed window
    title: str
    ts: float               # the release time (a fixed window: its start)


def _order(w: _Window) -> tuple:
    """Earliest start first; on a tie the later end, then the EVENT_KINDS order, then the title."""
    return (w.start, -w.end, _RANK.get(w.kind, len(_RANK)), w.title, w.ts)


def _clean(value, limit: int = _MAX_TITLE) -> str:
    """Untrusted text made safe to keep and show: a str, control and invisible format characters
    turned into spaces (so they still separate words), runs of spaces collapsed, at most `limit`
    characters. It stays plain text: never parsed as markup or instructions."""
    if not isinstance(value, str):
        return ""
    out = []
    for ch in value[:limit * 10]:
        cat = unicodedata.category(ch)
        out.append(" " if cat[0] == "C" or cat in ("Zl", "Zp") else ch)
    return " ".join("".join(out).split())[:limit].rstrip()


def _epoch(value) -> float | None:
    """A finite float from a number (bools are not numbers here), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        out = float(value)
    except OverflowError:
        return None
    return out if math.isfinite(out) else None


def _known_kind(value) -> str | None:
    """The EVENT_KINDS code a kind field names (any case, outer spaces ignored), else None."""
    if not isinstance(value, str):
        return None
    return _KIND_BY_LOWER.get(value.strip().lower())


def _untitled(kind: str) -> str:
    return "unnamed release" if kind == "other" else f"{kind} release"


def classify(title: str) -> str:
    """The models.EVENT_KINDS code for a release title: case-insensitive whole words, "other" when
    nothing matches or the title is not text. It reads the cleaned title, so a control character
    between two words still separates them."""
    text = _clean(title)
    if not text:
        return "other"
    for kind, words in _KIND_WORDS:
        if words.search(text) and not (kind == "NFP" and _ADP.search(text)):
            return kind
    return "other"


def _iso_utc(text) -> float | None:
    """Epoch seconds from an ISO 8601 date and time; no offset means UTC (the column is ts_utc).
    None for anything else, for a date without a time, and for a year outside 2000-2100."""
    if not isinstance(text, str):
        return None
    text = text.strip()
    if len(text) > 40 or not _ISO_START.match(text):
        return None
    if text[-1] in "zZ":
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        if not 1999 <= moment.year <= 2101:
            return None
        ts = moment.timestamp()
    except (ValueError, OverflowError, OSError):
        return None
    return ts if _TS_LO <= ts < _TS_HI else None


def _cell(row: list[str], index: int | None) -> str:
    return row[index] if index is not None and index < len(row) else ""


def load_calendar(path: Path) -> list[dict]:
    """The static release calendar as [{"ts", "kind", "title"}] in time order; [] when the file is missing.

    Columns ts_utc, kind, title (header names in any case). Malformed rows are skipped and counted in a
    warning. A kind outside models.EVENT_KINDS (any case) is replaced by the title's classification, and
    titles are cleaned like any untrusted text. A file that cannot be read at all is not used (a warning
    and []), so the fixed windows apply instead of half a calendar."""
    if path is None:
        return []
    path = Path(path)
    try:
        with path.open(encoding="utf-8-sig", errors="replace", newline="") as fh:
            return _parse_calendar(csv.reader(fh), path.name)
    except FileNotFoundError:
        return []
    except (OSError, ValueError, csv.Error) as exc:
        log.warning("events file %s could not be read (%s); no file events are used", path.name,
                    type(exc).__name__)
        return []


def _parse_calendar(reader, name: str) -> list[dict]:
    header = next(reader, None)
    if header is None:
        return []
    names = [_clean(cell).lower() for cell in header]
    if "ts_utc" not in names:
        log.warning("events file %s has no ts_utc column; no file events are used", name)
        return []
    i_ts = names.index("ts_utc")
    i_kind = names.index("kind") if "kind" in names else None
    i_title = names.index("title") if "title" in names else None
    rows: set[tuple[float, str, str]] = set()
    malformed = read = 0
    for row in reader:
        if not any(cell.strip() for cell in row):
            continue
        if read >= _MAX_ROWS:
            log.warning("events file %s: only the first %d rows were read", name, _MAX_ROWS)
            break
        read += 1
        ts = _iso_utc(_cell(row, i_ts))
        if ts is None:
            malformed += 1
            continue
        title = _clean(_cell(row, i_title))
        rows.add((ts, _known_kind(_cell(row, i_kind)) or classify(title), title))
    if malformed:
        log.warning("events file %s: skipped %d malformed row(s)", name, malformed)
    return [{"ts": ts, "kind": kind, "title": title}
            for ts, kind, title in sorted(rows, key=lambda r: (r[0], _RANK[r[1]], r[2]))]


def _read_windows(windows_min) -> dict[str, tuple[float, float]]:
    """(before, after) minutes per kind, read once. config.validate has checked them; this stops a
    hand-built section from failing quietly in the middle of a run."""
    if not isinstance(windows_min, Mapping):
        raise ValueError("perps setting events.windows_min must map every event kind to [before, after] minutes")
    out = {}
    for kind in EVENT_KINDS:
        try:
            before, after = (float(m) for m in windows_min[kind])
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"perps setting events.windows_min.{kind} must be [before, after] minutes") from None
        if not (math.isfinite(before) and math.isfinite(after) and before >= 0 and after >= 0):
            raise ValueError(f"perps setting events.windows_min.{kind} must be finite minutes >= 0")
        out[kind] = (before, after)
    return out


def _minute_of_day(text, end: bool) -> int | None:
    match = _HHMM.fullmatch(text) if isinstance(text, str) else None
    if match is None:
        return None
    hours, minutes = int(match.group(1)), int(match.group(2))
    total = hours * 60 + minutes
    return total if minutes <= 59 and total <= (1440 if end else 1439) else None


def _read_fixed(windows, place: str) -> tuple[tuple[int, int, str], ...]:
    """(start minute, end minute, title) per fixed window. config.validate refuses an impossible or
    reversed time too; this second check covers a section built without it, so such a window is
    refused here rather than silently never blocking."""
    out = []
    for window in windows or ():
        pair = list(window) if isinstance(window, (list, tuple)) and len(window) == 2 else None
        start = _minute_of_day(pair[0], end=False) if pair else None
        end = _minute_of_day(pair[1], end=True) if pair else None
        if start is None or end is None or end <= start:
            raise ValueError(f"perps setting events.fixed_windows_et has an impossible window {window!r}: "
                             f"want [\"HH:MM\", \"HH:MM\"] between 00:00 and 24:00, the start before the end")
        out.append((start, end, f"US data window {pair[0]}-{pair[1]} {place} time (no calendar)"))
    return tuple(sorted(out, key=lambda w: (w[0], -w[1], w[2])))


def _state(blackout: bool, w: _Window | None, now: float, source: str) -> dict:
    if w is None:
        return {"blackout": blackout, "next_title": None, "next_ts": None, "minutes_to_next": None,
                "kind": None, "source": source}
    return {"blackout": blackout, "next_title": w.title, "next_ts": float(w.start),
            "minutes_to_next": 0.0 if blackout else (w.start - now) / 60.0, "kind": w.kind, "source": source}


class EventCalendar:
    """The event state for one moment, from the live calendar, the static file or the fixed windows
    (module doc). `ecfg` is pcfg["events"]; `static` is load_calendar's rows."""

    def __init__(self, ecfg: dict, tz: str = "America/New_York", static: list[dict] | None = None) -> None:
        try:
            self._tz = ZoneInfo(tz)
        except Exception as exc:                  # unknown key, bad type or missing tz data
            raise ValueError(f"the event calendar needs a known time zone, got {tz!r}") from exc
        self._windows = _read_windows(ecfg.get("windows_min"))
        self._widest = (max(b for b, _ in self._windows.values()), max(a for _, a in self._windows.values()))
        self._longest_s = max((b + a) * 60.0 for b, a in self._windows.values())
        place = str(tz).rsplit("/", 1)[-1].replace("_", " ")
        self._fixed = _read_fixed(ecfg.get("fixed_windows_et"), place)
        self._days: dict[date, tuple[_Window, ...]] = {}
        rows = set()
        for row in static or ():
            w = self._event(row)
            if w is not None and _TS_LO <= w.ts < _TS_HI:
                rows.add(w)
        self._static = sorted(rows, key=_order)
        self._static_starts = [w.start for w in self._static]
        self._stretches = self._stretch(self._static)
        self._stretch_starts = [start for start, _ in self._stretches]

    def window(self, kind: str) -> tuple[float, float]:
        """(before, after) minutes for a kind (any case). An unknown kind gets the widest before and the
        widest after of any kind: unknown never shortens a blackout (rule 2)."""
        known = _known_kind(kind)
        return self._windows[known] if known else self._widest

    def state(self, now: float, live: list[dict] | None) -> dict:
        """Snapshot.events: {"blackout", "next_title", "next_ts", "minutes_to_next", "kind", "source"},
        always every key (never {}). `live` is NewsMonitor.upcoming(now): a list when the Forex Factory
        calendar is fresh, None when it is unknown."""
        t = _epoch(now)
        if t is None:
            raise ValueError(f"EventCalendar.state needs a finite epoch time, got {now!r}")
        read = self._live(live)
        if read is None:
            return self._fallback(t)
        events, complete = read
        real = self._describe(t, events, [w.start for w in events], None, "forexfactory")
        return real if complete else self._merge(real, self._fallback(t))

    def _fallback(self, now: float) -> dict:
        """The state without a usable live calendar: the static file where it covers `now`, else the
        fixed windows."""
        horizon = self._covered_until(now)
        if horizon is not None:
            return self._describe(now, self._static, self._static_starts, horizon, "file")
        return self._fixed_state(now)

    @staticmethod
    def _merge(real: dict, fallback: dict) -> dict:
        """A live list with an unreadable row: its readable releases and the fallback both apply, so the
        blackout is never shorter than either side alone. A real window covering `now` wins over a guessed
        one (only real releases move positions); the earliest start wins among real windows, the live one
        on a tie. With no blackout the soonest real release is named, else the fallback's next window."""
        known = [real] + ([fallback] if fallback["source"] in REAL_SOURCES else [])
        inside = [s for s in known if s["blackout"]]
        if inside:
            return min(inside, key=lambda s: s["next_ts"])
        if fallback["blackout"]:
            return fallback
        ahead = [s for s in known if s["next_ts"] is not None]
        return min(ahead, key=lambda s: s["next_ts"]) if ahead else fallback

    # --- real calendars ----------------------------------------------------------------------------

    def _event(self, row) -> _Window | None:
        """A calendar row as its window, or None when it has no finite epoch "ts". A known kind (any
        case) is kept, else the title is classified; the title is cleaned."""
        if not isinstance(row, Mapping):
            return None
        ts = _epoch(row.get("ts"))
        if ts is None:
            return None
        title = _clean(row.get("title"))
        kind = _known_kind(row.get("kind")) or classify(title)
        before, after = self._windows[kind]
        return _Window(ts - before * 60.0, ts + after * 60.0, kind, title or _untitled(kind), ts)

    def _live(self, live) -> tuple[list[_Window], bool] | None:
        """(the readable live rows as windows in state order, True when every row could be read), or
        None when the live calendar is unknown: not a list, or absurdly long."""
        if not isinstance(live, (list, tuple)) or len(live) > _MAX_ROWS:
            return None
        out = []
        complete = True
        for row in live:
            w = self._event(row)
            if w is None:
                complete = False
            else:
                out.append(w)
        out.sort(key=_order)
        return out, complete

    def _describe(self, now: float, windows: list[_Window], starts: list[float], horizon: float | None,
                  source: str) -> dict:
        """The window covering `now` that started first, else the next to start (before `horizon`).
        `windows` are in _order, so the first match is also the tie winner."""
        lo = bisect.bisect_left(starts, now - self._longest_s - 1.0)     # no window is longer than that
        hi = bisect.bisect_right(starts, now)
        for i in range(lo, hi):
            if windows[i].end >= now:
                return _state(True, windows[i], now, source)
        if hi < len(windows) and (horizon is None or windows[hi].start <= horizon):
            return _state(False, windows[hi], now, source)
        return _state(False, None, now, source)

    # --- file coverage -----------------------------------------------------------------------------

    def _day(self, ts: float) -> date:
        return datetime.fromtimestamp(ts, self._tz).date()

    def _midnight(self, day: date) -> float:
        return datetime(day.year, day.month, day.day, tzinfo=self._tz).timestamp()

    def _stretch(self, windows: list[_Window]) -> list[tuple[float, float]]:
        """The (start, end) spans the file covers (module doc), in time order, never overlapping."""
        out: list[tuple[float, float]] = []
        first = last = None
        lo = hi = 0.0
        for w in sorted(windows, key=lambda w: (w.ts, _order(w))):
            day = self._day(w.ts)
            if last is not None and (day - last).days <= _MAX_GAP_DAYS:
                last, lo, hi = day, min(lo, w.start), max(hi, w.end)
                continue
            if last is not None:
                out.append((min(self._midnight(first), lo), max(self._midnight(last + timedelta(days=1)), hi)))
            first = last = day
            lo, hi = w.start, w.end
        if last is not None:
            out.append((min(self._midnight(first), lo), max(self._midnight(last + timedelta(days=1)), hi)))
        return out

    def _covered_until(self, now: float) -> float | None:
        """The end of the file stretch that covers `now`, or None when the file does not cover it."""
        i = bisect.bisect_right(self._stretch_starts, now) - 1
        if i >= 0 and now <= self._stretches[i][1]:
            return self._stretches[i][1]
        return None

    # --- fixed windows -----------------------------------------------------------------------------

    def _fixed_day(self, day: date) -> tuple[_Window, ...]:
        """One local day's fixed windows as epoch windows (none on Saturday and Sunday), cached."""
        cached = self._days.get(day)
        if cached is not None:
            return cached
        out: tuple[_Window, ...] = ()
        if self._fixed and day.weekday() < 5:
            midnight = datetime(day.year, day.month, day.day, tzinfo=self._tz)
            found = []
            for start_min, end_min, title in self._fixed:
                start = (midnight + timedelta(minutes=start_min)).timestamp()       # wall-clock minutes
                end = max(start, (midnight + timedelta(minutes=end_min)).timestamp())
                found.append(_Window(start, end, None, title, start))
            out = tuple(sorted(found, key=_order))
        if len(self._days) >= _DAY_CACHE:
            self._days.clear()
        self._days[day] = out
        return out

    def _fixed_state(self, now: float) -> dict:
        """The fixed window covering `now`, else the next one; the day before is checked too, for a
        window that ends at 24:00."""
        try:                                      # dates near year 9999 overflow: a plain ValueError
            today = datetime.fromtimestamp(now, self._tz).date()
            for offset in range(-1, 8):
                for w in self._fixed_day(today + timedelta(days=offset)):
                    if w.start > now:
                        return _state(False, w, now, "fixed_windows")
                    if w.end >= now:
                        return _state(True, w, now, "fixed_windows")
        except (OverflowError, ValueError, OSError) as exc:
            raise ValueError(f"EventCalendar.state cannot place {now!r} on a calendar") from exc
        return _state(False, None, now, "fixed_windows")
