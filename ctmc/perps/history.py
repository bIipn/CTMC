"""History from data.binance.vision (USD-M futures): file lists, a checksum-verified downloader
and readers for the zipped CSVs, one of them streaming.

The backtester replays these files through the live strategy code, so the readers are strict
about what they let through: a malformed row is skipped and counted, never guessed at, and a
missing taker-buy volume stays None (unknown), never 0. Only `download()` touches the network
(spec rule 6); a downloaded file is untrusted until its sha256 matches the published .CHECKSUM.

Layout on the site, mirrored under `dest`:
  monthly/klines/BTCUSDT/1m/BTCUSDT-1m-2025-01.zip              whole calendar months
  daily/klines/BTCUSDT/1m/BTCUSDT-1m-2025-01-15.zip             the days left over
  daily/metrics/BTCUSDT/BTCUSDT-metrics-2025-01-15.zip          5-minute open interest
  monthly/fundingRate/BTCUSDT/BTCUSDT-fundingRate-2025-01.zip   funding settlements
  daily/premiumIndexKlines/BTCUSDT/1m/BTCUSDT-1m-2025-01-15.zip the premium funding is made from
Each zip has a sibling "<url>.CHECKSUM" holding "<sha256 hex>  <file name>". `backtest_files()`
lists everything one backtest reads (spec 6.16, 6.18); it guesses no listing dates, so files from
before a symbol was listed answer 404 and come back in `download()`'s `.missing`.

Work already done is skipped this way: a file that passed its checksum gets a marker
"<file>.sha256ok" holding that sha256. A later run re-hashes the file against its marker, with
no network, so a file truncated or changed since is caught and fetched again. A file that is
there without a marker is checked against the published checksum before anything is downloaded.

No look-ahead (spec rule 4): klines are keyed by their open time like every Bar, funding by its
settlement time, and open interest by the time it became known (`read_metrics`, one period after
the row's stamp). `iter_klines()` streams a year of 1m bars holding one file at a time (rule 8).
"""
from __future__ import annotations

import asyncio
import calendar
import csv
import hashlib
import io
import logging
import math
import os
import re
import tempfile
import zipfile
import zlib
from datetime import date, datetime, timedelta, timezone
from operator import attrgetter, itemgetter
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Iterator

import httpx

from ctmc.perps.models import BINANCE_SYMBOL, Bar, canonical_symbol

try:
    import lzma
except ImportError:                     # a Python built without lzma: zipfile then refuses LZMA members itself
    lzma = None

log = logging.getLogger(__name__)

# CTMC_HISTORY_BASE names another address that serves the same files, for a network that blocks the site
# itself. The site's own storage address is one:
#   https://s3-ap-northeast-1.amazonaws.com/data.binance.vision/data/futures/um
BASE = (os.environ.get("CTMC_HISTORY_BASE") or "https://data.binance.vision/data/futures/um").rstrip("/")
MAX_CONCURRENT = 4                    # requests in flight at once: the site is a free public mirror
MAX_FILE_BYTES = 256 * 1024 * 1024    # no published zip comes near this; a bigger answer is refused
MAX_CHECKSUM_BYTES = 4096             # a .CHECKSUM is one short line
MAX_CSV_BYTES = 1024 * 1024 * 1024    # one CSV inside a zip, uncompressed (a month of 1m klines is ~6 MB)
MAX_LINE = 4096                       # characters in one CSV line (a kline row is ~130); longer is malformed
MARKER_SUFFIX = ".sha256ok"
MIN_TS, MAX_TS = 1_230_768_000, 4_102_444_800     # 2009-01-01 .. 2100-01-01: times outside are not real
INTERVALS = ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d", "3d", "1w", "1mo")
_OPENS_EARLY = frozenset({"3d", "1w", "1mo"})     # bars longer than a day: one may open before its file's period
SRC = "binance"                      # the venue every kline read here carries (Bar.src, spec rule 5)

# A ticker the site has used for two coins. Its files hold both as one series, so a bar that opens before
# the time here (epoch seconds, UTC) is the first coin's and is never read as the second's history.
# PUMPUSDT was another token's until 13 June 2025, held bars without a trade until 9 July, and has been
# pump.fun's PUMP since 10 July 2025 (first trade 07:30 UTC): read whole, its daily file starts PUMP in
# April 2025 at twenty times its price.
REUSED_TICKER_SINCE = {"PUMPUSDT": 1_752_105_600}     # 2025-07-10 00:00 UTC

# A metrics row is stamped with its create_time, but its open interest is only known to have existed
# one 5-minute period later, so read_metrics returns create_time + METRICS_KNOWN_AFTER_S as the time
# the value became known and a backtest can never use it early (spec rule 4).
# VERIFY: compare a day of these files with /futures/data/openInterestHist (Binance REST). If that
# proves the stamp is the snapshot instant itself, this can become 0; until then the later time is
# the safe side.
METRICS_KNOWN_AFTER_S = 300

# What one backtest reads (spec 6.16 and 6.18). 10m is resampled from 5m, and 1w and 1M are built
# from 1d, so none of those is downloaded.
BACKTEST_SEED_TFS = ("5m", "15m", "30m", "1h", "4h")   # seeded from their own files over the warmup
BACKTEST_1M_LEAD_DAYS = 2             # 1m bars from two days before the start: the seam-to-start day, one spare
BACKTEST_1D_DAYS = 1700               # daily bars this far back: enough closes for the 1w and 1M trends

