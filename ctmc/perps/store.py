"""store.py: data/perps.sqlite, the paper desk's own SQLite file (docs/PERPS_SPEC.md 6.12).

Paper only: nothing here touches a venue, an order or a key. The file holds the books' open positions,
closed pieces and fills, funding payments, the decision and shadow journals, equity samples, market
context, funding settlements, bars, feed status and a small key-value table.

Rules this module keeps, and why:
  * A file is used only when it is empty (it then gets the schema at version 2) or is already a version-2
    perps store. Empty means zero bytes, or a SQLite file with no schema version, no application id and
    nothing at all in it, not even SQLite's own statistics or counters. Anything else (another version,
    an earlier tester's file, a file that is not SQLite at all, even one byte of it) raises StoreError
    naming the path, and neither the file nor its log is altered. A link is followed first, because SQLite
    opens the file it points at and keeps the log beside that file. The file is looked at before any
    connection that could change it: with immutable=1 when no write-ahead log lies beside it (a plain
    read-only connection leaves -wal and -shm files beside a WAL-mode file), else through a plain
    read-only connection that reads the log too (a writer connection that only reads still checkpoints a
    leftover log into the file when it closes); that connection may create or refresh SQLite's -shm
    index of the log, which holds no data of its own. A log beside a missing or empty file is refused as
    well, because SQLite would delete it on the first open there. Nothing that writes (the schema, the
    WAL switch) runs before the check passes, and a new file's emptiness is checked again under the
    write lock.
  * Every state change is one BEGIN IMMEDIATE ... COMMIT with ROLLBACK on any error, so a position, its
    fill and its trade row land together or not at all, and a reader never sees half a close.
  * Records are JSON of the dataclasses: plain dicts, never pickles. A load ignores unknown keys and gives
    missing keys the dataclass default, so rows written by older versions still restore. Setups and other
    objects inside decisions and shadow rows are stored as JSON digests and come back as dicts.
  * Numbers from the network are untrusted: a bar still forming or with unusable prices, or a settlement
    without a usable rate, is skipped; an unusable optional value is stored as unknown (NULL), never as a
    made-up number.
  * Times are UTC epoch seconds and retention counts 86400-second days, so DST never matters here.
"""
from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
import unicodedata
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from ctmc.perps.config import PERPS_DEFAULTS
from ctmc.perps.models import (Bar, ClosedTrade, Decision, FeedStatus, MarketCtx, Plan, Position,
                               ShadowOutcome, StoreError)

__all__ = ["PerpsStore", "StoreError", "SCHEMA_VERSION"]

log = logging.getLogger(__name__)

SCHEMA_VERSION = 2
MEMORY = ":memory:"
BUSY_TIMEOUT_S = 0.25          # a writer waits at most this long for the write lock (spec: 250 ms)
READONLY_TIMEOUT_S = 3.0       # a read-only open waits at most 3 s (spec)
DAY_S = 86400                  # retention days are UTC days of 86400 s
JSON_DEPTH = 32                # a digest stops here: a cycle or a runaway structure becomes short text
TEXT_LIMIT = 200               # characters kept from the text of an object JSON cannot hold
DETAIL_LIMIT = 300             # characters kept from a feed-status detail
NAME_LIMIT = 64                # characters kept from a venue, source or kind name
EPOCH_MAX = 1e11               # far past any real timestamp (year 5138): a larger "time" is a bad row
_INT64 = 2 ** 63
_SQLITE_HEADER = b"SQLite format 3\x00"     # the first 16 bytes of every SQLite database file

# Table -> column definitions (and table constraints). The column names are also the layout an existing
# version-2 file must have, so this dict is the single source of truth for both. Every table is a rowid
# table: prune deletes in batches by rowid.
_TABLES: dict[str, tuple[str, ...]] = {
    "positions": ("id TEXT PRIMARY KEY", "variant TEXT NOT NULL", "symbol TEXT NOT NULL", "data TEXT NOT NULL",
                  "updated_at REAL"),
    "trades": ("id TEXT NOT NULL", "piece INTEGER NOT NULL", "variant TEXT NOT NULL", "symbol TEXT NOT NULL",
               "side TEXT", "opened_at REAL", "closed_at REAL NOT NULL", "net REAL NOT NULL", "reason TEXT",
               "data TEXT NOT NULL", "PRIMARY KEY (id, piece)"),
    "fills": ("id TEXT PRIMARY KEY", "position_id TEXT NOT NULL", "ts REAL NOT NULL", "variant TEXT", "symbol TEXT",
              "side TEXT", "kind TEXT", "px REAL", "qty REAL", "fee REAL", "reason TEXT", "data TEXT NOT NULL"),
    "decisions": ("ts REAL NOT NULL", "variant TEXT NOT NULL", "symbol TEXT NOT NULL", "action TEXT NOT NULL",
                  "code TEXT", "trigger_id TEXT", "data TEXT NOT NULL"),
    "shadow": ("ts REAL NOT NULL", "trigger_id TEXT", "symbol TEXT", "closed_at REAL", "data TEXT NOT NULL"),
    "equity": ("ts REAL NOT NULL", "variant TEXT NOT NULL", "equity REAL NOT NULL", "realized REAL",
               "unrealized REAL", "open_positions INTEGER"),
    "funding": ("ts REAL NOT NULL", "variant TEXT NOT NULL", "position_id TEXT NOT NULL", "symbol TEXT NOT NULL",
                "rate REAL", "payment REAL NOT NULL"),
    "settlements": ("symbol TEXT NOT NULL", "ts REAL NOT NULL", "rate REAL NOT NULL", "interval_h REAL NOT NULL",
                    "source TEXT NOT NULL DEFAULT ''", "estimated INTEGER NOT NULL", "PRIMARY KEY (symbol, ts)"),
    "ctx": ("symbol TEXT NOT NULL", "minute INTEGER NOT NULL", "ts REAL NOT NULL", "source TEXT NOT NULL DEFAULT ''",
            "mark REAL", "index_px REAL", "mid REAL", "funding_rate REAL", "funding_interval_h REAL",
            "open_interest REAL", "day_volume_usd REAL", "PRIMARY KEY (symbol, minute)"),
    "bars": ("symbol TEXT NOT NULL", "tf TEXT NOT NULL", "t INTEGER NOT NULL", "src TEXT NOT NULL DEFAULT ''",
             "o REAL NOT NULL", "h REAL NOT NULL", "l REAL NOT NULL", "c REAL NOT NULL", "v REAL NOT NULL",
             "buy_v REAL", "n INTEGER", "PRIMARY KEY (symbol, tf, t)"),
    "feed_status": ("source TEXT NOT NULL", "kind TEXT NOT NULL", "symbol TEXT NOT NULL DEFAULT ''",
                    "ok INTEGER NOT NULL", "last_ts REAL", "detail TEXT NOT NULL DEFAULT ''",
                    "PRIMARY KEY (source, kind, symbol)"),
    "kv": ("key TEXT PRIMARY KEY", "value TEXT NOT NULL"),
}
# The tables the accounts write: has_record() looks here. The others hold what the market left.
_RECORD_TABLES: tuple[str, ...] = ("positions", "trades", "fills", "decisions", "shadow", "equity", "funding")
# Exactly the spec's index list; the primary keys above serve the per-symbol lookups.
_INDEXES: tuple[tuple[str, str, str], ...] = (
    ("ix_trades_variant_closed", "trades", "variant, closed_at"),
    ("ix_decisions_ts", "decisions", "ts"),
    ("ix_decisions_variant_ts", "decisions", "variant, ts"),
    ("ix_equity_variant_ts", "equity", "variant, ts"),
    ("ix_fills_position", "fills", "position_id"),
    ("ix_funding_position", "funding", "position_id"),
    ("ix_shadow_ts", "shadow", "ts"),
)
_COLUMNS: dict[str, tuple[str, ...]] = {
    table: tuple(part.split()[0] for part in parts if not part.startswith("PRIMARY KEY"))
    for table, parts in _TABLES.items()
}
_SCHEMA: tuple[str, ...] = (
    *(f"CREATE TABLE {table} ({', '.join(parts)})" for table, parts in _TABLES.items()),
    *(f"CREATE INDEX {name} ON {table} ({columns})" for name, table, columns in _INDEXES),
)

