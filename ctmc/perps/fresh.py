"""fresh.py: a setup that starts from nothing (the setting `perps.fresh_start`).

A paper account has no stored balance: it is its starting money plus everything its book has closed, added and
still holds, read back from the store at every start (paper.py, flow_book.py). So "start again at $1,000"
means a store that holds nothing of the accounts. This module makes one, once for each new value of the
setting:

  1. the whole store is copied into data/perps-archive/before-<value>/perps.sqlite, a store of its own that
     the ordinary commands read (`perps report --data-dir data/perps-archive/before-<value> ...`);
  2. the copy is opened and has to hold every trade and every open position, and it is synced to the disk
     with the folders it lies in (SQLite syncs nothing of a file VACUUM INTO writes, and after a power cut
     the emptied store must never be there without its copy);
  3. only then, in one transaction, everything the accounts wrote is emptied (trades, positions, fills,
     decisions, the shadow record, account values, funding paid, and the desk's notes about them) and the
     start is noted under KEY.

Nothing is ever deleted that was not copied first. When a step fails, the store keeps what it held, the reason
is noted under PENDING, and the desk carries on with the accounts as they were: a restart loop on a full disk
would be worse than a late clean start. The next start tries again.

What stays is what the market left: the saved candles, context and funding rates, the venue they came from
and the day files the "follow the buyers" ranking reads (is_market). So the start that follows loads its
history from the store, as after any restart, and trades from its first minute.

What goes with the record: the positions that are open. They are paper positions and are closed nowhere; the
archive keeps them as they stood.
"""
from __future__ import annotations

import contextlib
import itertools
import logging
import os
import shutil
import sqlite3
from pathlib import Path
from typing import Any

from ctmc.perps.config import FRESH_MARK as MARK      # the setting's value: it becomes a folder name
from ctmc.perps.store import PerpsStore, StoreError

log = logging.getLogger(__name__)

KEY = "perps_fresh_start"            # {"mark", "at", "archive", "trades", "open"}: the last clean start made
PENDING = "perps_fresh_pending"      # {"mark", "at", "why"}: a clean start that could not be made
ARCHIVE_DIR = "perps-archive"        # beside the store, in the data folder
ARCHIVE_NAME = "perps.sqlite"        # the store's own file name, so an archive folder is a data folder to read
# The notes under kv that hold market data, not the accounts: the bar venue (engine.py), the dollars each coin
# traded a day (flow_desk.py) and the day files and funding of the ranking (flow_data.py). Every other note goes
# with the record, also one that is added later and that nobody listed here.
MARKET_KEYS = frozenset({"perps_venue", "flow_usd"})
MARKET_PREFIXES = ("flow_days:", "flow_funding:")
_SPARE = 64 * 1024 * 1024            # bytes that must stay free on the disk beside the copy
_MB = 1024 * 1024


def is_market(key: str) -> bool:
    """Whether a note under kv holds market data and so stays through a clean start."""
    return key in MARKET_KEYS or key.startswith(MARKET_PREFIXES)