FETCHED, PRESENT, MISSING, FAILED = "fetched", "present", "missing", "failed"
_SYMBOL = re.compile(r"[A-Z0-9]{1,20}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
# The period in a file's name: "...-2025-01.zip" (a month) or "...-2025-01-15.zip" (a day).
_PERIOD = re.compile(r"-([0-9]{4})-([0-9]{2})(?:-([0-9]{2}))?\.(?:zip|csv)$", re.IGNORECASE)
# A kline file named as the site names it: "BTCUSDT-1m-2025-01-15.zip" -> ("BTCUSDT", "1m"). The
# interval keeps its case ("1m" is a minute; the site writes a month "1mo").
_KLINE_NAME = re.compile(r"([A-Za-z0-9_]+)-([0-9]+[a-z]+)-[0-9]{4}-[0-9]{2}(?:-[0-9]{2})?(?i:\.(?:zip|csv))")
# What reading a file can raise when the file itself is bad; such a file is skipped and counted.
# zipfile lets a broken deflate or LZMA stream through as zlib.error or LZMAError, and refuses an
# encrypted member or a compression method it does not know with RuntimeError (NotImplementedError
# is one), so one damaged zip must not end a whole read.
_READ_ERRORS = (OSError, zipfile.BadZipFile, zipfile.LargeZipFile, EOFError, ValueError, UnicodeError,
                zlib.error, RuntimeError) + ((lzma.LZMAError,) if lzma is not None else ())
_LOG_TEXT = 200                       # characters of untrusted text (an error naming a zip member) in one log line
_BAR_T = attrgetter("t")
_HINTS = {403: " (refused: the site may block this network or region)",
          429: " (too many requests: wait a few minutes and run the download again)",
          451: " (blocked in this region)"}


class HistoryError(RuntimeError):
    """A download problem worth stopping for (a file that is simply not published yet is not one)."""


class DownloadResult(list):
    """The paths now on disk (fetched or already present and verified), in request order, plus
    what is not: `missing` (not published, HTTP 404: not out yet, or from before the symbol was
    listed) and `failed` (checksum mismatch, deleted), both as relative paths."""

    def __init__(self, paths: Iterable[Path] = (), *, fetched=(), present=(), missing=(), failed=()):
        super().__init__(paths)
        self.fetched: list[Path] = list(fetched)
        self.present: list[Path] = list(present)
        self.missing: list[str] = list(missing)
        self.failed: list[str] = list(failed)


class ReadResult(list):
    """Rows read from files, sorted by time and one per time, plus counts of what was left out,
    so a report can say how complete its data was."""

    def __init__(self, rows: Iterable = (), *, files: int = 0, bad_files: int = 0, malformed: int = 0,
                 duplicates: int = 0):
        super().__init__(rows)
        self.files = files              # files read
        self.bad_files = bad_files      # files that could not be read at all (missing, not a zip, no CSV)
        self.malformed = malformed      # rows skipped as malformed
        self.duplicates = duplicates    # rows replaced by a later copy with the same time


# --- file lists -------------------------------------------------------------------------------

def pair(symbol: str) -> str:
    """"BTC" -> "BTCUSDT" (a name already ending in USDT is kept). Only letters and digits pass,
    because the name becomes part of a URL and of a file path; an unknown symbol (None) is refused,
    never turned into a name like "NONEUSDT"."""
    if not isinstance(symbol, str):
        raise ValueError(f"not a coin symbol: {symbol!r} (letters and digits only, like BTC)")
    canon = canonical_symbol(symbol)
    if canon is not None:
        return BINANCE_SYMBOL[canon]
    name = symbol.strip().upper()
    if not _SYMBOL.fullmatch(name):
        raise ValueError(f"not a coin symbol: {symbol!r} (letters and digits only, like BTC)")
    return name if name.endswith("USDT") and name != "USDT" else name + "USDT"


def kline_files(symbol: str, tf: str, start, end) -> list[tuple[str, str]]:
    """(url, relative path) for klines covering start..end, both days included: one monthly file
    per calendar month wholly inside the range, daily files for the days left over."""
    return _candle_files("klines", symbol, tf, start, end)


def premium_files(symbol: str, tf: str, start, end) -> list[tuple[str, str]]:
    """The same for the candles of the premium index: how far the perp stands above its spot index,
    as a share of it. Binance works its funding out of this."""
    return _candle_files("premiumIndexKlines", symbol, tf, start, end)


def _candle_files(kind: str, symbol: str, tf: str, start, end) -> list[tuple[str, str]]:
    p, interval = pair(symbol), _interval(tf)
    first, last = _span(start, end)
    out, d = [], first
    while True:
        month_end = _month_end(d)
        if d.day == 1 and month_end <= last:
            out.append(_file(f"monthly/{kind}/{p}/{interval}/{p}-{interval}-{d:%Y-%m}.zip"))
            covered = month_end
        else:
            out.append(_file(f"daily/{kind}/{p}/{interval}/{p}-{interval}-{d:%Y-%m-%d}.zip"))
            covered = d
        if covered >= last:                      # stop on the last day: the day after 9999-12-31 is no date
            return out
        d = covered + timedelta(days=1)


def metrics_files(symbol: str, start, end) -> list[tuple[str, str]]:
    """(url, relative path) for the daily metrics files (5-minute open interest), one per day."""
    p = pair(symbol)
    first, last = _span(start, end)
    return [_file(f"daily/metrics/{p}/{p}-metrics-{first + timedelta(days=i):%Y-%m-%d}.zip")
            for i in range((last - first).days + 1)]


def funding_files(symbol: str, start, end) -> list[tuple[str, str]]:
    """(url, relative path) for the monthly funding files of every month the range touches
    (funding is published by month only)."""
    p = pair(symbol)
    first, last = _span(start, end)
    out, d = [], first.replace(day=1)
    while True:
        out.append(_file(f"monthly/fundingRate/{p}/{p}-fundingRate-{d:%Y-%m}.zip"))
        month_end = _month_end(d)
        if month_end >= last:                    # stop in the last month: the day after 9999-12-31 is no date
            return out
        d = month_end + timedelta(days=1)


def backtest_files(symbol: str, start: date, end: date, warmup_days: int) -> list[tuple[str, str]]:
    """(url, relative path) for everything a backtest of start..end (UTC days, both included; an
    ISO string or a datetime works as for kline_files) reads, ready for download(), without
    duplicates and in this order (spec 6.16):

      1m klines                 [start - 2 days, end]     replayed; the days before start warm up
      5m 15m 30m 1h 4h klines   [start - warmup_days, start)   seeds, each from its own files
      1d klines                 [start - 1700 days, end]  seeds for 1d, and through it 1w and 1M
      metrics and funding       [start - warmup_days, end]

    Each window comes from kline_files, metrics_files or funding_files, so the choice between
    monthly and daily files is theirs. No listing date is guessed: files from before a symbol was
    listed answer 404, and download() reports them in `.missing` like files not published yet.
    warmup_days 0 means no 5m..4h seed files."""
    first, last = _span(start, end)
    warmup = _warmup_days(warmup_days)
    files: list[tuple[str, str]] = []
    files += kline_files(symbol, "1m", _days_before(first, BACKTEST_1M_LEAD_DAYS), last)
    if warmup:
        seed_first, seed_last = _days_before(first, warmup), _days_before(first, 1)
        for tf in BACKTEST_SEED_TFS:
            files += kline_files(symbol, tf, seed_first, seed_last)
    files += kline_files(symbol, "1d", _days_before(first, BACKTEST_1D_DAYS), last)
    inputs_first = _days_before(first, warmup)
    files += metrics_files(symbol, inputs_first, last)
    files += funding_files(symbol, inputs_first, last)
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for url, rel in files:                       # the first copy of a path keeps its place
        if rel not in seen:
            seen.add(rel)
            out.append((url, rel))
    return out


def _warmup_days(value) -> int:
    """A whole, non-negative number of days (60.0 or True is a mistake, not a setting)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"warmup_days must be a whole number of days, got {value!r}")
    if value < 0:
        raise ValueError(f"warmup_days cannot be negative, got {value}")
    return value


def _days_before(d: date, days: int) -> date:
    try:
        return d - timedelta(days=days)
    except OverflowError:
        raise ValueError(f"{days} days before {d} is not a date this code can name") from None


def _file(rel: str) -> tuple[str, str]:
    return f"{BASE}/{rel}", rel


def _interval(tf: str) -> str:
    name = "1mo" if tf == "1M" else str(tf)
    if name not in INTERVALS:
        hint = " (Binance publishes no 10m klines: download 1m and resample)" if name == "10m" else ""
        raise ValueError(f"no Binance klines for timeframe {tf!r}{hint}")
    return name


def _day(value) -> date:
    """A UTC date from a date, a datetime or an ISO string such as "2025-01-15". The site names
    files by UTC day, so an aware datetime is converted to UTC first (a Pacific evening is the next
    UTC day) and a naive one is taken as UTC already. Anything else (None, an epoch number) is
    refused rather than guessed at."""
    if isinstance(value, datetime):
        if value.tzinfo is not None and value.utcoffset() is not None:
            try:
                value = value.astimezone(timezone.utc)
            except OverflowError:                # 0001-01-01 01:00+05:00 is a UTC day before year 1
                raise ValueError(f"not a date: {value!r} (its UTC day is outside the years 1 to 9999)") from None
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            pass
    raise ValueError(f"not a date: {value!r} (use YYYY-MM-DD)")


def _span(start, end) -> tuple[date, date]:
    first, last = _day(start), _day(end)
    if first > last:
        raise ValueError(f"the start date {first} is after the end date {last}")
    return first, last


def _month_end(d: date) -> date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


# --- download ---------------------------------------------------------------------------------

async def download(files: Iterable[tuple[str, str]], dest: Path, http: httpx.AsyncClient,
                   verify: bool = True, may_be_missing: bool = False) -> DownloadResult:
    """Fetch (url, relative path) pairs into dest/<relative path>, at most MAX_CONCURRENT at once.

    Writes are atomic (a temporary file in the same folder, renamed when complete and verified).
    With verify, each file's sha256 must match its .CHECKSUM: a file that fails is deleted and
    listed in `.failed` (run the download again to retry it). A file not published (HTTP 404 for
    its checksum or for the file) is skipped, logged and listed in `.missing`: one not published
    yet, and every file from before the symbol was listed. With may_be_missing the caller expects
    some of those, and they are logged quietly. Any other HTTP answer or a network failure raises
    HistoryError; files finished before it stay. Returns a DownloadResult (a list of the paths it
    has, fetched or already present, in request order)."""
    dest = Path(dest)
    jobs: list[tuple[str, str, Path]] = []
    seen: set[str] = set()
    for url, rel in files:                       # check everything before the first request
        url, rel = str(url), str(rel)
        if not url.startswith("https://"):
            raise ValueError(f"refusing a download that is not https: {url!r}")
        target = _target(dest, rel)
        if rel not in seen:
            seen.add(rel)
            jobs.append((url, rel, target))

    missing_level = logging.DEBUG if may_be_missing else logging.WARNING
    status: dict[str, str] = {}
    pending = iter(jobs)                         # shared by the workers; each takes the next job when free

    async def worker() -> None:
        for url, rel, target in pending:
            status[rel] = await _one(http, url, rel, target, verify, missing_level)

    workers = [asyncio.create_task(worker()) for _ in range(min(MAX_CONCURRENT, len(jobs)))]
    try:
        await asyncio.gather(*workers)
    except BaseException:
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        raise

    result = DownloadResult()
    for _, rel, target in jobs:
        state = status.get(rel)
        if state in (FETCHED, PRESENT):
            result.append(target)
            (result.fetched if state == FETCHED else result.present).append(target)
        elif state == MISSING:
            result.missing.append(rel)
        elif state == FAILED:
            result.failed.append(rel)
    if result.missing or result.failed:
        log.log(logging.WARNING if result.failed else missing_level,
                "download: %d file(s) ready, %d not published yet, %d failed their checksum",
                len(result), len(result.missing), len(result.failed))
    return result


def _target(dest: Path, rel: str) -> Path:
    """dest/rel, refusing a relative path that could land outside dest (a drive letter too)."""
    parts = PurePosixPath(rel).parts
    if (not parts or rel.startswith(("/", "\\")) or "\\" in rel or "\x00" in rel or ":" in rel
            or any(part in ("", ".", "..") for part in parts)):
        raise ValueError(f"unsafe relative path for a download: {rel!r}")
    return dest.joinpath(*parts)


def _marker(target: Path) -> Path:
    return target.with_name(target.name + MARKER_SUFFIX)


async def _one(http: httpx.AsyncClient, url: str, rel: str, target: Path, verify: bool,
               missing_level: int = logging.WARNING) -> str:
    """Bring one file up to date; returns FETCHED, PRESENT, MISSING or FAILED."""
    marker = _marker(target)
    if target.is_file():
        if not verify:
            return PRESENT
        known = _read_marker(marker)
        if known and _sha256(target) == known:
            return PRESENT                       # verified before and unchanged since: no network
    elif marker.exists():
        marker.unlink()                          # a marker left without its file means nothing
    expected = None
    if verify:
        state, expected = await _checksum(http, url, rel)
        if state == MISSING:
            log.log(missing_level, "not published yet (no checksum, HTTP 404), skipped: %s", rel)
            return MISSING
        if state == FAILED:
            log.warning("unusable checksum for %s (%s); nothing was saved for it", rel, expected)
            return FAILED
        if target.is_file():
            if _sha256(target) == expected:
                _write_marker(marker, expected)
                return PRESENT
            log.warning("%s on disk does not match its checksum; fetching it again", rel)
            target.unlink()
            marker.unlink(missing_ok=True)
    state = await _fetch(http, url, rel, target, expected)
    if state == FETCHED and expected:
        _write_marker(marker, expected)
    elif state == MISSING:
        log.log(missing_level, "not published yet (HTTP 404), skipped: %s", rel)
    return state


async def _checksum(http: httpx.AsyncClient, url: str, rel: str) -> tuple[str, str | None]:
    """("ok", sha256 hex), (MISSING, None) on a 404, or (FAILED, why) for an unusable file."""
    what = rel + ".CHECKSUM"
    body = bytearray()
    try:
        async with http.stream("GET", url + ".CHECKSUM") as resp:
            if resp.status_code == 404:
                return MISSING, None
            _check_status(resp, what)
            async for chunk in resp.aiter_bytes():
                body += chunk
                if len(body) > MAX_CHECKSUM_BYTES:
                    return FAILED, "the checksum file is far too large"
    except httpx.HTTPError as exc:
        raise HistoryError(_network_message(what, exc)) from exc
    parts = bytes(body).decode("ascii", "replace").split()
    digest = parts[0].lower() if parts else ""
    if not _HEX64.fullmatch(digest):
        return FAILED, "the checksum file is unreadable"
    if len(parts) > 1 and parts[1].lstrip("*") != PurePosixPath(rel).name:
        return FAILED, "the checksum file names a different file"
    return "ok", digest


async def _fetch(http: httpx.AsyncClient, url: str, rel: str, target: Path, expected: str | None) -> str:
    """Stream one file to a temporary file beside the target; rename it into place only when it is
    complete (and matches `expected`). Returns FETCHED, MISSING or FAILED; never leaves a part file."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".part", dir=target.parent)
    tmp: Path | None = Path(name)
    try:
        digest, size = hashlib.sha256(), 0
        with os.fdopen(fd, "wb") as out:
            try:
                async with http.stream("GET", url) as resp:
                    if resp.status_code == 404:
                        return MISSING
                    _check_status(resp, rel)
                    async for chunk in resp.aiter_bytes():
                        size += len(chunk)
                        if size > MAX_FILE_BYTES:
                            raise HistoryError(f"{rel} is larger than {MAX_FILE_BYTES >> 20} MB, far more than "
                                               "any real data file; refused")
                        digest.update(chunk)
                        out.write(chunk)
            except httpx.HTTPError as exc:
                raise HistoryError(_network_message(rel, exc)) from exc
            out.flush()
            os.fsync(out.fileno())
        if expected is not None and digest.hexdigest() != expected:
            log.warning("checksum mismatch, file deleted: %s (run the download again to retry it)", rel)
            return FAILED
        os.replace(tmp, target)
        tmp = None
        return FETCHED
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _check_status(resp: httpx.Response, what: str) -> None:
    code = resp.status_code
    if 200 <= code < 300:
        return
    hint = _HINTS.get(code, " (a problem on the site's side: run the download again later)" if code >= 500 else "")
    raise HistoryError(f"data.binance.vision answered HTTP {code} for {what}{hint}; nothing was saved for it")


def _network_message(what: str, exc: Exception) -> str:
    why = "the site did not answer in time" if isinstance(exc, httpx.TimeoutException) else "the connection failed"
    return f"could not download {what}: {why} ({type(exc).__name__}); run the download again to resume"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_marker(marker: Path) -> str | None:
    try:
        with open(marker, "rb") as f:
            text = f.read(200).decode("ascii").strip().lower()
    except (OSError, UnicodeDecodeError):
        return None
    return text if _HEX64.fullmatch(text) else None


def _write_marker(marker: Path, digest: str) -> None:
    fd, name = tempfile.mkstemp(prefix=f".{marker.name}.", suffix=".part", dir=marker.parent)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(digest + "\n")
        os.replace(name, marker)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


# --- readers ----------------------------------------------------------------------------------

def read_klines(paths: Iterable[Path | str]) -> ReadResult:
    """Bars from zipped (or plain) kline CSVs, sorted by open time, one per open time.

    The header row is optional (newer files have one); open times may be in ms or µs (above
    1e14); t is whole epoch seconds aligned to the minute. buy_v is the taker-buy volume
    (column 9) and n the trade count (column 8), each None when absent or invalid; every bar
    carries src="binance". Files are read in the order given; of two rows with the same open time
    the one read last wins. A row with a bad time, a non-positive or inconsistent price or a
    negative volume is skipped and counted (`.malformed`), and so is a row from outside the period
    that a file named as the site names it carries (see _kline_rows); an unreadable file is
    counted in `.bad_files`. Of a ticker the site has used for two coins only the second coin's
    bars are read (REUSED_TICKER_SINCE). Holds every row at once: a backtest streams with
    iter_klines instead."""
    return _read(paths, _kline_rows, _BAR_T, "klines")


def iter_klines(paths: Iterable[Path | str]) -> Iterator[Bar]:
    """The bars of kline files streamed in open-time order, so a year of 1m bars never sits in
    memory at once (spec rule 8, 6.18).

    The files are sorted by the period their names carry (first day, then last day, so a day
    comes before the month that starts on it; then the path), and names without a period come
    last, so a stray file cannot push the dated files' bars out. They are read one at a time,
    and nothing larger than one file's rows is held. Rows are checked as read_klines checks
    them (a row from outside its file's period included, so it cannot hide the files after it)
    and carry src="binance"; malformed rows and unreadable files are skipped and logged. A
    bar at or before the last one yielded is skipped: a duplicate from an overlapping file, of
    which the first in period order wins (read_klines keeps the copy read last, so the two
    differ only when overlapping files disagree). Nothing is opened before the first bar is
    asked for.

    One stream is one symbol and one timeframe: files named as the site names them that disagree
    (BTCUSDT with ETHUSDT, or 1m with 5m) raise ValueError at once, from the names alone, because
    merged by time and de-duplicated they would make a series that is silently wrong."""
    ordered = _by_period(paths)
    _one_series(ordered)
    return _stream_klines(ordered)


def read_dollars(paths: Iterable[Path | str]) -> ReadResult:
    """(open time, close, dollars traded, dollars aggressive buyers spent) from kline CSVs, checked and sorted as
    read_klines does it: the quote volume (column 8) and the taker-buy quote volume (column 11). A candle whose
    dollars are missing or make no sense is malformed, never a guess. Returns a ReadResult."""
    return _read(paths, lambda path: _kline_rows(path, _dollars, itemgetter(0)), itemgetter(0), "traded dollars")


def read_premium(paths: Iterable[Path | str]) -> ReadResult:
    """(open time, premium) from the premium index CSVs (premium_files), checked and sorted as read_klines does it:
    the middle between a candle's open and its close, a share of the index that may be negative. A premium of 100% or
    more is malformed. Returns a ReadResult."""
    return _read(paths, lambda path: _kline_rows(path, _premium, itemgetter(0)), itemgetter(0), "premium index")


def read_metrics(paths: Iterable[Path | str]) -> ReadResult:
    """(known_at, open interest in base units) from the daily metrics CSVs, sorted, one per time.

    create_time is UTC ("2025-01-15 00:05:00", or an epoch number); known_at is that time plus
    METRICS_KNOWN_AFTER_S (300 s, one period later), the moment the value is known to have
    existed, so a backtest never uses it early (VERIFY: see the constant). Open interest is
    sum_open_interest and must be a positive number. Columns follow the header when there is
    one. Returns a ReadResult."""
    return _read(paths, _metric_rows, itemgetter(0), "metrics")


def read_funding(paths: Iterable[Path | str]) -> ReadResult:
    """(ts, rate, interval hours) from the monthly funding CSVs (calc_time in ms or µs,
    funding_interval_hours, last_funding_rate), sorted, one per time. ts is the settlement time:
    calc_time rounded to the whole second (the files stamp it up to a few ms late).
    A rate may be negative or zero; an interval must be above 0 and at most 24 hours. Returns a
    ReadResult."""
    return _read(paths, _funding_rows, itemgetter(0), "funding")


def _kline_rows(path: Path, parse: Callable | None = None, opens: Callable = _BAR_T) -> tuple[list, int]:
    """One kline file's bars, in file order, and how many of its rows were malformed. Raises one
    of _READ_ERRORS when the file cannot be read; then none of its rows count. `parse` makes
    something else than a Bar of a row, and `opens` gives that thing's open time.

    In a file named as the site names it, a row that opens outside the file's period is malformed
    (for 3d, 1w and 1mo bars only one at or after its end, since such a bar may open before it).
    iter_klines orders files by that period, so a row after it (a damaged or hand-made file) would
    otherwise hide every later file's bars up to its time, and a row before it would be kept by
    read_klines but dropped by iter_klines as already passed: the two readers would disagree.

    A file of a ticker the site has used for two coins gives the second coin's bars only
    (REUSED_TICKER_SINCE); the first coin's are left out without counting as malformed."""
    parse = parse or _kline
    bounds = _period_bounds(path.name)
    if bounds is None:
        return _parse_file(path, parse, None)
    start, end = bounds

    def in_period(fields: list[str], cols=None):
        row = parse(fields, cols)
        return row if row is not None and start <= opens(row) < end else None

    rows, malformed = _parse_file(path, in_period, None)
    since = REUSED_TICKER_SINCE.get(_series(path.name)[0])
    return (rows if since is None else [row for row in rows if opens(row) >= since]), malformed


def _metric_rows(path: Path) -> tuple[list, int]:
    return _parse_file(path, _metric, _metric_columns)


def _funding_rows(path: Path) -> tuple[list, int]:
    return _parse_file(path, _funding, _funding_columns)


def _period_bounds(name: str) -> tuple[int, int] | None:
    """[start, end) in epoch seconds of the period of a kline file named as the site names it:
    00:00 UTC of its first day to 00:00 UTC of the day after its last. start is MIN_TS for the
    intervals whose bars may open before the period. None for any other name."""
    series = _series(name)
    period = _period(name) if series is not None else None
    if period is None:
        return None
    start = MIN_TS if series[1] in _OPENS_EARLY else calendar.timegm(period[0].timetuple())
    return start, calendar.timegm(period[1].timetuple()) + 86400


def _clean(text: object, limit: int = _LOG_TEXT) -> str:
    """Untrusted text (an error that names a zip member) fit for one log line: control characters
    become spaces, so a newline cannot forge a line, and it is cut to `limit` characters."""
    raw = str(text)[:limit + 1]
    clean = "".join(ch if ch.isprintable() else " " for ch in raw)
    return clean if len(clean) <= limit else clean[:limit - 3] + "..."


def _by_period(paths: Iterable[Path | str]) -> list[Path]:
    """The distinct paths in streaming order: by the period in the name, then the path itself,
    names without a period last. Only names are looked at: no file is opened."""
    unique = {str(path): path for path in map(Path, paths)}
    return sorted(unique.values(), key=_period_key)


def _period_key(path: Path) -> tuple[int, date, date, str]:
    period = _period(path.name)
    if period is None:
        return 1, date.max, date.max, str(path)
    return 0, period[0], period[1], str(path)


def _period(name: str) -> tuple[date, date] | None:
    """(first day, last day) of the month or day a file name carries; None without a real one."""
    m = _PERIOD.search(name)
    if m is None:
        return None
    try:
        if m[3]:
            day = date(int(m[1]), int(m[2]), int(m[3]))
            return day, day
        first = date(int(m[1]), int(m[2]), 1)
    except ValueError:
        return None                              # "2025-02-30" or month 13: no real period
    return first, _month_end(first)


def _series(name: str) -> tuple[str, str] | None:
    """(symbol, interval) of a kline file named as the site names it; None for any other name."""
    m = _KLINE_NAME.fullmatch(name)
    if m is None or m[2] not in INTERVALS:
        return None
    return m[1].upper(), m[2]


def _one_series(paths: list[Path]) -> None:
    """Refuse paths whose names show two symbols or two timeframes. Names in any other form are
    not judged: they may be the user's own files."""
    first: tuple[str, str] | None = None
    for path in paths:
        series = _series(path.name)
        if series is None or series == first:
            continue
        if first is not None:
            raise ValueError(f"one stream is one symbol and timeframe, but these files mix {' '.join(first)} "
                             f"and {' '.join(series)}: call iter_klines once for each")
        first = series


def _stream_klines(ordered: list[Path]) -> Iterator[Bar]:
    last_t: int | None = None
    for path in ordered:
        try:
            rows, malformed = _kline_rows(path)
        except _READ_ERRORS as exc:
            log.warning("could not read %s (%s); skipped", _clean(path.name), _clean(exc))
            continue
        if malformed:
            log.warning("klines: skipped %d malformed row(s) in %s", malformed, _clean(path.name))
        rows.sort(key=_BAR_T)                    # stable: of equal times, the copy later in the file stays later
        count = len(rows)
        for i, bar in enumerate(rows):
            if i + 1 < count and rows[i + 1].t == bar.t:
                continue                         # a later copy of this minute in the same file wins, as in read_klines
            if last_t is not None and bar.t <= last_t:
                continue                         # already passed: a duplicate from an overlapping file
            last_t = bar.t
            yield bar
        del rows                                 # let this file's rows go before the next file is read


def _read(paths: Iterable[Path | str], rows_of: Callable[[Path], tuple[list, int]], key: Callable,
          what: str) -> ReadResult:
    """Every file's rows (rows_of gives one file's rows and its malformed count), sorted by key,
    one per key: of equal keys the row read last wins."""
    rows: list = []
    files = bad_files = malformed = 0
    for raw in paths:
        path = Path(raw)
        try:
            got, bad = rows_of(path)
        except _READ_ERRORS as exc:
            bad_files += 1
            log.warning("could not read %s (%s); skipped", _clean(path.name), _clean(exc))
            continue
        files += 1
        malformed += bad
        rows.extend(got)
    rows.sort(key=key)                           # stable: of equal times, the copy read last stays last
    out: list = []
    duplicates = 0
    for row in rows:
        if out and key(out[-1]) == key(row):
            out[-1] = row
            duplicates += 1
        else:
            out.append(row)
    if malformed or bad_files:
        log.warning("%s: skipped %d malformed row(s) and %d unreadable file(s) of %d", what, malformed,
                    bad_files, files + bad_files)
    return ReadResult(out, files=files, bad_files=bad_files, malformed=malformed, duplicates=duplicates)


def _parse_file(path: Path, parse: Callable, columns: Callable | None) -> tuple[list, int]:
    """The rows of one file and how many were malformed. A file that breaks part way (a bad CRC,
    a truncated zip) raises, so none of its rows are used."""
    rows: list = []
    malformed = [0]                              # shared with the line reader, which skips overlong lines
    for text in _texts(path):
        first, cols = True, columns(None) if columns else None
        for fields in _csv_rows(text, malformed):
            if not fields or fields == [""]:
                continue                         # a blank line is not a row
            if first:
                first = False
                if _is_header(fields):
                    cols = columns([f.strip().lower() for f in fields]) if columns else None
                    continue
            item = parse(fields, cols)
            if item is None:
                malformed[0] += 1
            else:
                rows.append(item)
    return rows, malformed[0]


def _texts(path: Path) -> Iterator[io.TextIOWrapper]:
    """Text streams of the CSV data in path: each .csv inside a zip, or a plain .csv file."""
    if path.suffix.lower() == ".csv":
        if path.stat().st_size > MAX_CSV_BYTES:
            raise ValueError("the file is too large to be real")
        with open(path, "rb") as raw:
            yield io.TextIOWrapper(raw, encoding="utf-8-sig", errors="replace", newline="")
        return
    with zipfile.ZipFile(path) as zf:
        members = [m for m in zf.infolist() if not m.is_dir() and m.filename.lower().endswith(".csv")]
        if not members:
            raise ValueError("no CSV inside")
        for member in members:
            if member.file_size > MAX_CSV_BYTES:
                raise ValueError(f"{member.filename} is too large to be real")
            with zf.open(member) as raw:
                yield io.TextIOWrapper(raw, encoding="utf-8-sig", errors="replace", newline="")


def _csv_rows(text: io.TextIOWrapper, malformed: list[int]) -> Iterator[list[str]]:
    """The fields of each line. A line csv cannot split is counted in malformed[0] and skipped."""
    reader = csv.reader(_capped_lines(text, malformed), quoting=csv.QUOTE_NONE)   # these files never quote
    while True:
        try:
            yield next(reader)
        except StopIteration:
            return
        except csv.Error:
            malformed[0] += 1


def _capped_lines(text: io.TextIOWrapper, malformed: list[int]) -> Iterator[str]:
    """Lines of at most MAX_LINE characters; a longer one is skipped and counted in malformed[0],
    so a hostile file cannot make a single line eat the memory."""
    while True:
        line = text.readline(MAX_LINE)
        if not line:
            return
        if len(line) >= MAX_LINE and not line.endswith(("\n", "\r")):
            while True:                          # skip the rest of the overlong line
                rest = text.readline(MAX_LINE)
                if not rest or rest.endswith(("\n", "\r")):
                    break
            malformed[0] += 1
            continue
        yield line


def _is_header(fields: list[str]) -> bool:
    """A header names its columns: letters in the first field and no digits."""
    first = fields[0].strip()
    return any(ch.isalpha() for ch in first) and not any(ch.isdigit() for ch in first)


def _field(fields: list[str], index: int | None) -> str | None:
    if index is None or index >= len(fields):
        return None
    return fields[index].strip()


def _float(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _epoch(raw: str | None) -> float | None:
    """An integer epoch in ms (µs when above 1e14) as seconds; None if it is not a real time."""
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    if not 0 < value < 10**17:                   # beyond any real ms or µs time (and a float division)
        return None
    secs = value / 1_000_000 if value > 10**14 else value / 1000
    return secs if MIN_TS <= secs < MAX_TS else None


def _kline(fields: list[str], _cols=None) -> Bar | None:
    if len(fields) < 6:
        return None
    try:
        raw_t = int(fields[0])
        o, h, l, c, v = (float(f) for f in fields[1:6])
    except ValueError:
        return None
    secs = raw_t // 1_000_000 if raw_t > 10**14 else raw_t // 1000      # integer maths: no float rounding
    if not MIN_TS <= secs < MAX_TS:
        return None
    if not all(math.isfinite(x) for x in (o, h, l, c, v)) or min(o, h, l, c) <= 0 or v < 0:
        return None
    if h < max(o, c, l) or l > min(o, c):
        return None
    n = None
    if len(fields) > 8:
        try:
            n = int(fields[8])
        except ValueError:
            n = None
        if n is not None and n < 0:
            n = None
    buy_v = _float(fields[9]) if len(fields) > 9 else None
    if buy_v is not None and not 0 <= buy_v <= v:
        buy_v = None                             # flow we cannot trust is unknown, not zero
    return Bar(secs - secs % 60, o, h, l, c, v, buy_v, n, True, SRC)


def _dollars(fields: list[str], cols=None) -> tuple[int, float, float, float] | None:
    bar = _kline(fields, cols)
    usd, bought = (_float(fields[i]) if len(fields) > i else None for i in (7, 10))
    if bar is None or usd is None or bought is None or not 0 <= bought <= usd:
        return None
    return bar.t, bar.c, usd, bought


def _premium(fields: list[str], _cols=None) -> tuple[int, float] | None:
    secs, opened, closed = _epoch(_field(fields, 0)), _float(_field(fields, 1)), _float(_field(fields, 4))
    if secs is None or opened is None or closed is None or max(abs(opened), abs(closed)) >= 1:
        return None
    return int(secs), (opened + closed) / 2


def _index(header: list[str] | None, name: str, default: int) -> int | None:
    if header is None:
        return default
    return header.index(name) if name in header else None


def _metric_columns(header: list[str] | None) -> tuple[int | None, int | None]:
    return _index(header, "create_time", 0), _index(header, "sum_open_interest", 2)


def _metric_time(raw: str | None) -> float | None:
    if raw is None:
        return None
    if raw.isascii() and raw.isdigit():          # isdigit() alone passes "²", which int() refuses
        value = int(raw)
        if value >= 10**17:                      # beyond any real time, and too big for a float division
            return None
        secs = value if value < 10**11 else value / 1000 if value <= 10**14 else value / 1_000_000
    else:
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        secs = dt.timestamp()
    return float(secs) if MIN_TS <= secs < MAX_TS else None


def _metric(fields: list[str], cols: tuple[int | None, int | None]) -> tuple[float, float] | None:
    """(known_at, open interest): the row's create_time plus METRICS_KNOWN_AFTER_S."""
    ts = _metric_time(_field(fields, cols[0]))
    oi = _float(_field(fields, cols[1]))
    if ts is None or oi is None or oi <= 0:
        return None
    return ts + METRICS_KNOWN_AFTER_S, oi


def _funding_columns(header: list[str] | None) -> tuple[int | None, int | None, int | None]:
    return (_index(header, "calc_time", 0), _index(header, "funding_interval_hours", 1),
            _index(header, "last_funding_rate", 2))


def _funding(fields: list[str], cols: tuple[int | None, int | None, int | None]) -> tuple[float, float, float] | None:
    """(settlement ts, rate, interval hours). The published calc_time runs a few milliseconds behind the
    settlement (2026-11 BTCUSDT: 40 of 90 rows 1-5 ms late, e.g. 1793520000003), so it is rounded to the
    whole second: the settlement itself, a UTC multiple of the interval, as the live engine settles."""
    ts = _epoch(_field(fields, cols[0]))
    hours = _float(_field(fields, cols[1]))
    rate = _float(_field(fields, cols[2]))
    if ts is None or hours is None or rate is None or not 0 < hours <= 24 or abs(rate) >= 1:
        return None
    return float(round(ts)), rate, hours