_UPSERT_POSITION = ("INSERT INTO positions (id, variant, symbol, data, updated_at) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT (id) DO UPDATE SET variant = excluded.variant, symbol = excluded.symbol, "
                    "data = excluded.data, updated_at = excluded.updated_at")
_INSERT_FILL = ("INSERT OR REPLACE INTO fills (id, position_id, ts, variant, symbol, side, kind, px, qty, fee, "
                "reason, data) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)")
_INSERT_TRADE = ("INSERT OR REPLACE INTO trades (id, piece, variant, symbol, side, opened_at, closed_at, net, "
                 "reason, data) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)")
_INSERT_FUNDING = "INSERT INTO funding (ts, variant, position_id, symbol, rate, payment) VALUES (?, ?, ?, ?, ?, ?)"
_UPSERT_KV = "INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value"
_UPSERT_CTX = ("INSERT INTO ctx (symbol, minute, ts, source, mark, index_px, mid, funding_rate, funding_interval_h, "
               "open_interest, day_volume_usd) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
               "ON CONFLICT (symbol, minute) DO UPDATE SET ts = excluded.ts, source = excluded.source, "
               "mark = excluded.mark, index_px = excluded.index_px, mid = excluded.mid, "
               "funding_rate = excluded.funding_rate, funding_interval_h = excluded.funding_interval_h, "
               "open_interest = excluded.open_interest, day_volume_usd = excluded.day_volume_usd "
               "WHERE excluded.ts >= ctx.ts")
# A venue's settled rate replaces an estimate for the same time; an estimate never replaces a settled rate.
_UPSERT_SETTLEMENT = ("INSERT INTO settlements (symbol, ts, rate, interval_h, source, estimated) "
                      "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (symbol, ts) DO UPDATE SET rate = excluded.rate, "
                      "interval_h = excluded.interval_h, source = excluded.source, estimated = excluded.estimated "
                      "WHERE excluded.estimated = 0 OR settlements.estimated = 1")
_UPSERT_FEED = ("INSERT INTO feed_status (source, kind, symbol, ok, last_ts, detail) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (source, kind, symbol) DO UPDATE SET ok = excluded.ok, last_ts = excluded.last_ts, "
                "detail = excluded.detail")
_INSERT_BAR = ("INSERT OR REPLACE INTO bars (symbol, tf, t, src, o, h, l, c, v, buy_v, n) "
               "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)")


# ---------------------------------------------------------------------------------------------- values

def _finite(value: Any) -> float | None:
    """value as a float when it is a real, finite number (a bool is not a number here), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _positive(value: Any) -> float | None:
    number = _finite(value)
    return number if number is not None and number > 0 else None


def _nonneg(value: Any) -> float | None:
    number = _finite(value)
    return number if number is not None and number >= 0 else None


def _whole(value: Any) -> int | None:
    """value as an int when it is a whole number SQLite can hold (7 or 7.0), else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        whole = value
    else:
        number = _finite(value)
        if number is None or not number.is_integer():
            return None
        whole = int(number)
    return whole if -_INT64 <= whole < _INT64 else None


def _epoch(value: Any) -> float | None:
    """A plausible epoch time in seconds from untrusted input, else None."""
    number = _finite(value)
    return number if number is not None and 0 <= number < EPOCH_MAX else None


def _minute(ts: float) -> int:
    """The UTC minute a time falls in (infinities clamped, so a query bound never overflows)."""
    return int(min(max(ts, -EPOCH_MAX), EPOCH_MAX) // 60)


def _bound(value: Any, name: str) -> float | None:
    """A query time bound: None means no bound; anything that is not a number is a caller error."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be an epoch time in seconds or None, not {value!r}")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{name} must be an epoch time in seconds or None, not {value!r}") from exc
    if math.isnan(number):
        raise ValueError(f"{name} must be an epoch time in seconds or None, not NaN")
    return number


_SPACES = re.compile(r"\s+")


def _clean(value: Any, limit: int) -> str:
    """Untrusted text made safe for logs, reports and Telegram: control, format and other invisible
    characters become spaces, runs of space collapse, and the result is length-limited."""
    text = value if isinstance(value, str) else ("" if value is None else str(value))
    text = "".join(" " if unicodedata.category(ch)[0] in "CZ" else ch for ch in text[: limit * 4])
    return _SPACES.sub(" ", text).strip()[:limit].rstrip()


def _text(value: Any) -> str | None:
    """Our own text (ids, codes, reasons) for a column: kept as is, None stays NULL."""
    return None if value is None else (value if isinstance(value, str) else str(value))


def _where(*conditions: tuple[str, Any]) -> tuple[str, list[Any]]:
    """A WHERE clause from (clause, value) pairs, skipping the pairs whose value is None."""
    clauses = [clause for clause, value in conditions if value is not None]
    params = [value for _clause, value in conditions if value is not None]
    return (" WHERE " + " AND ".join(clauses) if clauses else ""), params


# ---------------------------------------------------------------------------------------------- JSON

def _digest(value: Any, depth: int = 0) -> Any:
    """value as plain JSON data: dataclasses become dicts of their fields, tuples lists, sets sorted lists,
    and anything JSON cannot hold becomes short text. Never a pickle, never a live object."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if depth >= JSON_DEPTH:
        return _clean(repr(value), TEXT_LIMIT)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _digest(getattr(value, f.name), depth + 1) for f in dataclasses.fields(value)}
    if isinstance(value, Mapping):
        return {key if isinstance(key, str) else str(key): _digest(item, depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_digest(item, depth + 1) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_digest(item, depth + 1) for item in value), key=repr)
    return _clean(str(value), TEXT_LIMIT)