def start_fresh(store: PerpsStore, data_dir: str | Path, mark: str | None, now: float) -> dict[str, Any] | None:
    """Put the record so far away and empty what the accounts wrote, once for `mark`.

    None when there is nothing to do: no mark, or this mark's start was made before. Otherwise what was done,
    as it is noted under KEY ({"mark", "at", "archive", "trades", "open"}; archive is None for a store that
    held no record), or, with "why", what could not be done and is noted under PENDING. Raises ValueError for
    a mark that is no plain word; config.py refuses those before the desk starts.
    """
    if not mark:
        return None
    if not isinstance(mark, str) or not MARK.fullmatch(mark):
        raise ValueError(f"fresh start {mark!r}: a mark is a short plain word such as \"08\"")
    made = store.get(KEY)
    if isinstance(made, dict) and made.get("mark") == mark:
        return None
    at = float(now)
    if not store.has_record():                      # a first start: nothing to put away
        done = {"mark": mark, "at": at, "archive": None, "trades": 0, "open": 0}
        store.put(KEY, done)
        return done

    root = Path(data_dir) / ARCHIVE_DIR
    part: Path | None = None
    final: Path | None = None
    try:
        trades, held = len(store.trades()), len(store.positions())
        _room(store, Path(data_dir))
        folder = _free_folder(root, mark)
        part = folder / f"{ARCHIVE_NAME}.part"
        _drop(part)                                 # what a start that was cut off left behind
        store.copy_to(part)
        _check(part, trades, held)
        _sync(part)
        os.replace(part, folder / ARCHIVE_NAME)
        final = folder / ARCHIVE_NAME
        for named_in in (folder, root, Path(data_dir)):
            _sync(named_in, folder=True)            # the names the copy is found under
        done = {"mark": mark, "at": at, "archive": f"{ARCHIVE_DIR}/{folder.name}", "trades": trades, "open": held}
        store.start_over({KEY: done}, keep=is_market)
    except (StoreError, sqlite3.Error, OSError) as exc:
        for file in (part, final):                  # only files this call wrote: _free_folder saw neither
            _drop(file)
        if part is not None:
            for folder in (part.parent, root):
                with contextlib.suppress(OSError):
                    folder.rmdir()                  # only an empty folder goes
        pending = {"mark": mark, "at": at, "why": str(exc) or type(exc).__name__}
        with contextlib.suppress(StoreError, sqlite3.Error):
            store.put(PENDING, pending)
        log.error("perps: the fresh start %s could not be made (%s). Nothing was emptied: the accounts carry on "
                  "as they were, and the next start tries again", mark, pending["why"])
        return pending
    log.warning("perps: fresh start %s. The record so far (closed trades: %d, open positions: %d) is kept in %s; "
                "every account starts again from its starting money", mark, trades, held, final.parent)
    return done


def _room(store: PerpsStore, data_dir: Path) -> None:
    """The copy is at most as large as the store and its log; refuse to start one the disk cannot hold."""
    file = Path(store.path)
    need = _size(file) + _size(Path(f"{file}-wal")) + _SPARE
    free = shutil.disk_usage(data_dir).free
    if free < need:
        raise StoreError(f"too little disk for a copy of the record: {free // _MB} MB free, "
                         f"{need // _MB} MB needed")


def _size(file: Path) -> int:
    try:
        return file.stat().st_size
    except OSError:
        return 0


def _free_folder(root: Path, mark: str) -> Path:
    """The first of before-<mark>, before-<mark>-2, ... that holds no archive: one that is there, from this
    mark used before or from a start cut off after its copy, is never written over."""
    for n in itertools.count(1):
        folder = root / (f"before-{mark}" if n == 1 else f"before-{mark}-{n}")
        if not os.path.lexists(folder / ARCHIVE_NAME):
            return folder
    raise AssertionError("unreachable")             # pragma: no cover


def _check(copy: Path, trades: int, held: int) -> None:
    """The copy has to open as a store and hold every trade and open position; raises StoreError."""
    old = PerpsStore(copy, readonly=True)
    try:
        found = (len(old.trades()), len(old.positions()))
    finally:
        old.close()
    if found != (trades, held):
        raise StoreError(f"the copy of the record holds {found[0]} trades and {found[1]} open positions, "
                         f"the store {trades} and {held}")


def _sync(path: Path, *, folder: bool = False) -> None:
    """Have the disk itself hold a file, or the names in a folder; raises OSError. Windows cannot open a folder
    to sync it and keeps its names safe without."""
    if folder and os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY if folder else os.O_RDWR)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _drop(file: Path | None) -> None:
    """Remove a file this module wrote and what SQLite may have left beside it."""
    if file is None:
        return
    for name in (file, *(Path(f"{file}{tail}") for tail in ("-journal", "-wal", "-shm"))):
        with contextlib.suppress(OSError):
            name.unlink()