def _dumps(value: Any) -> str:
    """Compact JSON. NaN and infinities are kept (Python reads them back), so floats round-trip exactly."""
    return json.dumps(value, separators=(",", ":"), allow_nan=True)


def _loads_object(text: Any) -> dict[str, Any]:
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("the stored record is not a JSON object")
    return data


def _build(cls: type, data: Mapping[str, Any], fixed: Mapping[str, Any] | None = None,
           fallback: Mapping[str, Any] | None = None) -> Any:
    """A dataclass from a stored record. Unknown keys are ignored; a missing key, or a null where the field
    now has a non-null default, takes the dataclass default, so rows written by older versions still load
    (Position.__post_init__ then fills qty0 and the water marks). `fixed` columns win over the record;
    `fallback` columns fill keys the record lacks."""
    kwargs: dict[str, Any] = {}
    for f in dataclasses.fields(cls):
        if not f.init:
            continue
        if fixed is not None and f.name in fixed:
            kwargs[f.name] = fixed[f.name]
            continue
        value = data.get(f.name, dataclasses.MISSING)
        has_default = f.default is not dataclasses.MISSING or f.default_factory is not dataclasses.MISSING
        if value is None and has_default and f.default is not None:
            value = dataclasses.MISSING
        if value is dataclasses.MISSING and fallback is not None and f.name in fallback:
            value = fallback[f.name]
        if value is not dataclasses.MISSING:
            kwargs[f.name] = value
    return cls(**kwargs)


# ---------------------------------------------------------------------------------------------- rows

def _fill_row(fill: Mapping[str, Any], position_id: str) -> tuple:
    """A fill dict (spec 6.10: id, ts, variant, symbol, side, kind, px, qty, fee, reason) as a row."""
    if not isinstance(fill, Mapping):
        raise TypeError(f"a fill of {position_id} must be a dict, not {type(fill).__name__}")
    fill_id, ts = fill.get("id"), _finite(fill.get("ts"))
    if not isinstance(fill_id, str) or not fill_id:
        raise ValueError(f"a fill of {position_id} has no id")
    if ts is None:
        raise ValueError(f"fill {fill_id} has no usable time")
    return (fill_id, position_id, ts, _text(fill.get("variant")), _text(fill.get("symbol")), _text(fill.get("side")),
            _text(fill.get("kind")), _finite(fill.get("px")), _finite(fill.get("qty")), _finite(fill.get("fee")),
            _text(fill.get("reason")), _dumps(_digest(fill)))


def _trade_row(trade: ClosedTrade) -> tuple:
    trade_id, piece = getattr(trade, "id", None), _whole(getattr(trade, "piece", None))
    if not isinstance(trade_id, str) or not trade_id or piece is None:
        raise ValueError("a closed piece needs its position id and a whole piece number")
    closed_at, net = _finite(trade.closed_at), _finite(trade.net)
    if closed_at is None:
        raise ValueError(f"trade {trade_id} piece {piece} has no usable close time")
    if net is None:
        raise ValueError(f"trade {trade_id} piece {piece} has no usable net result")
    return (trade_id, piece, _text(trade.variant) or "", _text(trade.symbol) or "", _text(trade.side),
            _finite(trade.opened_at), closed_at, net, _text(trade.reason), _dumps(_digest(trade)))


def _bar_row(symbol: str, tf: str, bar: Any) -> tuple | None:
    """A closed, consistent bar as a row; None for a bar still forming or with unusable numbers. An
    unusable taker-buy volume or trade count is kept as unknown rather than dropping the bar."""
    if not getattr(bar, "closed", True):
        return None
    t = _whole(getattr(bar, "t", None))
    o, h, l, c = (_positive(getattr(bar, name, None)) for name in ("o", "h", "l", "c"))
    v = _nonneg(getattr(bar, "v", None))
    if t is None or t < 0 or o is None or h is None or l is None or c is None or v is None:
        return None
    if h < max(o, l, c) or l > min(o, h, c):
        return None
    buy_v = _nonneg(getattr(bar, "buy_v", None))
    if buy_v is not None and buy_v > v * (1 + 1e-9):
        buy_v = None
    n = _whole(getattr(bar, "n", None))
    if n is not None and n < 0:
        n = None
    return (symbol, tf, t, _clean(getattr(bar, "src", ""), NAME_LIMIT), o, h, l, c, v, buy_v, n)


def _bytes(path: Path) -> int:
    """The size of a regular file; 0 when it is missing or is not a regular file."""
    try:
        return path.stat().st_size if path.is_file() else 0
    except OSError:
        return 0


def _log_bytes(file: Path) -> int:
    """Bytes in the write-ahead log beside a database file; 0 when there is none."""
    return _bytes(Path(f"{file}-wal"))


def _head(path: Path) -> bytes | None:
    """The first bytes of a file, as many as SQLite's header has; None when it cannot be read here (SQLite
    then says why when it tries)."""
    try:
        with path.open("rb") as fh:
            return fh.read(len(_SQLITE_HEADER))
    except OSError:
        return None


def _kv_key(key: Any) -> str:
    if not isinstance(key, str):
        raise TypeError(f"kv keys are strings, not {type(key).__name__}")
    return key


def _retention(given: Mapping[str, Any] | None) -> dict[str, float | None]:
    """Days per retention key. A key left out takes the config default; an unusable value keeps that kind
    of row this time (deleting nothing is the safe way to fail)."""
    if given is None:
        given = {}
    if not isinstance(given, Mapping):
        raise TypeError("retention_days must be a dict of days per kind of row")
    days: dict[str, float | None] = {}
    for key, default in PERPS_DEFAULTS["retention_days"].items():
        value = given.get(key, default)
        number = _finite(value)
        if number is None or number < 1:
            log.warning("retention_days[%r] = %r is not a number of days >= 1; those rows are kept", key, value)
            days[key] = None
        else:
            days[key] = number
    return days


def _keys(db: sqlite3.Connection, table: str, column: str, where: str = "", params: tuple = ()) -> list[Any]:
    """The distinct values of an index's leading column, one index seek each, so pruning never reads a whole
    table just to learn which symbols, timeframes or books it holds."""
    found: list[Any] = []
    row = db.execute(f"SELECT {column} FROM {table} WHERE {where or '1'} ORDER BY {column} LIMIT 1",
                     params).fetchone()
    extra = f"{where} AND " if where else ""
    while row is not None:
        found.append(row[0])
        row = db.execute(f"SELECT {column} FROM {table} WHERE {extra}{column} > ? ORDER BY {column} LIMIT 1",
                         (*params, row[0])).fetchone()
    return found


def _prune_steps(db: sqlite3.Connection, cutoffs: Mapping[str, float | None]) -> Iterator[tuple[str, str, tuple]]:
    """Every range of expired rows as (table, where, params), in a fixed order: decisions, 1m bars, ctx,
    then the "other" kinds. Each range is reached through an index or a primary key where one exists.
    Positions, trades, 1d bars, feed status and kv never appear."""
    cut = cutoffs.get("decisions")
    if cut is not None:
        yield "decisions", "ts < ?", (cut,)
    cut = cutoffs.get("bars_1m")
    if cut is not None:
        for symbol in _keys(db, "bars", "symbol"):
            yield "bars", "symbol = ? AND tf = '1m' AND t < ?", (symbol, cut)
    cut = cutoffs.get("ctx")
    if cut is not None:
        for symbol in _keys(db, "ctx", "symbol"):
            yield "ctx", "symbol = ? AND minute <= ? AND ts < ?", (symbol, _minute(cut), cut)
    cut = cutoffs.get("other")
    if cut is not None:
        for symbol in _keys(db, "bars", "symbol"):
            for tf in _keys(db, "bars", "tf", "symbol = ?", (symbol,)):
                if tf not in ("1m", "1d"):
                    yield "bars", "symbol = ? AND tf = ? AND t < ?", (symbol, tf, cut)
        yield "fills", "ts < ?", (cut,)
        for variant in _keys(db, "equity", "variant"):
            yield "equity", "variant = ? AND ts < ?", (variant, cut)
        yield "funding", "ts < ?", (cut,)
        for symbol in _keys(db, "settlements", "symbol"):
            yield "settlements", "symbol = ? AND ts < ?", (symbol, cut)
        yield "shadow", "ts < ?", (cut,)


# ---------------------------------------------------------------------------------------------- store

class PerpsStore:
    """The desk's SQLite store: one writer (the engine) and any number of read-only readers (the desk
    report, `perps status`). Safe to share between threads; every call takes the store's lock."""

    def __init__(self, path: str | Path = ":memory:", readonly: bool = False) -> None:
        self.path: str = os.fsdecode(path)
        self.readonly: bool = bool(readonly)
        self._lock = threading.RLock()
        self._clock = time.time               # stamps positions.updated_at; a test may replace it
        self._db: sqlite3.Connection | None = None
        self._db = self._open_readonly() if self.readonly else self._open_writer()

    def __repr__(self) -> str:
        return f"PerpsStore({self.path!r}, readonly={self.readonly})"

    def __enter__(self) -> PerpsStore:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ------------------------------------------------------------------------------------ opening

    def _file(self) -> Path:
        """The database file itself, every link followed: SQLite opens the file a link points at and keeps
        the -wal beside that file, so the checks below must look there, and the writer opens exactly the
        file that was checked."""
        try:
            return Path(self.path).resolve()
        except (OSError, RuntimeError) as exc:              # e.g. a link that points at itself
            raise StoreError(f"cannot follow {self.path} to a file ({exc}); nothing was changed") from exc

    def _open_writer(self) -> sqlite3.Connection:
        target = self.path
        if self.path != MEMORY:
            file = self._file()
            target = os.fspath(file)
            if file.exists():
                if not file.is_file():
                    raise StoreError(f"{self.path} is a folder or a device, not a perps database file")
                if self._probe(file) is None:             # part of it is in a log: read both, still read-only
                    probe = self._connect_readonly(file)
                    try:
                        self._inspect(probe)
                    finally:
                        probe.close()
            else:
                if _log_bytes(file):
                    raise self._lone_log(file, "does not exist")
                try:
                    file.parent.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    raise StoreError(f"cannot create the folder for {self.path}: {exc}") from exc
        try:
            db = sqlite3.connect(target, timeout=BUSY_TIMEOUT_S, isolation_level=None, check_same_thread=False)
        except sqlite3.Error as exc:
            raise StoreError(f"cannot open {self.path}: {exc}") from exc
        try:
            if self._inspect(db) == "empty":           # reads only, as on the probe
                self._create(db)
            self._tune(db)
        except BaseException:
            db.close()
            raise
        return db

    def _create(self, db: sqlite3.Connection) -> None:
        """The schema at version 2 for an empty file, checked again under the write lock so two starts
        racing on a new file cannot both create it (the second finds it made and simply uses it)."""
        db.execute("BEGIN IMMEDIATE")
        try:
            if self._inspect(db) == "empty":
                for statement in _SCHEMA:
                    db.execute(statement)
                db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            db.execute("COMMIT")
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                db.execute("ROLLBACK")
            raise

    def _tune(self, db: sqlite3.Connection) -> None:
        """WAL, so a reader never blocks the engine's writes; synchronous=NORMAL is safe with WAL and much
        cheaper. Runs only once the file is known to be ours."""
        if self.path != MEMORY:
            try:
                mode = db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            except sqlite3.OperationalError as exc:
                mode = f"unchanged: {exc}"
            if str(mode).lower() != "wal":
                log.warning("perps store %s is not in WAL mode (%s); a reader can briefly hold up the engine's "
                            "writes until the next start switches it", self.path, mode)
        db.execute("PRAGMA synchronous=NORMAL")

    def _open_readonly(self) -> sqlite3.Connection:
        if self.path == MEMORY:
            raise StoreError("a read-only perps store needs a database file: ':memory:' would always be empty")
        file = self._file()
        if not file.exists():
            raise StoreError(f"there is no perps database at {self.path}; nothing was created "
                             "(the engine creates it on its first start)")
        if not file.is_file():
            raise StoreError(f"{self.path} is a folder or a device, not a perps database file")
        empty = f"{self.path} is empty: the engine has not created the perps store yet"
        if self._probe(file) == "empty":
            raise StoreError(empty)
        db = self._connect_readonly(file)
        try:
            if self._inspect(db) == "empty":
                raise StoreError(empty)
        except BaseException:
            db.close()
            raise
        return db

    def _probe(self, file: Path) -> str | None:
        """Look at an existing file without changing it or anything beside it. With no write-ahead log
        beside it, the file alone is the whole database: it is read with immutable=1, which takes no lock
        and creates or deletes nothing, and the verdict ('empty' or 'ours') is returned (anything else raises
        StoreError). With a log, part of the database is in the log, so None is returned and the caller reads
        both through a plain read-only connection. A log beside an empty file is refused. A file that is not
        empty but does not start with SQLite's header is refused before any connection: SQLite reads a
        one-byte file as an empty database, would write a schema over it, and deletes a log beside it."""
        size = _bytes(file)
        head = _head(file) if size else None
        if head is not None and head != _SQLITE_HEADER:
            raise StoreError(f"{self.path} is not a SQLite database (it holds {size} byte(s) that do not start "
                             "with the SQLite header), so it is not a perps store. It was left unchanged; move "
                             "it aside or point the desk at another file.")
        if _log_bytes(file):
            if size == 0:
                raise self._lone_log(file, "is empty")
            return None
        db = self._connect_readonly(file, immutable=True)
        try:
            return self._inspect(db)
        finally:
            db.close()

    def _lone_log(self, file: Path, state: str) -> StoreError:
        """A log beside a missing or empty file holds the last commits of a database that was moved or
        deleted; SQLite deletes such a log on the first open, so the store refuses instead."""
        return StoreError(f"{self.path} {state}, but its write-ahead log {file}-wal holds {_log_bytes(file)} bytes, "
                          "perhaps the last commits of a database that was moved or deleted. "
                          "Opening a store here would throw that log away, so nothing was changed; put the log "
                          "back beside its database, or delete it if it is not needed.")

    def _connect_readonly(self, file: Path, immutable: bool = False) -> sqlite3.Connection:
        """A connection that cannot write: by URI with mode=ro, so it never creates the file either. With
        immutable=1 it also takes no lock and never opens, creates or deletes the -wal and -shm files: only
        for a look at a file that has no log beside it."""
        uri = file.resolve().as_uri() + ("?mode=ro&immutable=1" if immutable else "?mode=ro")
        try:
            return sqlite3.connect(uri, uri=True, timeout=READONLY_TIMEOUT_S, isolation_level=None,
                                   check_same_thread=False)
        except sqlite3.Error as exc:
            raise StoreError(f"cannot open {self.path} read-only: {exc}") from exc

    def _inspect(self, db: sqlite3.Connection) -> str:
        """'empty' for a new file, 'ours' for a version-2 perps store; anything else raises StoreError naming
        the path. Empty means nothing at all: no schema version, no application id (another program's mark)
        and no schema rows, SQLite's own included (sqlite_stat1 or sqlite_sequence outlive the tables they
        served). Reads only, so the file is never changed by being looked at."""
        try:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            owner = db.execute("PRAGMA application_id").fetchone()[0]
            names = [row[0] for row in db.execute("SELECT name FROM sqlite_master ORDER BY name")]
            layout = ({table: tuple(row[1] for row in db.execute(f"PRAGMA table_info({table})")) for table in _COLUMNS}
                      if version == SCHEMA_VERSION else {})
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"{self.path} cannot be read as a perps store ({exc}); it was left unchanged") from exc
        if version == 0 and owner == 0 and not names:
            return "empty"
        kept = "It was left unchanged; move it aside or point the desk at another file."
        if version == SCHEMA_VERSION:
            wrong = [table for table, columns in _COLUMNS.items() if layout.get(table) != columns]
            if not wrong:
                return "ours"
            raise StoreError(f"{self.path} says perps schema version {SCHEMA_VERSION} but its tables do not "
                             f"match ({', '.join(wrong)}). {kept}")
        if version == 0:
            if not names:
                raise StoreError(f"{self.path} holds no tables but is marked as another program's database "
                                 f"(application id {owner}), so it is not a perps store. {kept}")
            own = [name for name in names if not name.startswith("sqlite_")] or names
            shown = ", ".join(_clean(name, 40) for name in own[:5]) + (", ..." if len(own) > 5 else "")
            raise StoreError(f"{self.path} already holds other tables ({shown}) and no perps schema version, so "
                             f"it is not a perps store (perhaps an earlier tester's file). {kept}")
        raise StoreError(f"{self.path} is at schema version {version}, and this code only uses perps schema "
                         f"version {SCHEMA_VERSION}. {kept}")

    # ------------------------------------------------------------------------------------ plumbing

    def _conn(self) -> sqlite3.Connection:
        if self._db is None:
            raise StoreError(f"perps store {self.path} is closed")
        return self._db

    def _writable(self) -> sqlite3.Connection:
        db = self._conn()
        if self.readonly:
            raise StoreError(f"perps store {self.path} is open read-only; only the engine's writer changes it")
        return db

    @contextlib.contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        """One state change: BEGIN IMMEDIATE ... COMMIT, ROLLBACK on any error. Callers are synchronous, so
        a transaction is never held across an await."""
        with self._lock:
            db = self._writable()
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.execute("COMMIT")
            except BaseException:
                with contextlib.suppress(sqlite3.Error):
                    db.execute("ROLLBACK")
                raise

    def _rows(self, sql: str, params: Sequence[Any] = ()) -> list[tuple]:
        """A read, fetched whole so no snapshot outlives the call."""
        with self._lock:
            return self._conn().execute(sql, tuple(params)).fetchall()

    def _position_row(self, pos: Position) -> tuple:
        pos_id = getattr(pos, "id", None)
        data = _digest(pos)
        if not isinstance(pos_id, str) or not pos_id or not isinstance(data, dict):
            raise ValueError("a Position with an id is needed")
        return (pos_id, _text(pos.variant) or "", _text(pos.symbol) or "", _dumps(data), _finite(self._clock()))

    # ------------------------------------------------------------------------------------ positions

    def open_position(self, pos: Position, fill: dict) -> None:
        """A new position and its entry fill, in one transaction."""
        self._writable()
        row, fill_row = self._position_row(pos), _fill_row(fill, pos.id)
        with self._tx() as db:
            db.execute(_UPSERT_POSITION, row)
            db.execute(_INSERT_FILL, fill_row)

    def update_position(self, pos: Position) -> None:
        """Save a position's new state (a moved stop, the water marks, checked_t); insert it if missing."""
        self._writable()
        row = self._position_row(pos)
        with self._tx() as db:
            db.execute(_UPSERT_POSITION, row)

    def close_position(self, trade: ClosedTrade, fill: dict, remaining: Position | None = None) -> None:
        """A closed piece: its trade row, its fill and the position's new state in one transaction. Without
        `remaining`, or with nothing left open in it, the position row is deleted; otherwise it is updated."""
        self._writable()
        trade_row = _trade_row(trade)
        fill_row = _fill_row(fill, trade.id)
        keep = None
        if remaining is not None:
            if getattr(remaining, "id", None) != trade.id:
                raise ValueError(f"the rest of position {trade.id} came with another id "
                                 f"({getattr(remaining, 'id', None)!r})")
            qty = _finite(getattr(remaining, "qty", None))
            if qty is not None and qty > 0:
                keep = self._position_row(remaining)
        with self._tx() as db:
            db.execute(_INSERT_TRADE, trade_row)
            db.execute(_INSERT_FILL, fill_row)
            if keep is not None:
                db.execute(_UPSERT_POSITION, keep)
            else:
                db.execute("DELETE FROM positions WHERE id = ?", (trade.id,))

    def positions(self, variant: str | None = None) -> list[Position]:
        """Open positions (qty > 0), oldest first: what the broker's restore() rebuilds its books from. A row
        that cannot be read raises StoreError naming it, because silently dropping an open position would
        lose it."""
        where, params = _where(("variant = ?", variant))
        found: list[tuple[tuple[float, str], Position]] = []
        for pos_id, book, symbol, text in self._rows("SELECT id, variant, symbol, data FROM positions" + where,
                                                     params):
            try:
                pos = _build(Position, _loads_object(text), fixed={"id": pos_id, "variant": book, "symbol": symbol})
                key = (float(pos.opened_at), pos.id)
                still_open = float(pos.qty) > 0
            except (TypeError, ValueError, OverflowError) as exc:
                raise StoreError(f"position {pos_id} in {self.path} cannot be restored ({exc}); fix or remove "
                                 "that row before the desk starts") from exc
            if still_open:
                found.append((key, pos))
        found.sort(key=lambda item: item[0])
        return [pos for _key, pos in found]

    # ------------------------------------------------------------------------------------ trades

    def trades(self, variant=None, since=None, until=None) -> list[ClosedTrade]:
        """Closed pieces with since <= closed_at < until, ordered by close time, then piece, then id."""
        where, params = _where(("variant = ?", variant), ("closed_at >= ?", _bound(since, "since")),
                               ("closed_at < ?", _bound(until, "until")))
        out: list[ClosedTrade] = []
        for trade_id, piece, book, symbol, closed_at, net, text in self._rows(
                "SELECT id, piece, variant, symbol, closed_at, net, data FROM trades" + where
                + " ORDER BY closed_at, piece, id", params):
            try:
                out.append(_build(ClosedTrade, _loads_object(text),
                                  fixed={"id": trade_id, "piece": piece, "variant": book, "symbol": symbol},
                                  fallback={"closed_at": closed_at, "net": net}))
            except (TypeError, ValueError) as exc:
                raise StoreError(f"trade {trade_id} piece {piece} in {self.path} cannot be read ({exc})") from exc
        return out

    def update_trade_meta(self, trade_id: str, piece: int, meta: dict) -> None:
        """Merge keys into a stored piece's meta (a post-exit excursion, for example). A piece that is not
        stored is left alone."""
        self._writable()
        patch = _digest(dict(meta))
        with self._tx() as db:
            row = db.execute("SELECT data FROM trades WHERE id = ? AND piece = ?", (trade_id, piece)).fetchone()
            if row is None:
                return
            try:
                data = _loads_object(row[0])
            except ValueError as exc:
                raise StoreError(f"trade {trade_id} piece {piece} in {self.path} cannot be read ({exc})") from exc
            current = data.get("meta")
            data["meta"] = {**(current if isinstance(current, dict) else {}), **patch}
            db.execute("UPDATE trades SET data = ? WHERE id = ? AND piece = ?", (_dumps(data), trade_id, piece))

    def realized(self, variant: str) -> float:
        """The sum of a book's closed-piece nets, exactly rounded so the order of the rows never matters."""
        return math.fsum(row[0] for row in self._rows("SELECT net FROM trades WHERE variant = ?", (variant,)))

    def record_funding(self, ts, variant, position_id, symbol, rate, payment, pos: Position, *,
                       closed: tuple[ClosedTrade, dict] | None = None) -> None:
        """A funding payment and the position it moved, in one transaction: the position's funding_ts is saved
        with the payment, so a replayed settlement is never paid twice.

        With `closed`, the (piece, fill) of the liquidation that payment caused, the same transaction writes
        the payment, the closed piece and its fill and deletes the position, so the payment and the
        liquidation land together or not at all. The payment is a plain insert into funding: the piece's
        write (an upsert by id and piece, as in close_position) never touches it."""
        self._writable()
        when, paid = _finite(ts), _finite(payment)
        if when is None:
            raise ValueError(f"the funding payment of {position_id} has no usable settlement time")
        if paid is None:
            raise ValueError(f"the funding payment of {position_id} at {ts!r} is not a usable number")
        if getattr(pos, "id", None) != position_id:
            raise ValueError(f"funding for {position_id} came with position {getattr(pos, 'id', None)!r}")
        funding_row = (when, _text(variant) or "", position_id, _text(symbol) or "", _finite(rate), paid)
        if closed is None:
            row = self._position_row(pos)
            with self._tx() as db:
                db.execute(_UPSERT_POSITION, row)
                db.execute(_INSERT_FUNDING, funding_row)
            return
        if not isinstance(closed, (tuple, list)) or len(closed) != 2:
            raise ValueError(f"the liquidation of {position_id} must come as its (piece, fill) pair")
        trade, fill = closed
        if getattr(trade, "id", None) != position_id:
            raise ValueError(f"the liquidation of {position_id} came with a piece of {getattr(trade, 'id', None)!r}")
        trade_row, fill_row = _trade_row(trade), _fill_row(fill, position_id)
        with self._tx() as db:
            db.execute(_INSERT_FUNDING, funding_row)
            db.execute(_INSERT_TRADE, trade_row)
            db.execute(_INSERT_FILL, fill_row)
            db.execute("DELETE FROM positions WHERE id = ?", (position_id,))

    # ------------------------------------------------------------------------------------ journals

    def record_decision(self, d: Decision) -> None:
        """One decision (enter or skip) in the journal, with any setup inside it as a JSON digest."""
        self._writable()
        when = _finite(d.ts)
        if when is None:
            raise ValueError(f"a {d.symbol} decision has no usable time")
        row = (when, _text(d.variant) or "", _text(d.symbol) or "", _text(d.action) or "", _text(d.code),
               _text(d.trigger_id), _dumps(_digest(d)))
        with self._tx() as db:
            db.execute("INSERT INTO decisions (ts, variant, symbol, action, code, trigger_id, data) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?)", row)

    def decisions(self, since=None, variant=None, limit=500) -> list[Decision]:
        """The newest `limit` decisions (None = all) with ts >= since, returned oldest first. An unreadable row
        is skipped with a warning: the journal informs the desk, it never blocks it."""
        where, params = _where(("ts >= ?", _bound(since, "since")), ("variant = ?", variant))
        sql = ("SELECT ts, variant, symbol, action, code, trigger_id, data FROM decisions" + where
               + " ORDER BY ts DESC, rowid DESC")
        if limit is not None:
            sql += " LIMIT ?"
            params.append(max(0, int(limit)))
        out: list[Decision] = []
        bad = 0
        for ts, book, symbol, action, code, trigger_id, text in reversed(self._rows(sql, params)):
            try:
                decision = _build(Decision, _loads_object(text),
                                  fallback={"ts": ts, "variant": book, "symbol": symbol, "action": action,
                                            "code": code or "", "trigger_id": trigger_id or ""})
            except (TypeError, ValueError):
                bad += 1
                continue
            if decision.plan is not None and not isinstance(decision.plan, Plan):
                decision.plan = self._plan(decision.plan)
            out.append(decision)
        if bad:
            log.warning("perps store %s: skipped %d unreadable decision row(s)", self.path, bad)
        return out

    def _plan(self, data: Any) -> Plan | None:
        try:
            if not isinstance(data, Mapping):
                raise ValueError("not a JSON object")
            return _build(Plan, data)
        except (TypeError, ValueError) as exc:
            log.warning("perps store %s: a journaled plan no longer reads (%s); shown without it", self.path, exc)
            return None

    def record_shadow(self, o: ShadowOutcome) -> None:
        """One shadow outcome (a setup traded on paper for every filter's verdict), as a JSON digest."""
        self._writable()
        when = _finite(o.ts)
        if when is None:
            raise ValueError(f"the shadow outcome of {o.trigger_id} has no usable time")
        row = (when, _text(o.trigger_id), _text(o.symbol), _finite(o.closed_at), _dumps(_digest(o)))
        with self._tx() as db:
            db.execute("INSERT INTO shadow (ts, trigger_id, symbol, closed_at, data) VALUES (?, ?, ?, ?, ?)", row)

    def shadow(self, since=None) -> list[ShadowOutcome]:
        """Shadow outcomes with ts >= since, oldest first; unreadable rows are skipped with a warning."""
        where, params = _where(("ts >= ?", _bound(since, "since")))
        out: list[ShadowOutcome] = []
        bad = 0
        for ts, trigger_id, symbol, text in self._rows(
                "SELECT ts, trigger_id, symbol, data FROM shadow" + where + " ORDER BY ts, rowid", params):
            try:
                out.append(_build(ShadowOutcome, _loads_object(text),
                                  fallback={"ts": ts, "trigger_id": trigger_id, "symbol": symbol}))
            except (TypeError, ValueError):
                bad += 1
        if bad:
            log.warning("perps store %s: skipped %d unreadable shadow row(s)", self.path, bad)
        return out

    # ------------------------------------------------------------------------------------ equity and market data

    def record_equity(self, ts, variant, equity, realized, unrealized, open_positions) -> None:
        """One equity sample. An unknown equity (a stale mark makes it None) is skipped, never stored as 0."""
        self._writable()
        when, value = _finite(ts), _finite(equity)
        if when is None or value is None:
            return
        with self._tx() as db:
            db.execute("INSERT INTO equity (ts, variant, equity, realized, unrealized, open_positions) "
                       "VALUES (?, ?, ?, ?, ?, ?)",
                       (when, _text(variant) or "", value, _finite(realized), _finite(unrealized),
                        _whole(open_positions)))

    def equity_series(self, variant: str, since: float | None = None) -> list[tuple[float, float]]:
        """(ts, equity) samples of one book with ts >= since, oldest first."""
        where, params = _where(("variant = ?", variant), ("ts >= ?", _bound(since, "since")))
        return [(ts, value) for ts, value in self._rows("SELECT ts, equity FROM equity" + where
                                                        + " ORDER BY ts, rowid", params)]

    def record_ctx(self, ctx: MarketCtx) -> None:
        """Keep one context sample per symbol per UTC minute. The latest by time wins, so an older sample that
        arrives late never replaces a newer one. Unusable numbers are stored as unknown; a sample without a
        usable time is skipped."""
        self._writable()
        when, symbol = _epoch(ctx.ts), _text(ctx.symbol)
        if when is None or not symbol:
            return
        row = (symbol, _minute(when), when, _clean(ctx.source, NAME_LIMIT), _positive(ctx.mark), _positive(ctx.index),
               _positive(ctx.mid), _finite(ctx.funding_rate), _positive(ctx.funding_interval_h),
               _nonneg(ctx.open_interest), _nonneg(ctx.day_volume_usd))
        with self._tx() as db:
            db.execute(_UPSERT_CTX, row)

    def ctx_series(self, symbol: str, since: float) -> list[MarketCtx]:
        """The stored context samples of a symbol with ts >= since, oldest first."""
        bound = _bound(since, "since")
        where, params = _where(("symbol = ?", symbol), ("minute >= ?", None if bound is None else _minute(bound)),
                               ("ts >= ?", bound))
        rows = self._rows("SELECT symbol, ts, source, mark, index_px, mid, funding_rate, funding_interval_h, "
                          "open_interest, day_volume_usd FROM ctx" + where + " ORDER BY minute", params)
        return [MarketCtx(symbol=row[0], ts=row[1], source=row[2], mark=row[3], index=row[4], mid=row[5],
                          funding_rate=row[6], funding_interval_h=row[7], open_interest=row[8],
                          day_volume_usd=row[9]) for row in rows]

    def record_settlement(self, symbol, ts, rate, interval_h, source, estimated: bool) -> None:
        """One funding settlement, or an estimate of one. Recording the same time again replaces the row,
        except that an estimate never replaces a venue's settled rate. A settlement without a usable time,
        rate or interval is skipped."""
        self._writable()
        when, value, hours, name = _epoch(ts), _finite(rate), _positive(interval_h), _text(symbol)
        if when is None or value is None or hours is None or not name:
            return
        with self._tx() as db:
            db.execute(_UPSERT_SETTLEMENT, (name, when, value, hours, _clean(source, NAME_LIMIT), 1 if estimated else 0))

    def settlements(self, symbol: str, since: float) -> list[tuple[float, float, float]]:
        """(ts, rate, interval_h) of a symbol's settlements with ts >= since, oldest first."""
        where, params = _where(("symbol = ?", symbol), ("ts >= ?", _bound(since, "since")))
        return [(ts, rate, hours) for ts, rate, hours in self._rows(
            "SELECT ts, rate, interval_h FROM settlements" + where + " ORDER BY ts", params)]

    def save_bars(self, symbol: str, tf: str, bars: Sequence[Bar]) -> None:
        """Save closed bars; a bar already stored for (symbol, tf, t) is replaced. A bar still forming or with
        unusable prices is skipped; an unusable taker-buy volume or trade count is stored as unknown."""
        self._writable()
        if not isinstance(symbol, str) or not isinstance(tf, str):
            raise TypeError("save_bars needs the symbol and timeframe as text")
        rows = [row for row in (_bar_row(symbol, tf, bar) for bar in bars) if row is not None]
        skipped = len(bars) - len(rows) if isinstance(bars, Sequence) else 0
        if skipped:
            log.debug("perps store: skipped %d unusable %s %s bar(s)", skipped, symbol, tf)
        if rows:
            with self._tx() as db:
                db.executemany(_INSERT_BAR, rows)

    def bars(self, symbol: str, tf: str, since: float | None = None, src: str | None = None) -> list[Bar]:
        """Stored bars of one symbol and timeframe with t >= since (and only venue `src` when given), oldest
        first. Every stored bar is closed."""
        where, params = _where(("symbol = ?", symbol), ("tf = ?", tf), ("t >= ?", _bound(since, "since")),
                               ("src = ?", src))
        return [Bar(t=t, o=o, h=h, l=l, c=c, v=v, buy_v=buy_v, n=n, closed=True, src=venue)
                for t, o, h, l, c, v, buy_v, n, venue in self._rows(
                    "SELECT t, o, h, l, c, v, buy_v, n, src FROM bars" + where + " ORDER BY t", params)]

    # ------------------------------------------------------------------------------------ feed status and kv

    def set_feed_status(self, st: FeedStatus) -> None:
        """Upsert one feed's state by (source, kind, symbol): a per-symbol feed keeps one row per symbol, a
        whole-source row has symbol "". Venue text is cleaned and length-limited before it can reach a
        report or Telegram."""
        self._writable()
        row = (_clean(st.source, NAME_LIMIT), _clean(st.kind, NAME_LIMIT),
               _clean(getattr(st, "symbol", ""), NAME_LIMIT), 1 if st.ok else 0, _finite(st.last_ts),
               _clean(st.detail, DETAIL_LIMIT))
        with self._tx() as db:
            db.execute(_UPSERT_FEED, row)

    def feed_statuses(self) -> list[FeedStatus]:
        """Every feed's last state, by source, kind, then symbol (the whole-source row first)."""
        return [FeedStatus(source=source, kind=kind, ok=bool(ok), last_ts=last_ts, detail=detail or "",
                           symbol=symbol or "")
                for source, kind, symbol, ok, last_ts, detail in self._rows(
                    "SELECT source, kind, symbol, ok, last_ts, detail FROM feed_status ORDER BY source, kind, symbol")]

    def put(self, key: str, value) -> None:
        """Store a JSON value under key, replacing any earlier one. A value JSON cannot hold raises TypeError."""
        self._writable()
        row = (_kv_key(key), _dumps(value))
        with self._tx() as db:
            db.execute(_UPSERT_KV, row)

    def get(self, key: str, default=None):
        """The JSON value under key (a stored null is a value); default when there is none or it no longer
        reads."""
        rows = self._rows("SELECT value FROM kv WHERE key = ?", (key,))
        if not rows:
            return default
        try:
            return json.loads(rows[0][0])
        except ValueError:
            log.warning("perps store %s: the value under %r is not valid JSON; using the default", self.path, key)
            return default

    def put_many(self, items: Mapping[str, object]) -> None:
        """Several keys in one transaction: all of them land or none. Every value is encoded before the write
        starts, so a value JSON cannot hold changes nothing."""
        self._writable()
        if not isinstance(items, Mapping):
            raise TypeError("put_many needs a dict of key -> JSON value")
        rows = [(_kv_key(key), _dumps(value)) for key, value in items.items()]
        if rows:
            with self._tx() as db:
                db.executemany(_UPSERT_KV, rows)

    # ------------------------------------------------------------------------------------ a clean start

    def has_record(self) -> bool:
        """Whether the accounts have left anything here: a position, a trade, a fill, a decision or an account
        value. What the market left (bars, context, funding rates, feed states) and the notes under kv are no
        record of them."""
        return any(self._rows(f"SELECT 1 FROM {table} LIMIT 1") for table in _RECORD_TABLES)

    def copy_to(self, path: str | Path) -> None:
        """A whole copy of the store as a file of its own, taken in one read (VACUUM INTO), so nothing written
        meanwhile can tear it. Missing folders are made. A file that is already there is never written over,
        and a copy that fails leaves no half-written file behind. Raises StoreError."""
        target = Path(path)
        if os.path.lexists(target):
            raise StoreError(f"{target} already exists: a copy of {self.path} never writes over a file")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with self._lock:
                self._conn().execute("VACUUM INTO ?", (os.fspath(target),))
        except (OSError, sqlite3.Error) as exc:
            with contextlib.suppress(OSError):
                target.unlink()
            raise StoreError(f"cannot copy {self.path} to {target}: {exc}") from exc

    def start_over(self, items: Mapping[str, object], keep: Callable[[str], bool] | None = None) -> None:
        """The accounts start over, in one transaction: every table they write is emptied (those has_record()
        looks at), every note under kv goes except the keys `keep` says yes to, and `items` are left under
        kv. All of it lands or nothing changes. What the market left (bars, ctx, funding rates, feed states)
        stays, so the next start loads its history as after any restart. Nothing is copied here: the caller
        has put the record away first (copy_to)."""
        self._writable()
        if not isinstance(items, Mapping):
            raise TypeError("start_over needs a dict of key -> JSON value")
        rows = [(_kv_key(key), _dumps(value)) for key, value in items.items()]
        with self._tx() as db:
            for table in _RECORD_TABLES:
                db.execute(f"DELETE FROM {table}")
            gone = [(key,) for (key,) in db.execute("SELECT key FROM kv").fetchall()
                    if keep is None or not keep(key)]
            db.executemany("DELETE FROM kv WHERE key = ?", gone)
            db.executemany(_UPSERT_KV, rows)

    # ------------------------------------------------------------------------------------ retention

    def prune(self, now: float, retention_days: dict, batch: int = 5000) -> int:
        """Delete at most `batch` expired rows and return how many, so the caller repeats until it returns 0
        and can yield between calls. Each call ends with a passive WAL checkpoint. A row expires when it is
        strictly older than its kind's retention (decisions, bars_1m, ctx, other); positions, trades, 1d bars,
        feed status and kv are never pruned."""
        self._writable()
        if isinstance(batch, bool) or not isinstance(batch, int) or batch < 1:
            raise ValueError(f"batch must be a whole number of rows >= 1, not {batch!r}")
        moment = _epoch(now)        # a clock in milliseconds would make every row look years old
        if moment is None:
            raise ValueError(f"now must be an epoch time in seconds, not {now!r}")
        cutoffs = {key: (None if days is None else moment - days * DAY_S)
                   for key, days in _retention(retention_days).items()}
        deleted = 0
        with self._tx() as db:
            for table, where, params in _prune_steps(db, cutoffs):
                left = batch - deleted
                if left <= 0:
                    break
                deleted += db.execute(f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} WHERE {where} "
                                      "LIMIT ?)", (*params, left)).rowcount
        with self._lock:
            self._conn().execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
        return deleted

    def close(self) -> None:
        """Close the connection (a writer's close checkpoints the WAL into the file). Safe to call twice."""
        with self._lock:
            db, self._db = self._db, None
            if db is not None:
                db.close()
