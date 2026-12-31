"""store.py: data/perps.sqlite, the desk's persistence (docs/PERPS_SPEC.md 6.12).

Every file lives under tmp_path or in memory. A file the store refuses is compared byte for byte
before and after, because the promise is that such a file is never altered. Helper connections use
the real sqlite3.connect captured at import time, so the tests that trace the store's own SQL see
only the store's statements.
"""
from __future__ import annotations

import dataclasses
import inspect
import json
import math
import re
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ctmc.perps import models
from ctmc.perps import store as store_mod
from ctmc.perps.config import PERPS_DEFAULTS
from ctmc.perps.models import (Bar, ClosedTrade, Decision, FeedStatus, MarketCtx, Plan, Position, Setup,
                               ShadowOutcome)
from ctmc.perps.store import PerpsStore, StoreError

REAL_CONNECT = sqlite3.connect
DAY = 86400
T0 = 1_735_689_600                   # 2025-01-01 00:00:00 UTC
NOW = 1_767_225_600.0                # 2026-01-01 00:00:00 UTC
RETENTION = dict(PERPS_DEFAULTS["retention_days"])     # decisions 90, bars_1m 120, ctx 120, other 400
SPEC_TABLES = {"positions", "trades", "fills", "decisions", "shadow", "equity", "funding", "settlements",
               "ctx", "bars", "feed_status", "kv"}
SPEC_INDEXES = {("trades", ("variant", "closed_at")), ("decisions", ("ts",)), ("decisions", ("variant", "ts")),
                ("equity", ("variant", "ts")), ("fills", ("position_id",)), ("funding", ("position_id",)),
                ("shadow", ("ts",))}
# Anything that could change a file: the store must run none of these on a file it has not accepted.
WRITES = re.compile(r"journal_mode|synchronous|user_version\s*=|wal_checkpoint|busy_timeout\s*=|"
                    r"\b(CREATE|INSERT|UPDATE|DELETE|REPLACE|DROP|ALTER|BEGIN|VACUUM)\b", re.IGNORECASE)

SPEC_SIGNATURES = {
    "__init__": ("path", "readonly"),
    "open_position": ("pos", "fill"),
    "update_position": ("pos",),
    "close_position": ("trade", "fill", "remaining"),
    "positions": ("variant",),
    "trades": ("variant", "since", "until"),
    "update_trade_meta": ("trade_id", "piece", "meta"),
    "realized": ("variant",),
    "record_funding": ("ts", "variant", "position_id", "symbol", "rate", "payment", "pos", "closed"),
    "record_decision": ("d",),
    "decisions": ("since", "variant", "limit"),
    "record_shadow": ("o",),
    "shadow": ("since",),
    "record_equity": ("ts", "variant", "equity", "realized", "unrealized", "open_positions"),
    "equity_series": ("variant", "since"),
    "record_ctx": ("ctx",),
    "ctx_series": ("symbol", "since"),
    "record_settlement": ("symbol", "ts", "rate", "interval_h", "source", "estimated"),
    "settlements": ("symbol", "since"),
    "save_bars": ("symbol", "tf", "bars"),
    "bars": ("symbol", "tf", "since", "src"),
    "set_feed_status": ("st",),
    "feed_statuses": (),
    "put": ("key", "value"),
    "get": ("key", "default"),
    "put_many": ("items",),
    "prune": ("now", "retention_days", "batch"),
    "close": (),
}
SPEC_DEFAULTS = {("__init__", "path"): ":memory:", ("__init__", "readonly"): False,
                 ("positions", "variant"): None, ("trades", "variant"): None, ("trades", "since"): None,
                 ("trades", "until"): None, ("decisions", "since"): None, ("decisions", "variant"): None,
                 ("decisions", "limit"): 500, ("shadow", "since"): None, ("equity_series", "since"): None,
                 ("bars", "since"): None, ("bars", "src"): None, ("get", "default"): None,
                 ("prune", "batch"): 5000,
                 ("close_position", "remaining"): None,     # the task text writes remaining=None
                 ("record_funding", "closed"): None}        # keyword-only: a funding liquidation's piece and fill


# ---------------------------------------------------------------- helpers

def ro_conn(path: Path) -> sqlite3.Connection:
    """A plain read-only connection, to look inside a file without changing it."""
    return REAL_CONNECT(path.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None)


def query(path: Path, sql: str, params: tuple = ()) -> list[tuple]:
    db = ro_conn(path)
    try:
        return db.execute(sql, params).fetchall()
    finally:
        db.close()


def folder(path: Path) -> dict[str, bytes]:
    """Every file in a folder with its bytes: the before and after picture of a refused file."""
    return {p.name: p.read_bytes() for p in sorted(path.iterdir()) if p.is_file()}


def make_pos(**kw) -> Position:
    fields = dict(id="base-BTC-1735689600000", variant="base", symbol="BTC", side="long", opened_at=float(T0),
                  entry=94_000.5, qty=0.02, leverage=10.0, margin=188.01, stop=93_400.0, initial_stop=93_400.0,
                  liq_price=85_100.0, r_usd=15.0, r_dist=600.5, score=66.0, kind="breakout",
                  trigger_id="BTC-long-breakout-94000", venue="binance",
                  meta={"cost_usd": 2.1, "cost_r": 0.14, "cap": 15.0, "basis": "15m", "level": 94_000.0,
                        "target": None})
    fields.update(kw)
    return Position(**fields)


def make_trade(p: Position, piece: int = 1, closed_at: float | None = None, net: float = -15.2,
               partial: bool = False, reason: str = "stop_initial", **kw) -> ClosedTrade:
    fields = dict(id=p.id, variant=p.variant, symbol=p.symbol, side=p.side, opened_at=p.opened_at,
                  closed_at=float(T0 + 3600) if closed_at is None else closed_at, entry=p.entry, exit=p.stop,
                  qty=p.qty, leverage=p.leverage, margin=p.margin, gross=-12.01, fees=1.9, funding=0.29, net=net,
                  r_multiple=net / p.r_usd, reason=reason, score=p.score, kind=p.kind, mfe_r=0.4, mae_r=-1.0,
                  partial=partial, piece=piece, trigger_id=p.trigger_id, meta={"r_usd": p.r_usd, "cost_usd": 2.1})
    fields.update(kw)
    return ClosedTrade(**fields)


def make_fill(p: Position, seq: int, ts: float, kind: str, px: float, qty: float, fee: float,
              reason: str = "") -> dict:
    return {"id": f"{p.id}:{seq}", "ts": ts, "variant": p.variant, "symbol": p.symbol, "side": p.side,
            "kind": kind, "px": px, "qty": qty, "fee": fee, "reason": reason}


def make_setup(**kw) -> Setup:
    fields = dict(symbol="ETH", side="long", ts=NOW, kind="breakout", trigger_id="ETH-long-breakout-3500.0",
                  score=71.0, entry=3510.0, stop=3480.0, stops={"15m": 3480.0, "5m": 3495.0}, target=None,
                  room_r={"15m": math.inf, "5m": math.inf}, level=3500.0, level_kind="donchian", atr=12.5,
                  coverage=1.0, components={"trend": 0.8, "setup": 0.7}, reasons=["broke the 4h high"],
                  blockers={}, features={"volume_z": 1.4})
    fields.update(kw)
    return Setup(**fields)


def make_shadow(ts: float = float(T0), **kw) -> ShadowOutcome:
    fields = dict(trigger_id="SOL-short-reclaim-180.5", symbol="SOL", side="short", kind="reclaim", ts=ts,
                  score=63.0, opened_at=ts + 1.0, closed_at=ts + 5400.0, entry=180.48, exit=178.9, net_r=0.71,
                  reason="time", mfe_r=1.2, mae_r=-0.3, blockers=["regime"],
                  verdicts={"base": "regime", "loose": ""}, components={"trend": 0.6, "setup": 0.7},
                  features={"books": {"loose": {"cost_r": 0.2, "leverage": 10, "cap": 15.0}},
                            "news_count_1h": 2, "fed_cut_next": None})
    fields.update(kw)
    return ShadowOutcome(**fields)


def foreign_file(path: Path, version: int = 0, wal: bool = False) -> Path:
    """A SQLite file another tool made (an earlier tester's perps.sqlite): its own table and row."""
    db = REAL_CONNECT(path, isolation_level=None)
    if wal:
        db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE positions (token TEXT PRIMARY KEY, qty REAL, opened REAL)")
    db.execute("INSERT INTO positions VALUES ('TOKEN_A', 1.5, 1700000000.0)")
    if version:
        db.execute(f"PRAGMA user_version = {version}")
    db.close()
    return path


def crashed_wal_file(tmp_path: Path, dest: Path, name: str) -> Path:
    """Another tool's WAL-mode file exactly as a crash leaves it in `dest`: the main file is only the blank
    first page (on its own it reads as an empty database) and its table and row are still in the -wal."""
    live = tmp_path / "live"
    live.mkdir(exist_ok=True)
    dest.mkdir(exist_ok=True)
    src = live / name
    other = REAL_CONNECT(src, isolation_level=None)
    other.execute("PRAGMA journal_mode=WAL")
    other.execute("PRAGMA wal_autocheckpoint=0")
    other.execute("CREATE TABLE positions (token TEXT, qty REAL)")
    other.execute("INSERT INTO positions VALUES ('TOKEN_A', 1.0)")
    for suffix in ("", "-wal", "-shm"):
        shutil.copyfile(f"{src}{suffix}", dest / f"{name}{suffix}")
    other.close()
    return dest / name


def refuse_inserts(store: PerpsStore, table: str, when: str = "") -> None:
    """Make inserts into `table` fail inside the store's own connection. A TEMP trigger lives only in
    that connection (never in the file), so this proves a write is all or nothing."""
    cond = f" WHEN {when}" if when else ""
    store._db.execute(f"CREATE TEMP TRIGGER refuse_{table} BEFORE INSERT ON main.{table}{cond} "
                      f"BEGIN SELECT RAISE(ABORT, 'refused for the test'); END")


@pytest.fixture
def traced(monkeypatch):
    """Every sqlite3.connect() the store makes (args, kwargs) and every statement it runs."""
    calls: list[tuple[tuple, dict]] = []
    statements: list[str] = []

    def connect(*args, **kwargs):
        calls.append((args, kwargs))
        db = REAL_CONNECT(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(store_mod.sqlite3, "connect", connect)
    return calls, statements


def database_arg(call: tuple[tuple, dict]) -> str:
    args, kwargs = call
    return str(args[0] if args else kwargs["database"])


# ---------------------------------------------------------------- the contract itself

def test_store_error_is_the_one_class_from_models():
    assert StoreError is models.StoreError
    assert store_mod.StoreError is models.StoreError


def test_public_methods_have_the_spec_signatures():
    for name, params in SPEC_SIGNATURES.items():
        sig = inspect.signature(getattr(PerpsStore, name))
        assert tuple(sig.parameters)[1:] == params, name
        for param in params:
            default = sig.parameters[param].default
            if (name, param) in SPEC_DEFAULTS:
                assert default == SPEC_DEFAULTS[(name, param)] and type(default) is type(SPEC_DEFAULTS[(name, param)])
            else:
                assert default is inspect.Parameter.empty, f"{name}({param}) has no default in the spec"


# ---------------------------------------------------------------- schema and versions

def test_a_new_file_gets_the_spec_schema_at_version_2(tmp_path):
    path = tmp_path / "perps.sqlite"
    PerpsStore(path).close()
    assert query(path, "PRAGMA user_version") == [(2,)]
    assert query(path, "PRAGMA journal_mode") == [("wal",)]
    assert {r[0] for r in query(path, "SELECT name FROM sqlite_master WHERE type = 'table'")} == SPEC_TABLES
    found = set()
    for table in SPEC_TABLES:
        for _seq, index, _unique, origin, _partial in query(path, f"PRAGMA index_list({table})"):
            if origin == "c":                                  # made by CREATE INDEX, not by a key
                found.add((table, tuple(r[2] for r in query(path, f"PRAGMA index_info({index})"))))
    assert found == SPEC_INDEXES

    def cols(table):
        return [r[1] for r in query(path, f"PRAGMA table_info({table})")]

    def key(table):
        return [r[1] for r in sorted(query(path, f"PRAGMA table_info({table})"), key=lambda r: r[5]) if r[5]]

    assert cols("positions") == ["id", "variant", "symbol", "data", "updated_at"]
    assert cols("bars") == ["symbol", "tf", "t", "src", "o", "h", "l", "c", "v", "buy_v", "n"]
    assert {"id", "piece", "variant", "symbol", "closed_at", "data"} <= set(cols("trades"))
    assert {"id", "position_id"} <= set(cols("fills"))
    assert cols("feed_status") == ["source", "kind", "symbol", "ok", "last_ts", "detail"]
    assert (key("positions"), key("trades"), key("fills"), key("bars"), key("feed_status"), key("kv")) == (
        ["id"], ["id", "piece"], ["id"], ["symbol", "tf", "t"], ["source", "kind", "symbol"], ["key"])


def test_reopening_a_version_2_file_keeps_everything(tmp_path):
    path = tmp_path / "perps.sqlite"
    with PerpsStore(path) as s:
        s.put("perps_last_bar", {"BTC": T0})
        s.open_position(make_pos(), make_fill(make_pos(), 0, float(T0), "entry", 94_000.5, 0.02, 0.94))
    again = PerpsStore(path)
    assert again.get("perps_last_bar") == {"BTC": T0}
    assert again.positions() == [make_pos()]
    assert query(path, "PRAGMA user_version") == [(2,)]


@pytest.mark.parametrize("wal", [False, True])
@pytest.mark.parametrize("readonly", [False, True])
@pytest.mark.parametrize("version", [0, 1, 3, -1])
def test_a_foreign_or_other_version_file_is_refused_and_never_altered(tmp_path, version, readonly, wal):
    # version 0 with tables is a data/perps.sqlite left by an earlier tester
    path = foreign_file(tmp_path / "perps.sqlite", version, wal=wal)
    before = folder(tmp_path)
    with pytest.raises(StoreError, match=re.escape(str(path))):
        PerpsStore(path, readonly=readonly)
    assert folder(tmp_path) == before                       # same bytes, and no -wal or -shm left beside it


@pytest.mark.parametrize("main", ["missing", "empty"])
def test_a_leftover_write_ahead_log_without_its_database_is_never_thrown_away(tmp_path, main):
    # the owner moved a crashed file aside but left its -wal, which holds that file's last commits: SQLite
    # deletes such a log on the first open beside a missing or empty file (even read-only), so the store
    # must refuse before it connects
    live, here = tmp_path / "live", tmp_path / "data"
    live.mkdir()
    here.mkdir()
    other = REAL_CONNECT(live / "perps.sqlite", isolation_level=None)
    other.execute("PRAGMA journal_mode=WAL")
    other.execute("PRAGMA wal_autocheckpoint=0")
    other.execute("CREATE TABLE positions (token TEXT, qty REAL)")
    other.execute("INSERT INTO positions VALUES ('TOKEN_A', 1.0)")
    shutil.copyfile(f"{live / 'perps.sqlite'}-wal", here / "perps.sqlite-wal")
    other.close()
    path = here / "perps.sqlite"
    if main == "empty":
        path.write_bytes(b"")
    before = folder(here)
    for readonly in (False, True):
        with pytest.raises(StoreError, match=re.escape(str(path))):
            PerpsStore(path, readonly=readonly)
    assert folder(here) == before                                   # the log is still there, nothing added
    (here / "perps.sqlite-wal").write_bytes(b"")                    # an empty leftover log holds nothing: fine
    PerpsStore(path).put("k", 1)
    assert query(path, "PRAGMA user_version") == [(2,)]


@pytest.mark.parametrize("readonly", [False, True])
@pytest.mark.parametrize("tables", [True, False])
def test_a_version_2_file_without_our_tables_is_refused_and_never_altered(tmp_path, tables, readonly):
    path = tmp_path / "perps.sqlite"
    if tables:
        foreign_file(path, version=2)
    else:
        db = REAL_CONNECT(path, isolation_level=None)
        db.execute("PRAGMA user_version = 2")
        db.close()
    before = folder(tmp_path)
    with pytest.raises(StoreError, match=re.escape(str(path))):
        PerpsStore(path, readonly=readonly)
    assert folder(tmp_path) == before


@pytest.mark.parametrize("readonly", [False, True])
def test_a_version_2_file_with_the_earlier_feed_status_layout_is_refused_and_never_altered(tmp_path, readonly):
    # feed_status gained a symbol column (one row per symbol for per-symbol feeds); there is no migration,
    # so a development file made before that is refused like any other mismatched layout
    path = tmp_path / "perps.sqlite"
    db = REAL_CONNECT(path, isolation_level=None)
    for table, parts in store_mod._TABLES.items():
        if table == "feed_status":
            parts = ("source TEXT NOT NULL", "kind TEXT NOT NULL", "ok INTEGER NOT NULL", "last_ts REAL",
                     "detail TEXT NOT NULL DEFAULT ''", "PRIMARY KEY (source, kind)")
        db.execute(f"CREATE TABLE {table} ({', '.join(parts)})")
    db.execute("INSERT INTO feed_status VALUES ('binance', 'trades', 1, 1735689600.0, '')")
    db.execute("PRAGMA user_version = 2")
    db.close()
    before = folder(tmp_path)
    with pytest.raises(StoreError, match=r"do not match \(feed_status\)"):
        PerpsStore(path, readonly=readonly)
    assert folder(tmp_path) == before


@pytest.mark.parametrize("readonly", [False, True])
def test_a_file_that_is_not_sqlite_is_refused_and_never_altered(tmp_path, readonly):
    path = tmp_path / "perps.sqlite"
    path.write_bytes(b"not a database, just notes\n" * 200)
    before = folder(tmp_path)
    with pytest.raises(StoreError, match=re.escape(str(path))):
        PerpsStore(path, readonly=readonly)
    assert folder(tmp_path) == before


def test_a_foreign_wal_file_left_by_a_crash_is_refused_and_never_checkpointed(tmp_path):
    # A writer connection that only reads such a file would checkpoint its WAL into it on close.
    live, crashed = tmp_path / "live", tmp_path / "crashed"
    live.mkdir()
    crashed.mkdir()
    src = live / "perps.sqlite"
    other = REAL_CONNECT(src, isolation_level=None)
    other.execute("PRAGMA journal_mode=WAL")
    other.execute("PRAGMA wal_autocheckpoint=0")
    other.execute("CREATE TABLE positions (token TEXT, qty REAL)")
    other.execute("INSERT INTO positions VALUES ('TOKEN_A', 1.0)")
    for suffix in ("", "-wal", "-shm"):                      # the files exactly as a crash leaves them
        shutil.copyfile(f"{src}{suffix}", crashed / f"perps.sqlite{suffix}")
    other.close()
    path, wal = crashed / "perps.sqlite", crashed / "perps.sqlite-wal"
    main_bytes, wal_bytes = path.read_bytes(), wal.read_bytes()
    assert len(wal_bytes) > 0
    for readonly in (False, True):
        with pytest.raises(StoreError, match=re.escape(str(path))):
            PerpsStore(path, readonly=readonly)
    assert path.read_bytes() == main_bytes
    assert wal.read_bytes() == wal_bytes


@pytest.mark.parametrize("readonly", [False, True])
@pytest.mark.parametrize("content", [b"\n", b"x", b"\x00"])
def test_a_one_byte_file_is_not_an_empty_database_and_is_never_altered(tmp_path, content, readonly):
    # `echo > data/perps.sqlite` leaves a single newline. SQLite reports a one-byte file as empty (a
    # work-around for an old filesystem bug), so only the store's own check can keep it from being overwritten.
    path = tmp_path / "perps.sqlite"
    path.write_bytes(content)
    before = folder(tmp_path)
    with pytest.raises(StoreError, match=re.escape(str(path))):
        PerpsStore(path, readonly=readonly)
    assert folder(tmp_path) == before


def test_a_one_byte_file_beside_a_leftover_log_never_loses_the_log(tmp_path):
    # SQLite deletes a log beside a database it sees as empty, even on a read-only open.
    crashed_wal_file(tmp_path, tmp_path / "data", "perps.sqlite")
    path = tmp_path / "data" / "perps.sqlite"
    path.write_bytes(b"\n")
    (tmp_path / "data" / "perps.sqlite-shm").unlink()
    before = folder(tmp_path / "data")
    for readonly in (True, False):
        with pytest.raises(StoreError, match=re.escape(str(path))):
            PerpsStore(path, readonly=readonly)
    assert folder(tmp_path / "data") == before                     # the log is still there, byte for byte


def test_a_link_to_a_foreign_wal_file_is_refused_and_its_log_never_checkpointed(tmp_path):
    # data/perps.sqlite may be a link: SQLite follows it and keeps the -wal beside the file it points at, so
    # the store must look for the log there too. Here the main file alone reads as empty; the log holds it all.
    target = crashed_wal_file(tmp_path, tmp_path / "crashed", "tester.sqlite")
    wal = Path(f"{target}-wal")
    main_bytes, wal_bytes = target.read_bytes(), wal.read_bytes()
    assert main_bytes and wal_bytes
    here = tmp_path / "data"
    here.mkdir()
    link = here / "perps.sqlite"
    link.symlink_to(target)
    for readonly in (False, True):
        with pytest.raises(StoreError, match=re.escape(str(link))):
            PerpsStore(link, readonly=readonly)
    assert wal.exists() and wal.read_bytes() == wal_bytes
    assert target.read_bytes() == main_bytes
    assert [p.name for p in here.iterdir()] == ["perps.sqlite"]       # nothing new beside the link either


@pytest.mark.parametrize("target_state", ["empty", "missing"])
def test_a_link_to_a_file_beside_a_leftover_log_is_refused_and_the_log_kept(tmp_path, target_state):
    target = crashed_wal_file(tmp_path, tmp_path / "moved", "tester.sqlite")
    Path(f"{target}-shm").unlink()
    if target_state == "empty":
        target.write_bytes(b"")
    else:
        target.unlink()                                             # the link now points at nothing
    here = tmp_path / "data"
    here.mkdir()
    link = here / "perps.sqlite"
    link.symlink_to(target)
    before = folder(tmp_path / "moved")
    for readonly in (True, False):
        with pytest.raises(StoreError, match=re.escape(str(link))):
            PerpsStore(link, readonly=readonly)
    assert folder(tmp_path / "moved") == before                     # the log kept, no file created beside it
    assert [p.name for p in here.iterdir()] == ["perps.sqlite"]


def test_a_link_to_our_own_store_opens_it_where_it_points(tmp_path):
    real = tmp_path / "disk" / "perps.sqlite"
    with PerpsStore(real) as s:
        s.put("perps_last_bar", {"ETH": T0})
    (tmp_path / "data").mkdir()
    link = tmp_path / "data" / "perps.sqlite"
    link.symlink_to(real)
    with PerpsStore(link) as w:
        w.put("k", 1)
        assert PerpsStore(link, readonly=True).get("perps_last_bar") == {"ETH": T0}
    assert query(real, "SELECT value FROM kv WHERE key = 'k'") == [("1",)]
    assert [p.name for p in (tmp_path / "data").iterdir()] == ["perps.sqlite"]


@pytest.mark.parametrize("readonly", [False, True])
def test_a_link_that_points_at_itself_is_refused(tmp_path, readonly):
    link = tmp_path / "perps.sqlite"
    link.symlink_to(link)
    with pytest.raises(StoreError, match=re.escape(str(link))):
        PerpsStore(link, readonly=readonly)
    assert [p.name for p in tmp_path.iterdir()] == ["perps.sqlite"]


@pytest.mark.parametrize("readonly", [False, True])
@pytest.mark.parametrize("leftover", ["sqlite_stat1", "sqlite_sequence", "application_id"])
def test_a_file_with_only_sqlite_leftovers_or_another_programs_id_is_not_empty(tmp_path, leftover, readonly):
    # no tables of its own, but not a new file: one tool's statistics or counters remain, or another program
    # has claimed it with its application id
    path = tmp_path / "perps.sqlite"
    db = REAL_CONNECT(path, isolation_level=None)
    if leftover == "sqlite_stat1":
        db.execute("CREATE TABLE notes (token TEXT)")
        db.execute("CREATE INDEX ix_notes ON notes (token)")
        db.execute("INSERT INTO notes VALUES ('TOKEN_A')")
        db.execute("ANALYZE")
        db.execute("DROP TABLE notes")
    elif leftover == "sqlite_sequence":
        db.execute("CREATE TABLE notes (n INTEGER PRIMARY KEY AUTOINCREMENT, token TEXT)")
        db.execute("INSERT INTO notes (token) VALUES ('TOKEN_A')")
        db.execute("DROP TABLE notes")
    else:
        db.execute(f"PRAGMA application_id = {0x47504B47}")         # a GeoPackage's id, say
    db.close()
    assert query(path, "SELECT name FROM sqlite_master WHERE substr(name, 1, 7) != 'sqlite_'") == []
    before = folder(tmp_path)
    with pytest.raises(StoreError, match=re.escape(str(path))):
        PerpsStore(path, readonly=readonly)
    assert folder(tmp_path) == before


def test_no_writing_statement_runs_on_a_file_before_it_is_accepted(tmp_path, traced):
    calls, statements = traced
    path = foreign_file(tmp_path / "perps.sqlite", version=0, wal=True)
    with pytest.raises(StoreError):
        PerpsStore(path)
    assert calls and all(kwargs.get("uri") is True and "?mode=ro" in database_arg((args, kwargs))
                         for args, kwargs in calls)
    assert statements and not [s for s in statements if WRITES.search(s)]


def test_a_new_file_is_checked_under_the_write_lock_before_anything_is_written(tmp_path, traced):
    # read first, then take the write lock and look again (another engine may have just created it),
    # then the schema; WAL is turned on only once the file is ours
    _calls, statements = traced
    PerpsStore(tmp_path / "perps.sqlite").close()
    first_write = next(i for i, s in enumerate(statements) if WRITES.search(s))
    assert statements[first_write] == "BEGIN IMMEDIATE"
    assert any("user_version" in s for s in statements[:first_write])
    assert any("user_version" in s and not WRITES.search(s) for s in statements[first_write + 1:])
    created = next(i for i, s in enumerate(statements) if s.startswith("CREATE TABLE"))
    wal = next(i for i, s in enumerate(statements) if "journal_mode" in s.lower())
    assert first_write < created < statements.index("COMMIT") < wal


def test_a_crash_copy_of_our_own_file_reopens_with_everything_committed(tmp_path):
    live, crashed = tmp_path / "live", tmp_path / "crashed"
    live.mkdir()
    crashed.mkdir()
    s = PerpsStore(live / "perps.sqlite")
    s._db.execute("PRAGMA wal_autocheckpoint=0")            # keep the commits in the WAL, as a crash may
    s.put("perps_last_bar", {"SOL": T0 + 60})
    s.save_bars("SOL", "1m", [Bar(T0, 180.0, 181.0, 179.5, 180.5, 12.0, src="binance")])
    for suffix in ("", "-wal", "-shm"):
        shutil.copyfile(f"{live / 'perps.sqlite'}{suffix}", crashed / f"perps.sqlite{suffix}")
    s.close()
    again = PerpsStore(crashed / "perps.sqlite")
    assert again.get("perps_last_bar") == {"SOL": T0 + 60}
    assert [b.t for b in again.bars("SOL", "1m")] == [T0]


def test_an_empty_file_becomes_a_store(tmp_path):
    zero = tmp_path / "zero.sqlite"
    zero.write_bytes(b"")
    blank = tmp_path / "blank.sqlite"                        # a SQLite file with nothing in it yet
    db = REAL_CONNECT(blank, isolation_level=None)
    db.execute("PRAGMA journal_mode=WAL")
    db.close()
    for path in (zero, blank):
        PerpsStore(path).put("k", 1)
        assert query(path, "PRAGMA user_version") == [(2,)]
        assert PerpsStore(path, readonly=True).get("k") == 1


def test_the_default_store_is_in_memory_and_private():
    a, b = PerpsStore(), PerpsStore(":memory:")
    a.put("k", "a")
    assert a.get("k") == "a" and b.get("k") is None
    assert a.path == ":memory:"


@pytest.mark.parametrize("readonly", [False, True])
def test_a_folder_is_not_a_store(tmp_path, readonly):
    with pytest.raises(StoreError, match=re.escape(str(tmp_path))):
        PerpsStore(tmp_path, readonly=readonly)


def test_the_writer_creates_missing_parent_folders(tmp_path):
    path = tmp_path / "data" / "nested" / "perps.sqlite"
    PerpsStore(path).close()
    assert query(path, "PRAGMA user_version") == [(2,)]


def test_writer_connection_settings(tmp_path):
    s = PerpsStore(tmp_path / "perps.sqlite")
    assert s._db.isolation_level is None
    assert s._db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert s._db.execute("PRAGMA synchronous").fetchone()[0] == 1          # NORMAL
    assert s._db.execute("PRAGMA busy_timeout").fetchone()[0] == 250


def test_each_write_is_one_immediate_transaction(tmp_path, traced):
    _calls, statements = traced
    s = PerpsStore(tmp_path / "perps.sqlite")
    statements.clear()
    s.put("k", 1)
    assert statements[0] == "BEGIN IMMEDIATE" and statements[-1] == "COMMIT" and len(statements) == 3
    statements.clear()
    p = make_pos()
    s.open_position(p, make_fill(p, 0, p.opened_at, "entry", p.entry, p.qty, 0.94))
    assert statements[0] == "BEGIN IMMEDIATE" and statements[-1] == "COMMIT"
    assert statements.count("BEGIN IMMEDIATE") == 1 and statements.count("COMMIT") == 1


# ---------------------------------------------------------------- read-only opens

def test_readonly_open_of_a_missing_file_raises_and_creates_nothing(tmp_path):
    path = tmp_path / "nowhere" / "perps.sqlite"
    with pytest.raises(StoreError, match=re.escape(str(path))):
        PerpsStore(path, readonly=True)
    assert not path.exists() and not path.parent.exists()


def test_readonly_opens_by_uri_with_mode_ro_and_runs_no_writing_pragma(tmp_path, traced):
    calls, statements = traced
    path = tmp_path / "perps.sqlite"
    with PerpsStore(path) as w:
        w.put("perps_health", {"paper": True})
    calls.clear()
    statements.clear()
    r = PerpsStore(path, readonly=True)
    assert r.get("perps_health") == {"paper": True}
    # the connection kept is exactly the spec's; at most one look first, also read-only (immutable=1 for a
    # WAL file nobody has open, so a refused file gets no -wal or -shm beside it)
    assert database_arg(calls[-1]) == path.resolve().as_uri() + "?mode=ro"
    assert [database_arg(c) for c in calls[:-1]] in ([], [path.resolve().as_uri() + "?mode=ro&immutable=1"])
    assert all(kwargs.get("uri") is True and 0 < kwargs.get("timeout", 5.0) <= 3 for _args, kwargs in calls)
    assert not [s for s in statements if WRITES.search(s)]


def test_a_readonly_store_refuses_every_write_and_leaves_the_file_alone(tmp_path):
    path = tmp_path / "perps.sqlite"
    p = make_pos()
    with PerpsStore(path) as w:
        w.open_position(p, make_fill(p, 0, p.opened_at, "entry", p.entry, p.qty, 0.94))
    main_bytes = path.read_bytes()
    r = PerpsStore(path, readonly=True)
    t = make_trade(p)
    writes = {
        "open_position": lambda: r.open_position(p, make_fill(p, 0, p.opened_at, "entry", p.entry, p.qty, 0.9)),
        "update_position": lambda: r.update_position(p),
        "close_position": lambda: r.close_position(t, make_fill(p, 1, t.closed_at, "exit", t.exit, t.qty, 0.9), None),
        "update_trade_meta": lambda: r.update_trade_meta(t.id, 1, {"x": 1}),
        "record_funding": lambda: r.record_funding(float(T0), "base", p.id, "BTC", 0.0001, 0.1, p),
        "record_decision": lambda: r.record_decision(Decision(ts=float(T0), symbol="BTC", variant="base",
                                                              action="skip")),
        "record_shadow": lambda: r.record_shadow(make_shadow()),
        "record_equity": lambda: r.record_equity(float(T0), "base", 1000.0, 0.0, 0.0, 0),
        "record_ctx": lambda: r.record_ctx(MarketCtx("BTC", float(T0), "binance", mark=1.0)),
        "record_settlement": lambda: r.record_settlement("BTC", float(T0), 0.0001, 8.0, "binance", False),
        "save_bars": lambda: r.save_bars("BTC", "1m", [Bar(T0, 1.0, 1.0, 1.0, 1.0, 1.0)]),
        "set_feed_status": lambda: r.set_feed_status(FeedStatus("binance", "trades", True)),
        "put": lambda: r.put("k", 1),
        "put_many": lambda: r.put_many({"k": 1}),
        "prune": lambda: r.prune(NOW, RETENTION),
    }
    for name, call in writes.items():
        with pytest.raises(StoreError, match="read-only"):
            call()
    assert r.positions() == [p] and r.trades() == [] and r.get("k") is None
    r.close()
    assert path.read_bytes() == main_bytes


def test_readonly_open_of_an_empty_file_or_of_memory_raises(tmp_path):
    path = tmp_path / "perps.sqlite"
    path.write_bytes(b"")
    with pytest.raises(StoreError, match=re.escape(str(path))):
        PerpsStore(path, readonly=True)
    assert path.read_bytes() == b""
    with pytest.raises(StoreError):
        PerpsStore(":memory:", readonly=True)


def test_a_writer_and_a_readonly_reader_share_one_file(tmp_path):
    path = tmp_path / "perps.sqlite"
    w = PerpsStore(path)
    p = make_pos()
    w.open_position(p, make_fill(p, 0, p.opened_at, "entry", p.entry, p.qty, 0.94))
    r = PerpsStore(path, readonly=True)
    assert r.positions() == [p]
    # a plain reader holding a snapshot, like a desk report midway through its queries
    held = ro_conn(path)
    held.execute("BEGIN")
    assert held.execute("SELECT count(*) FROM positions").fetchone() == (1,)
    moved = dataclasses.replace(p, stop=93_800.0, checked_t=T0 + 600)
    started = time.monotonic()
    w.update_position(moved)
    w.put("perps_last_bar", {"BTC": T0 + 600})
    assert time.monotonic() - started < 1.0          # never waited out the 250 ms busy timeout
    assert r.positions() == [moved]                  # the idle reader sees what was committed
    assert r.get("perps_last_bar") == {"BTC": T0 + 600}
    held.execute("COMMIT")
    held.close()
    r.close()
    w.close()


# ---------------------------------------------------------------- positions

def test_open_update_and_close_a_position(tmp_path):
    path = tmp_path / "perps.sqlite"
    s = PerpsStore(path)
    p = make_pos()
    s.open_position(p, make_fill(p, 0, p.opened_at, "entry", p.entry, p.qty, 0.94))
    assert s.positions() == [p]
    moved = dataclasses.replace(p, stop=94_100.0, stop_reason="stop_breakeven", breakeven_done=True,
                                checked_t=T0 + 1800, high_water=95_400.0, low_water=93_900.0,
                                meta={**p.meta, "event_protect": True})
    s.update_position(moved)
    assert s.positions() == [moved]
    t = make_trade(moved, exit=94_080.0, net=0.3, reason="stop_breakeven")
    s.close_position(t, make_fill(p, 1, t.closed_at, "exit", t.exit, t.qty, 0.94, t.reason), None)
    assert s.positions() == [] and s.trades() == [t]
    assert query(path, "SELECT id, position_id, kind, px, reason FROM fills ORDER BY id") == [
        (f"{p.id}:0", p.id, "entry", 94_000.5, ""), (f"{p.id}:1", p.id, "exit", 94_080.0, "stop_breakeven")]


def test_a_partial_close_keeps_the_rest_open(tmp_path):
    s = PerpsStore(tmp_path / "perps.sqlite")
    p = make_pos(partial_px=95_200.0, partial_pct=0.5)
    s.open_position(p, make_fill(p, 0, p.opened_at, "entry", p.entry, p.qty, 0.94))
    rest = dataclasses.replace(p, qty=0.01, margin=94.005, fees_paid=0.47, partial_done=True, realized=11.5)
    first = make_trade(p, piece=1, exit=95_200.0, qty=0.01, net=11.5, partial=True, reason="partial")
    s.close_position(first, make_fill(p, 1, first.closed_at, "partial", 95_200.0, 0.01, 0.19, "partial"),
                     remaining=rest)
    assert s.positions() == [rest]
    last = make_trade(rest, piece=2, closed_at=float(T0 + 7200), exit=94_080.0, net=0.4, reason="stop_breakeven")
    s.close_position(last, make_fill(p, 2, last.closed_at, "exit", 94_080.0, 0.01, 0.47, "stop_breakeven"), None)
    assert s.positions() == []
    assert [(x.piece, x.partial) for x in s.trades()] == [(1, True), (2, False)]


def test_a_remaining_position_with_nothing_left_is_deleted(tmp_path):
    s = PerpsStore(tmp_path / "perps.sqlite")
    p = make_pos()
    s.open_position(p, make_fill(p, 0, p.opened_at, "entry", p.entry, p.qty, 0.94))
    s.close_position(make_trade(p), make_fill(p, 1, float(T0 + 3600), "exit", p.stop, p.qty, 0.94),
                     remaining=dataclasses.replace(p, qty=0.0))
    assert s.positions() == []


def test_close_position_refuses_a_remaining_position_of_another_id_and_writes_nothing(tmp_path):
    s = PerpsStore(tmp_path / "perps.sqlite")
    p = make_pos()
    s.open_position(p, make_fill(p, 0, p.opened_at, "entry", p.entry, p.qty, 0.94))
    other = make_pos(id="base-ETH-1735689600000", symbol="ETH")
    with pytest.raises(ValueError):
        s.close_position(make_trade(p), make_fill(p, 1, float(T0 + 3600), "exit", p.stop, p.qty, 0.94), other)
    assert s.positions() == [p] and s.trades() == []


def test_a_fill_without_an_id_or_a_time_is_refused_and_nothing_is_written(tmp_path):
    s = PerpsStore(tmp_path / "perps.sqlite")
    p = make_pos()
    for fill in ({"ts": p.opened_at, "kind": "entry"}, {"id": "", "ts": p.opened_at},
                 {"id": f"{p.id}:0", "kind": "entry"}, {"id": f"{p.id}:0", "ts": math.nan}):
        with pytest.raises(ValueError):
            s.open_position(p, fill)
    assert s.positions() == []
    s.open_position(p, make_fill(p, 0, p.opened_at, "entry", p.entry, p.qty, 0.94))
    for bad in (make_trade(p, net=math.nan), make_trade(p, closed_at=math.inf)):
        with pytest.raises(ValueError):
            s.close_position(bad, make_fill(p, 1, float(T0 + 3600), "exit", p.stop, p.qty, 0.94), None)
    assert s.positions() == [p] and s.trades() == []


def test_positions_are_open_ones_only_filtered_by_book_oldest_first(tmp_path):
    s = PerpsStore(tmp_path / "perps.sqlite")
    late = make_pos(id="base-ETH-1735693200000", symbol="ETH", opened_at=float(T0 + 3600))
    early = make_pos()
    quick = make_pos(id="quick-SOL-1735689660000", variant="quick", symbol="SOL", opened_at=float(T0 + 60))
    gone = make_pos(id="base-SOL-1735689600000", symbol="SOL")
    for p in (late, early, quick, gone):
        s.open_position(p, make_fill(p, 0, p.opened_at, "entry", p.entry, p.qty, 0.94))
    s.close_position(make_trade(gone), make_fill(gone, 1, float(T0 + 3600), "exit", gone.stop, gone.qty, 0.9), None)
    s.update_position(make_pos(id="base-BTC-flat", qty=0.0))           # nothing open: not a position
    assert [p.id for p in s.positions()] == [early.id, quick.id, late.id]
    assert [p.id for p in s.positions("base")] == [early.id, late.id]
    assert s.positions("night") == []


def test_a_position_row_from_an_older_version_restores_with_defaults(tmp_path):
    path = tmp_path / "perps.sqlite"
    PerpsStore(path).close()
    old = {"id": "base-SOL-1735689600000", "side": "short", "opened_at": float(T0), "entry": 180.0,
           "qty": 5.0, "leverage": 10.0, "margin": 90.0, "stop": 182.0, "initial_stop": 182.0,
           "liq_price": 196.0, "r_usd": 15.0, "r_dist": 2.0, "qty0": 0.0, "high_water": 0.0,
           "low_water": None, "fees_paid": 0.45, "funding_paid": None, "score": 66.0, "kind": "breakout",
           "trigger_id": "SOL-short-breakout-180", "meta": {}, "retired_field": "ignored"}
    # written as an older version wrote it: no checked_t, funding_ts, partial_px, partial_pct, venue,
    # no variant or symbol in the JSON (the row's columns have them)
    db = REAL_CONNECT(path, isolation_level=None)
    db.execute("INSERT INTO positions (id, variant, symbol, data, updated_at) VALUES (?, ?, ?, ?, ?)",
               (old["id"], "base", "SOL", json.dumps(old), float(T0)))
    db.close()
    [p] = PerpsStore(path).positions("base")
    assert (p.variant, p.symbol, p.side, p.qty) == ("base", "SOL", "short", 5.0)
    assert (p.qty0, p.high_water, p.low_water) == (5.0, 180.0, 180.0)
    assert (p.checked_t, p.funding_ts, p.partial_px, p.partial_pct, p.venue) == (0, 0.0, None, 0.0, "")
    assert p.funding_paid == 0.0 and p.stop_reason == "stop_initial" and p.meta == {}
    assert not hasattr(p, "retired_field")


def test_an_unreadable_position_row_raises_a_store_error_naming_it(tmp_path):
    path = tmp_path / "perps.sqlite"
    PerpsStore(path).close()
    db = REAL_CONNECT(path, isolation_level=None)
    db.execute("INSERT INTO positions (id, variant, symbol, data, updated_at) VALUES "
               "('base-BTC-broken', 'base', 'BTC', '{\"side\": \"long\"}', 0)")
    db.close()
    with pytest.raises(StoreError, match="base-BTC-broken"):
        PerpsStore(path).positions()


def test_positions_round_trip_floats_exactly(tmp_path):
    path = tmp_path / "perps.sqlite"
    p = make_pos(entry=0.1 + 0.2, qty=1 / 3, margin=1e-300, stop=2 ** 0.5, initial_stop=5e-324,
                 liq_price=123456.789e10, r_usd=15.000000000000002, r_dist=7 / 9, funding_paid=-0.0001234,
                 meta={"inf": math.inf, "tiny": 5e-324, "third": 1 / 3, "nested": {"list": [1, 2.5, None, "a", True]}})
    with PerpsStore(path) as s:
        s.open_position(p, make_fill(p, 0, p.opened_at, "entry", p.entry, p.qty, 1e-9))
    [got] = PerpsStore(path, readonly=True).positions()
    assert got == p
    assert got.meta["inf"] == math.inf and got.r_usd == 15.000000000000002 and got.initial_stop == 5e-324


def test_update_position_saves_a_position_not_stored_yet_with_the_store_clock(tmp_path):
    path = tmp_path / "perps.sqlite"
    s = PerpsStore(path)
    s._clock = lambda: 1234.5
    s.update_position(make_pos())
    assert s.positions() == [make_pos()]
    assert query(path, "SELECT updated_at FROM positions") == [(1234.5,)]


def test_open_position_is_all_or_nothing(tmp_path):
    s = PerpsStore(tmp_path / "perps.sqlite")
    refuse_inserts(s, "fills")                         # the position is written first, then the fill fails
    p = make_pos()
    with pytest.raises(sqlite3.IntegrityError):
        s.open_position(p, make_fill(p, 0, p.opened_at, "entry", p.entry, p.qty, 0.94))
    assert s.positions() == []


def test_close_position_is_all_or_nothing_for_the_writer_and_a_reader(tmp_path):
    path = tmp_path / "perps.sqlite"
    s = PerpsStore(path)
    p = make_pos()
    s.open_position(p, make_fill(p, 0, p.opened_at, "entry", p.entry, p.qty, 0.94))
    reader = PerpsStore(path, readonly=True)
    refuse_inserts(s, "fills")                         # the trade row is written first, then the fill fails
    t = make_trade(p)
    with pytest.raises(sqlite3.IntegrityError):
        s.close_position(t, make_fill(p, 1, t.closed_at, "exit", t.exit, t.qty, 0.94, t.reason), None)
    for view in (s, reader):
        assert view.trades() == [] and view.positions() == [p]


# ---------------------------------------------------------------- trades

def test_trades_are_pieces_ordered_by_close_time_then_piece_with_filters(tmp_path):
    s = PerpsStore(tmp_path / "perps.sqlite")
    a = make_pos(id="base-BTC-1")
    b = make_pos(id="base-ETH-2", symbol="ETH")
    q = make_pos(id="quick-SOL-3", variant="quick", symbol="SOL")
    a2 = make_trade(a, piece=2, closed_at=float(T0 + 300), net=-2.5)
    b1 = make_trade(b, piece=1, closed_at=float(T0 + 300), net=1.25, partial=True, reason="partial")
    a1 = make_trade(a, piece=1, closed_at=float(T0 + 100), net=5.0, partial=True, reason="partial")
    q1 = make_trade(q, piece=1, closed_at=float(T0 + 100), net=0.1)
    for t, seq in ((a2, 2), (b1, 1), (a1, 1), (q1, 1)):
        pos = {a.id: a, b.id: b, q.id: q}[t.id]
        s.close_position(t, make_fill(pos, seq, t.closed_at, "exit", t.exit, t.qty, 0.5, t.reason), None)
    # a1 and q1 share a time and a piece (then by id); b1 comes before a2: same time, lower piece
    assert s.trades() == [a1, q1, b1, a2]
    assert s.trades("base") == [a1, b1, a2]
    assert s.trades(since=T0 + 300) == [b1, a2]                 # since is inclusive
    assert s.trades(until=T0 + 300) == [a1, q1]                 # until is exclusive
    assert s.trades("base", since=T0 + 100, until=T0 + 101) == [a1]
    assert s.trades("night") == []


def test_update_trade_meta_merges_into_the_stored_meta(tmp_path):
    s = PerpsStore(tmp_path / "perps.sqlite")
    p = make_pos()
    t = make_trade(p)
    s.close_position(t, make_fill(p, 1, t.closed_at, "exit", t.exit, t.qty, 0.94, t.reason), None)
    s.update_trade_meta(t.id, 1, {"post_exit_mfe_r": 1.75})
    s.update_trade_meta(t.id, 1, {"cost_usd": 2.2})
    assert s.trades()[0].meta == {"r_usd": 15.0, "cost_usd": 2.2, "post_exit_mfe_r": 1.75}
    s.update_trade_meta(t.id, 7, {"post_exit_mfe_r": 9.0})       # no such piece: nothing happens
    s.update_trade_meta("base-BTC-unknown", 1, {"post_exit_mfe_r": 9.0})
    assert s.trades() == [dataclasses.replace(t, meta={"r_usd": 15.0, "cost_usd": 2.2, "post_exit_mfe_r": 1.75})]


def test_realized_is_the_sum_of_a_books_nets(tmp_path):
    s = PerpsStore(tmp_path / "perps.sqlite")
    nets = [0.1, 0.2, -15.3, 22.75, 1e-9]
    for i, net in enumerate(nets):
        p = make_pos(id=f"base-BTC-{i}")
        t = make_trade(p, closed_at=float(T0 + i), net=net)
        s.close_position(t, make_fill(p, 1, t.closed_at, "exit", t.exit, t.qty, 0.5), None)
    q = make_pos(id="quick-BTC-9", variant="quick")
    s.close_position(make_trade(q, net=-4.0), make_fill(q, 1, float(T0), "exit", q.stop, q.qty, 0.5), None)
    assert s.realized("base") == math.fsum(nets)
    assert s.realized("quick") == -4.0
    assert s.realized("night") == 0.0 and isinstance(s.realized("night"), float)


# ---------------------------------------------------------------- funding

def test_record_funding_writes_the_payment_and_the_position_together(tmp_path):
    path = tmp_path / "perps.sqlite"
    s = PerpsStore(path)
    p = make_pos()
    s.open_position(p, make_fill(p, 0, p.opened_at, "entry", p.entry, p.qty, 0.94))
    paid = dataclasses.replace(p, funding_paid=0.188, margin=187.822, liq_price=85_109.0,
                               funding_ts=float(T0 + 3600))
    s.record_funding(float(T0 + 3600), "base", p.id, "BTC", 0.0001, 0.188, paid)
    assert s.positions() == [paid]
    assert query(path, "SELECT ts, variant, position_id, symbol, rate, payment FROM funding") == [
        (float(T0 + 3600), "base", p.id, "BTC", 0.0001, 0.188)]
    refuse_inserts(s, "funding")                       # the position is written first, then the row fails
    with pytest.raises(sqlite3.IntegrityError):
        s.record_funding(float(T0 + 7200), "base", p.id, "BTC", 0.0001, 0.188,
                         dataclasses.replace(paid, funding_ts=float(T0 + 7200), funding_paid=0.376))
    assert s.positions() == [paid]                     # a replayed settlement will still be due, not paid twice
    assert len(query(path, "SELECT * FROM funding")) == 1
    with pytest.raises(ValueError):                    # the payment of one position, the row of another
        s.record_funding(float(T0 + 7200), "base", "base-ETH-other", "ETH", 0.0001, 0.1, paid)
    with pytest.raises(ValueError):                    # an unknown payment is never booked
        s.record_funding(float(T0 + 7200), "base", p.id, "BTC", 0.0001, math.nan, paid)


def funding_liquidation(p: Position, when: float, seq: int = 1, piece: int = 1):
    """The drained position, closed piece and exit fill of funding that used up p's margin at `when`."""
    drained = dataclasses.replace(p, funding_paid=p.margin, margin=0.0, funding_ts=when)
    trade = make_trade(p, piece, closed_at=when, net=-(p.margin + 0.94), reason="liquidation", gross=-p.margin,
                       fees=0.94, funding=p.margin, meta={"r_usd": p.r_usd, "cost_usd": 2.1, "funding_exhausted": True})
    fill = make_fill(p, seq, when, "exit", 93_500.0, p.qty, 0.0, "liquidation")
    return drained, trade, fill


def test_record_funding_with_its_liquidation_writes_everything_in_one_transaction(tmp_path):
    path = tmp_path / "perps.sqlite"
    s = PerpsStore(path)
    p = make_pos()
    q = make_pos(id="base-ETH-1735689600000", symbol="ETH", entry=3400.0, qty=0.5, stop=3350.0, initial_stop=3350.0,
                 liq_price=3080.0)
    for pos in (p, q):
        s.open_position(pos, make_fill(pos, 0, pos.opened_at, "entry", pos.entry, pos.qty, 0.94))
    when = float(T0 + 3600)
    drained, trade, fill = funding_liquidation(p, when)
    s.record_funding(when, "base", p.id, "BTC", 0.0001, p.margin, drained, closed=(trade, fill))
    assert s.positions() == [q]                                    # the liquidated position is gone
    assert s.trades() == [trade]
    assert query(path, "SELECT ts, variant, position_id, symbol, rate, payment FROM funding") == [
        (when, "base", p.id, "BTC", 0.0001, p.margin)]
    assert query(path, "SELECT id, reason FROM fills WHERE position_id = ? ORDER BY ts", (p.id,)) == [
        (f"{p.id}:0", ""), (f"{p.id}:1", "liquidation")]
    # all or nothing: a refused fill leaves the position open, unpaid and unclosed
    q_drained, q_trade, q_fill = funding_liquidation(q, when)
    refuse_inserts(s, "fills", "NEW.reason = 'liquidation'")
    with pytest.raises(sqlite3.IntegrityError):
        s.record_funding(when, "base", q.id, "ETH", 0.0001, q.margin, q_drained, closed=(q_trade, q_fill))
    assert s.positions() == [q] and s.trades() == [trade]
    assert len(query(path, "SELECT * FROM funding")) == 1
    s._db.execute("DROP TRIGGER temp.refuse_fills")
    # the trade write replaces a stored row of the same (id, piece), as close_position does; the funding
    # row is a plain insert and is never touched by that
    stale = make_trade(q, 1, closed_at=when - 60, net=1.0, partial=True, reason="partial")
    s.close_position(stale, make_fill(q, 5, when - 60, "exit", 3410.0, 0.1, 0.1, "partial"), remaining=q)
    s.record_funding(when, "base", q.id, "ETH", 0.0001, q.margin, q_drained, closed=(q_trade, q_fill))
    assert s.positions() == [] and s.trades() == [trade, q_trade]
    assert query(path, "SELECT position_id, payment FROM funding ORDER BY position_id") == [
        (p.id, p.margin), (q.id, q.margin)]
    # a piece of another position, or no (piece, fill) pair, is refused before anything is written
    r = make_pos(id="base-SOL-1735689600000", symbol="SOL", entry=190.0, qty=5.0, stop=187.0, initial_stop=187.0,
                 liq_price=172.0)
    s.open_position(r, make_fill(r, 0, r.opened_at, "entry", r.entry, r.qty, 0.94))
    r_drained, r_trade, r_fill = funding_liquidation(r, when)
    for bad in ((trade, r_fill), (r_trade,), r_trade, (r_trade, r_fill, r_fill)):
        with pytest.raises(ValueError):
            s.record_funding(when, "base", r.id, "SOL", 0.0001, r.margin, r_drained, closed=bad)
    with pytest.raises(TypeError):                                  # a fill must be a dict, as for close_position
        s.record_funding(when, "base", r.id, "SOL", 0.0001, r.margin, r_drained, closed=(r_trade, "fill"))
    assert s.positions() == [r] and len(query(path, "SELECT * FROM funding")) == 2


# ---------------------------------------------------------------- decisions and shadow outcomes

def test_a_decision_round_trips_with_its_plan_and_a_setup_stored_as_a_json_digest(tmp_path):
    path = tmp_path / "perps.sqlite"
    s = PerpsStore(path)
    setup = make_setup()
    plan = Plan(symbol="ETH", side="long", leverage=10.0, margin=100.0, notional=1000.0, qty=0.2849, fill=3510.7,
                stop=3480.0, stop_fill=3478.26, liq_price=3195.0, fees_est=1.0, planned_loss=9.75, r_dist=30.7,
                cost_usd=1.4, cost_r=0.1436, cap=15.0, basis="15m", maker=False)
    d = Decision(ts=NOW, symbol="ETH", variant="base", action="enter", side="long", kind="breakout", score=71.0,
                 reason="every check passed", reasons=["broke the 4h high"], blockers={},
                 components={"trend": 0.8, "flow": 0.5}, features={"setup": setup, "codes": {"regime"},
                                                                   "news": {"count_1h": 0}},
                 plan=plan, trigger_id=setup.trigger_id)
    s.record_decision(d)
    [got] = s.decisions()
    assert got == dataclasses.replace(d, features={"setup": dataclasses.asdict(setup), "codes": ["regime"],
                                                   "news": {"count_1h": 0}})
    assert isinstance(got.plan, Plan) and isinstance(got.features["setup"], dict)
    assert got.features["setup"]["room_r"]["15m"] == math.inf
    raw = query(path, "SELECT data FROM decisions")[0][0]
    assert json.loads(raw)["features"]["setup"]["trigger_id"] == setup.trigger_id      # plain JSON


def test_a_skip_decision_without_a_plan_round_trips():
    s = PerpsStore()
    d = Decision(ts=NOW, symbol="SOL", variant="score80", action="skip", side="short", kind="pullback",
                 score=74.5, code="score", reason="score 74.5 is below 80", blockers={"regime": "range market"},
                 trigger_id="SOL-short-pullback-185.2")
    s.record_decision(d)
    assert s.decisions() == [d]


def test_decisions_filter_by_time_and_book_and_return_the_newest_limit_oldest_first():
    s = PerpsStore()
    for i in range(6):
        s.record_decision(Decision(ts=float(T0 + 60 * i), symbol="BTC", variant="base" if i % 2 == 0 else "quick",
                                   action="skip", code="score", reason=f"score {50 + i} is below 60"))
    s.record_decision(Decision(ts=float(T0 + 300), symbol="ETH", variant="base", action="enter"))   # same time, later
    assert [(d.ts, d.symbol) for d in s.decisions(limit=None)] == (
        [(T0 + 60 * i, "BTC") for i in range(6)] + [(T0 + 300, "ETH")])
    assert [d.ts for d in s.decisions(variant="base")] == [T0, T0 + 120, T0 + 240, T0 + 300]
    assert [d.ts for d in s.decisions(since=T0 + 120)] == [T0 + 120, T0 + 180, T0 + 240, T0 + 300, T0 + 300]
    assert [(d.ts, d.symbol) for d in s.decisions(limit=2)] == [(T0 + 300, "BTC"), (T0 + 300, "ETH")]
    assert s.decisions(limit=0) == []
    assert len(s.decisions()) == 7


def test_unreadable_journal_rows_are_skipped_and_a_bad_kv_value_reads_as_the_default(tmp_path, caplog):
    path = tmp_path / "perps.sqlite"
    s = PerpsStore(path)
    good = Decision(ts=float(T0 + 60), symbol="BTC", variant="base", action="skip", code="score")
    s.record_decision(good)
    s.record_shadow(make_shadow(ts=float(T0 + 60)))
    s.put("alert_state", {"sent": 3})
    db = REAL_CONNECT(path, isolation_level=None)
    db.execute("INSERT INTO decisions (ts, variant, symbol, action, code, trigger_id, data) "
               "VALUES (?, 'base', 'BTC', 'skip', '', '', '{not json')", (float(T0),))
    db.execute("INSERT INTO decisions (ts, variant, symbol, action, code, trigger_id, data) "
               "VALUES (?, 'base', 'BTC', 'enter', '', '', '{\"plan\": {\"symbol\": \"BTC\"}}')", (float(T0 + 1),))
    db.execute("INSERT INTO shadow (ts, trigger_id, symbol, closed_at, data) VALUES (?, 'x', 'BTC', 0, '[1, 2]')",
               (float(T0),))
    db.execute("UPDATE kv SET value = '{broken' WHERE key = 'alert_state'")
    db.close()
    with caplog.at_level("WARNING"):
        got = s.decisions()
        assert [o.ts for o in s.shadow()] == [T0 + 60]
        assert s.get("alert_state", {"sent": 0}) == {"sent": 0}
    # the row with a plan that no longer reads keeps its decision, without the plan
    assert got == [Decision(ts=float(T0 + 1), symbol="BTC", variant="base", action="enter"), good]
    assert caplog.records


def test_shadow_outcomes_round_trip_in_time_order(tmp_path):
    path = tmp_path / "perps.sqlite"
    s = PerpsStore(path)
    late = make_shadow(ts=float(T0 + 900))
    early = make_shadow(ts=float(T0), trigger_id="BTC-long-pullback-94000", symbol="BTC", side="long",
                        net_r=None, score=None, mfe_r=None, mae_r=None)
    digest = make_shadow(ts=float(T0 + 1800), trigger_id="ETH-long-breakout-3500.0",
                         features={"setup": make_setup(), "books": {}})
    for o in (late, early, digest):
        s.record_shadow(o)
    assert s.shadow() == [early, late, dataclasses.replace(digest, features={"setup": dataclasses.asdict(make_setup()),
                                                                              "books": {}})]
    assert [o.ts for o in s.shadow(since=T0 + 900)] == [T0 + 900, T0 + 1800]
    raw = query(path, "SELECT data FROM shadow ORDER BY ts")[0][0]
    assert json.loads(raw)["trigger_id"] == early.trigger_id


# ---------------------------------------------------------------- equity, market context, settlements

def test_equity_series_per_book_in_time_order_skipping_unknown_equity():
    s = PerpsStore()
    s.record_equity(float(T0 + 600), "base", 1001.5, 1.5, 0.0, 0)
    s.record_equity(float(T0), "base", 1000.0, 0.0, 0.0, 0)
    s.record_equity(float(T0 + 300), "quick", 990.25, -9.75, 0.0, 0)
    s.record_equity(float(T0 + 900), "base", None, 1.5, None, 1)       # mark too old: skipped, never 0
    s.record_equity(float(T0 + 900), "base", math.nan, 1.5, 0.0, 1)
    assert s.equity_series("base") == [(T0, 1000.0), (T0 + 600, 1001.5)]
    assert s.equity_series("base", since=T0 + 1) == [(T0 + 600, 1001.5)]
    assert s.equity_series("quick") == [(T0 + 300, 990.25)]
    assert s.equity_series("night") == []


def test_record_ctx_keeps_one_sample_per_symbol_per_minute():
    s = PerpsStore()
    c1 = MarketCtx("BTC", float(T0 + 5), "hyperliquid", mark=94_000.0, index=93_990.5, mid=94_001.0,
                   funding_rate=0.0000125, funding_interval_h=1.0, open_interest=12_345.6, day_volume_usd=2.5e9)
    c2 = dataclasses.replace(c1, ts=float(T0 + 50), mark=94_010.0)
    late_earlier = dataclasses.replace(c1, ts=float(T0 + 30), mark=93_000.0)     # arrives last, older
    c3 = MarketCtx("BTC", float(T0 + 61), "hyperliquid")                         # unknowns stay None
    eth = MarketCtx("ETH", float(T0 + 10), "hyperliquid", mark=3500.0)
    eth_edge = MarketCtx("ETH", float(T0 + 60), "hyperliquid", mark=3501.0)      # first instant of the next minute
    eth_late = MarketCtx("ETH", float(T0 + 119.5), "hyperliquid", mark=3502.0)   # same minute, later: replaces it
    for c in (c1, c2, late_earlier, c3, eth, eth_edge, eth_late):
        s.record_ctx(c)
    assert s.ctx_series("BTC", float(T0)) == [c2, c3]
    assert s.ctx_series("BTC", float(T0 + 51)) == [c3]
    assert s.ctx_series("ETH", float(T0)) == [eth, eth_late]
    assert s.ctx_series("ETH", float(T0 + 60)) == [eth_late]
    assert s.ctx_series("SOL", float(T0)) == []


def test_record_ctx_stores_unusable_numbers_as_unknown():
    s = PerpsStore()
    s.record_ctx(MarketCtx("SOL", float(T0), "binance", mark=math.nan, index=-5.0, mid=math.inf,
                           funding_rate=-0.0002, funding_interval_h=0.0, open_interest=-1.0, day_volume_usd=1e9))
    s.record_ctx(MarketCtx("SOL", math.nan, "binance", mark=180.0))               # no usable time: skipped
    assert s.ctx_series("SOL", 0.0) == [MarketCtx("SOL", float(T0), "binance", funding_rate=-0.0002,
                                                  day_volume_usd=1e9)]


def test_settlements_are_tuples_in_time_order_and_real_rates_beat_estimates():
    s = PerpsStore()
    s.record_settlement("BTC", float(T0 + 3600), 0.0001, 1.0, "hyperliquid", False)
    s.record_settlement("BTC", float(T0), -0.00005, 1.0, "hyperliquid", True)
    s.record_settlement("ETH", float(T0), 0.0002, 8.0, "binance", False)
    assert s.settlements("BTC", float(T0)) == [(T0, -0.00005, 1.0), (T0 + 3600, 0.0001, 1.0)]
    assert s.settlements("BTC", float(T0 + 1)) == [(T0 + 3600, 0.0001, 1.0)]
    s.record_settlement("BTC", float(T0), -0.00004, 1.0, "hyperliquid", False)   # the venue's rate replaces the estimate
    s.record_settlement("BTC", float(T0), 0.9, 1.0, "hyperliquid", True)         # an estimate never replaces it
    s.record_settlement("BTC", float(T0 + 3600), 0.0001, 1.0, "hyperliquid", False)   # recorded again: still one row
    assert s.settlements("BTC", 0.0) == [(T0, -0.00004, 1.0), (T0 + 3600, 0.0001, 1.0)]
    s.record_settlement("BTC", float(T0 + 7200), math.nan, 1.0, "hyperliquid", False)
    s.record_settlement("BTC", float(T0 + 7200), 0.0001, 0.0, "hyperliquid", False)
    s.record_settlement("BTC", math.inf, 0.0001, 1.0, "hyperliquid", False)
    assert len(s.settlements("BTC", 0.0)) == 2
    assert all(isinstance(x, float) for row in s.settlements("BTC", 0.0) for x in row)


# ---------------------------------------------------------------- bars

def test_save_bars_replaces_by_key_and_bars_filters_by_time_and_venue(tmp_path):
    path = tmp_path / "perps.sqlite"
    s = PerpsStore(path)
    bars = [Bar(T0 + 60 * i, 100.0 + i, 101.0 + i, 99.0 + i, 100.5 + i, 10.0, buy_v=4.0 if i % 2 else None,
                n=42 if i % 3 else None, src="binance") for i in range(5)]
    s.save_bars("BTC", "1m", bars)
    assert s.bars("BTC", "1m") == bars
    new = dataclasses.replace(bars[2], o=0.1 + 0.2, h=1 + 1 / 3, l=5e-324, c=1 / 7, v=2 ** 0.5, buy_v=1 / 9,
                              n=7, src="hyperliquid")
    s.save_bars("BTC", "1m", [new])
    got = s.bars("BTC", "1m")
    assert len(got) == 5 and got[2] == new and got[:2] == bars[:2] and got[3:] == bars[3:]
    assert s.bars("BTC", "1m", src="hyperliquid") == [new]
    assert s.bars("BTC", "1m", src="binance") == bars[:2] + bars[3:]
    assert s.bars("BTC", "1m", since=T0 + 120) == got[2:]                 # since is inclusive
    assert s.bars("BTC", "1m", since=T0 + 120, src="binance") == bars[3:]
    assert s.bars("BTC", "5m") == [] and s.bars("ETH", "1m") == []
    assert s.bars("BTC", "1m", src="") == []
    assert query(path, "SELECT count(*) FROM bars") == [(5,)]
    assert all(isinstance(b.t, int) and b.closed for b in got)


def test_save_bars_skips_bars_still_forming_and_unusable_numbers():
    s = PerpsStore()
    good = Bar(T0, 100.0, 101.0, 99.0, 100.5, 0.0, buy_v=math.nan, n=-3, src="binance")
    s.save_bars("SOL", "1m", [
        good,
        Bar(T0 + 60, math.nan, 101.0, 99.0, 100.5, 1.0),
        Bar(T0 + 120, -1.0, 101.0, 99.0, 100.5, 1.0),
        Bar(T0 + 180, 100.0, 101.0, 0.0, 100.5, 1.0),
        Bar(T0 + 240, 100.0, 101.0, 99.0, 100.5, math.inf),
        Bar(T0 + 300, 100.0, 101.0, 99.0, 100.5, -2.0),
        Bar(T0 + 330.5, 100.0, 101.0, 99.0, 100.5, 1.0),
        Bar(T0 + 360, 100.0, 101.0, 99.0, 100.5, 1.0, closed=False),
        Bar(T0 + 420, 100.0, 100.2, 99.0, 100.5, 1.0),                 # high below the close
        Bar(T0 + 480, 100.0, 101.0, 100.1, 100.5, 1.0),                # low above the open
        Bar(T0 + 540, 100.0, 101.0, 99.0, 100.5, 1.0, buy_v=1.5),      # more taker buys than volume
        Bar(T0 + 600, True, 101.0, 99.0, 100.5, 1.0),
    ])
    assert s.bars("SOL", "1m") == [dataclasses.replace(good, buy_v=None, n=None),
                                   Bar(T0 + 540, 100.0, 101.0, 99.0, 100.5, 1.0, buy_v=None)]
    s.save_bars("SOL", "1m", [])                                       # nothing to save: nothing changes
    assert len(s.bars("SOL", "1m")) == 2


# ---------------------------------------------------------------- feed status and key-value

def test_set_feed_status_upserts_by_source_and_kind_and_cleans_the_detail():
    s = PerpsStore()
    s.set_feed_status(FeedStatus("binance", "trades", True, float(T0), ""))
    s.set_feed_status(FeedStatus("binance", "trades", False, float(T0 + 5), "blocked in this region (HTTP 451)"))
    s.set_feed_status(FeedStatus("bybit", "liquidations", True, None, "line one\nline two\x00\x1b[31m\u202e" + "x" * 1000))
    s.set_feed_status(FeedStatus("binance", "ctx", True, math.nan))
    got = s.feed_statuses()
    assert [(f.source, f.kind) for f in got] == [("binance", "ctx"), ("binance", "trades"), ("bybit", "liquidations")]
    assert got[0] == FeedStatus("binance", "ctx", True, None, "")
    assert got[1] == FeedStatus("binance", "trades", False, float(T0 + 5), "blocked in this region (HTTP 451)")
    detail = got[2].detail
    assert detail.startswith("line one line two") and len(detail) <= 300
    assert not any(ch in detail for ch in "\n\x00\x1b\u202e")
    assert got[2].ok is True and got[2].last_ts is None


def test_feed_status_keeps_one_row_per_source_kind_and_symbol():
    s = PerpsStore()
    s.set_feed_status(FeedStatus("binance", "trades", True, float(T0), "", "BTC"))
    s.set_feed_status(FeedStatus("binance", "trades", True, float(T0), "", "ETH"))
    s.set_feed_status(FeedStatus("binance", "trades", True, float(T0 + 1)))             # the whole-source row
    s.set_feed_status(FeedStatus("binance", "trades", False, float(T0 + 9), "stale", "ETH"))   # ETH's row only
    s.set_feed_status(FeedStatus("binance", "trades", True, float(T0 + 2), "", "SOL\n\x1b[31m\u202e" + "x" * 100))
    got = s.feed_statuses()
    assert [f.symbol[:3] for f in got] == ["", "BTC", "ETH", "SOL"]                   # by source, kind, symbol
    assert got[0] == FeedStatus("binance", "trades", True, float(T0 + 1), "", "")
    assert got[1] == FeedStatus("binance", "trades", True, float(T0), "", "BTC")
    assert got[2] == FeedStatus("binance", "trades", False, float(T0 + 9), "stale", "ETH")
    sol = got[3].symbol                                                                 # venue text: cleaned
    assert sol.startswith("SOL ") and len(sol) <= 64 and not any(ch in sol for ch in "\n\x1b\u202e")
    s.set_feed_status(SimpleNamespace(source="bybit", kind="ctx", ok=True, last_ts=None, detail=""))   # no symbol
    assert s.feed_statuses()[-1] == FeedStatus("bybit", "ctx", True, None, "", "")


def test_put_and_get_hold_json_values():
    s = PerpsStore()
    s.put("perps_last_bar", {"BTC": T0, "ETH": T0 + 60})
    s.put("trigger_ids:base", [["BTC-long-breakout-94000", NOW]])
    s.put("third", 1 / 3)
    s.put("nothing", None)
    assert s.get("perps_last_bar") == {"BTC": T0, "ETH": T0 + 60}
    assert s.get("trigger_ids:base") == [["BTC-long-breakout-94000", NOW]]
    assert s.get("third") == 1 / 3
    assert s.get("nothing", "a default") is None             # a stored null is a value, not a miss
    assert s.get("missing") is None and s.get("missing", default=7) == 7
    s.put("perps_last_bar", {"BTC": T0 + 120})
    assert s.get("perps_last_bar") == {"BTC": T0 + 120}


def test_put_many_writes_all_of_its_items_or_none():
    s = PerpsStore()
    s.put_many({"a": 1, "b": [1, 2], "c": {"x": "y"}})
    assert (s.get("a"), s.get("b"), s.get("c")) == (1, [1, 2], {"x": "y"})
    with pytest.raises(TypeError):
        s.put_many({"d": 1, "e": object()})
    assert s.get("d") is None
    refuse_inserts(s, "kv", when="NEW.key = 'g'")
    with pytest.raises(sqlite3.IntegrityError):
        s.put_many({"f": 1, "g": 2, "h": 3})
    assert (s.get("f"), s.get("g"), s.get("h")) == (None, None, None)


# ---------------------------------------------------------------- retention

def test_prune_keeps_each_kind_of_row_for_its_retention(tmp_path):
    path = tmp_path / "perps.sqlite"
    s = PerpsStore(path)

    def ago(days: float) -> float:
        return NOW - days * DAY

    def bar(days: float) -> Bar:
        return Bar(int(ago(days)), 100.0, 101.0, 99.0, 100.5, 3.0, src="binance")

    for days in (91, 90, 89):                                  # decisions: 90 days, the boundary kept
        s.record_decision(Decision(ts=ago(days), symbol="BTC", variant="base", action="skip", code="score"))
    s.save_bars("BTC", "1m", [bar(121), bar(119)])            # 1m bars: 120 days
    s.save_bars("BTC", "1h", [bar(500), bar(300)])            # other bars: 400 days
    s.save_bars("BTC", "1w", [bar(500)])
    s.save_bars("BTC", "1d", [bar(2000), bar(500)])           # 1d bars: never
    for days in (121, 119):                                   # ctx: 120 days
        s.record_ctx(MarketCtx("BTC", ago(days), "binance", mark=100.0))
    old = make_pos(id="base-BTC-old", opened_at=ago(3000))    # positions and trades: never
    young = make_pos(id="base-ETH-young", symbol="ETH", opened_at=ago(399))
    s.open_position(old, make_fill(old, 0, ago(401), "entry", old.entry, old.qty, 0.5))
    s.open_position(young, make_fill(young, 0, ago(399), "entry", young.entry, young.qty, 0.5))
    ancient = make_trade(old, closed_at=ago(2999), qty=0.01, partial=True, reason="partial")
    rest = dataclasses.replace(old, qty=0.01)
    s.close_position(ancient, make_fill(old, 1, ago(401), "partial", old.entry, 0.01, 0.5), remaining=rest)
    for days in (401, 399):                                   # fills, equity, funding, settlements, shadow: 400
        s.record_equity(ago(days), "base", 1000.0, 0.0, 0.0, 1)
        s.record_funding(ago(days), "base", young.id, "ETH", 0.0001, 0.05, young)
        s.record_settlement("BTC", ago(days), 0.0001, 8.0, "binance", False)
        s.record_shadow(make_shadow(ts=ago(days)))
    s.put("perps_last_bar", {"BTC": T0})
    s.set_feed_status(FeedStatus("binance", "trades", True, ago(1000)))

    counts = []
    while not counts or counts[-1]:
        counts.append(s.prune(NOW, RETENTION))
    assert sum(counts) == 11 and counts[-1] == 0
    assert [d.ts for d in s.decisions(limit=None)] == [ago(90), ago(89)]
    assert [b.t for b in s.bars("BTC", "1m")] == [int(ago(119))]
    assert [b.t for b in s.bars("BTC", "1h")] == [int(ago(300))]          # the 500-day-old 1h bar is gone
    assert s.bars("BTC", "1w") == []
    assert [b.t for b in s.bars("BTC", "1d")] == [int(ago(2000)), int(ago(500))]   # 2000 days old, kept
    assert [c.ts for c in s.ctx_series("BTC", 0.0)] == [ago(119)]
    assert s.equity_series("base") == [(ago(399), 1000.0)]
    assert s.settlements("BTC", 0.0) == [(ago(399), 0.0001, 8.0)]
    assert [o.ts for o in s.shadow()] == [ago(399)]
    assert query(path, "SELECT id FROM fills ORDER BY id") == [(f"{young.id}:0",)]
    assert query(path, "SELECT ts FROM funding") == [(ago(399),)]
    assert {p.id for p in s.positions()} == {old.id, young.id}
    assert s.trades() == [ancient]
    assert s.get("perps_last_bar") == {"BTC": T0} and len(s.feed_statuses()) == 1


def test_prune_deletes_at_most_batch_rows_per_call_across_tables():
    s = PerpsStore()
    for i in range(7):
        s.record_decision(Decision(ts=NOW - 100 * DAY + i, symbol="BTC", variant="base", action="skip"))
    for i in range(5):
        s.record_equity(NOW - 500 * DAY + i, "base", 1000.0, 0.0, 0.0, 0)
    assert [s.prune(NOW, RETENTION, batch=5) for _ in range(4)] == [5, 5, 2, 0]
    assert s.decisions(limit=None) == [] and s.equity_series("base") == []


def test_prune_reaches_every_symbol_timeframe_and_book():
    s = PerpsStore()
    old, young = NOW - 1000 * DAY, NOW - 10 * DAY
    for symbol in ("BTC", "ETH", "SOL"):
        for tf in ("1m", "5m", "15m", "4h", "1d"):
            s.save_bars(symbol, tf, [Bar(int(old), 1.0, 1.0, 1.0, 1.0, 1.0), Bar(int(young), 1.0, 1.0, 1.0, 1.0, 1.0)])
        s.record_ctx(MarketCtx(symbol, old, "binance"))
        s.record_ctx(MarketCtx(symbol, young, "binance"))
        s.record_settlement(symbol, old, 0.0001, 8.0, "binance", False)
        s.record_settlement(symbol, young, 0.0001, 8.0, "binance", False)
    for book in ("base", "quick", "score80", "night"):
        s.record_equity(old, book, 1000.0, 0.0, 0.0, 0)
        s.record_equity(young, book, 1000.0, 0.0, 0.0, 0)
    total = 0
    while (n := s.prune(NOW, RETENTION, batch=7)):
        assert n <= 7
        total += n
    assert total == 3 * 4 + 3 + 3 + 4                  # bars (1d kept), ctx, settlements, equity
    for symbol in ("BTC", "ETH", "SOL"):
        for tf in ("1m", "5m", "15m", "4h"):
            assert [b.t for b in s.bars(symbol, tf)] == [int(young)]
        assert [b.t for b in s.bars(symbol, "1d")] == [int(old), int(young)]
        assert [c.ts for c in s.ctx_series(symbol, 0.0)] == [young]
        assert [x[0] for x in s.settlements(symbol, 0.0)] == [young]
    for book in ("base", "quick", "score80", "night"):
        assert s.equity_series(book) == [(young, 1000.0)]


def test_each_prune_call_ends_with_a_passive_checkpoint(tmp_path, traced):
    _calls, statements = traced
    s = PerpsStore(tmp_path / "perps.sqlite")
    s.record_decision(Decision(ts=NOW - 100 * DAY, symbol="BTC", variant="base", action="skip"))
    for expected in (1, 0):
        statements.clear()
        assert s.prune(NOW, RETENTION) == expected
        assert re.fullmatch(r"PRAGMA\s+wal_checkpoint\(PASSIVE\)", statements[-1], re.IGNORECASE)
        assert "COMMIT" in statements[:-1]


def test_prune_with_unusable_retention_deletes_nothing_and_missing_keys_use_the_defaults():
    s = PerpsStore()
    s.record_decision(Decision(ts=NOW - 1000 * DAY, symbol="BTC", variant="base", action="skip"))
    s.save_bars("BTC", "1m", [Bar(int(NOW - 1000 * DAY), 1.0, 1.0, 1.0, 1.0, 1.0)])
    s.record_ctx(MarketCtx("BTC", NOW - 1000 * DAY, "binance"))
    s.record_equity(NOW - 1000 * DAY, "base", 1.0, 0.0, 0.0, 0)
    assert s.prune(NOW, {"decisions": None, "bars_1m": 0, "ctx": -5, "other": math.nan}) == 0
    assert s.prune(NOW, {"decisions": True, "bars_1m": "120", "ctx": math.inf, "other": -1}) == 0
    assert len(s.decisions(limit=None)) == 1
    assert s.prune(NOW, {}) == 4                                  # the config defaults apply
    assert s.prune(NOW, {}) == 0


def test_prune_refuses_a_bad_batch_or_time():
    s = PerpsStore()
    for batch in (0, -1, 2.5, True):
        with pytest.raises(ValueError):
            s.prune(NOW, RETENTION, batch=batch)
    with pytest.raises(ValueError):
        s.prune(math.nan, RETENTION)


def test_prune_refuses_a_time_in_milliseconds_and_deletes_nothing():
    # venue APIs speak milliseconds; a clock mixed up that way would make every row look years old
    s = PerpsStore()
    s.record_decision(Decision(ts=NOW - DAY, symbol="BTC", variant="base", action="skip"))
    s.save_bars("BTC", "1m", [Bar(int(NOW) - 3600, 1.0, 1.0, 1.0, 1.0, 1.0, src="binance")])
    s.record_equity(NOW - 60, "base", 1000.0, 0.0, 0.0, 0)
    for now in (NOW * 1000, math.inf):
        with pytest.raises(ValueError):
            s.prune(now, RETENTION)
    assert len(s.decisions()) == 1 and len(s.bars("BTC", "1m")) == 1 and len(s.equity_series("base")) == 1


# ---------------------------------------------------------------- lifecycle

def test_close_is_idempotent_and_a_closed_store_says_so(tmp_path):
    s = PerpsStore(tmp_path / "perps.sqlite")
    s.close()
    s.close()
    with pytest.raises(StoreError, match="closed"):
        s.get("k")
    with pytest.raises(StoreError, match="closed"):
        s.put("k", 1)


def test_the_store_can_be_used_from_a_worker_thread(tmp_path):
    s = PerpsStore(tmp_path / "perps.sqlite")
    errors: list[BaseException] = []

    def work():
        try:
            s.put("from_thread", 1)
            s.record_equity(float(T0), "base", 1000.0, 0.0, 0.0, 0)
        except BaseException as exc:          # noqa: BLE001 - reported below
            errors.append(exc)

    worker = threading.Thread(target=work)
    worker.start()
    worker.join()
    assert errors == [] and s.get("from_thread") == 1 and s.equity_series("base") == [(T0, 1000.0)]


# ---------------------------------------------------------------- a clean start (perps.fresh_start)

def used_store(path: Path) -> PerpsStore:
    """A store with a row in every table: one open position, one closed trade, and what the market left."""
    s = PerpsStore(path)
    held = make_pos()
    s.open_position(held, make_fill(held, 0, float(T0), "entry", held.entry, held.qty, 0.94))
    gone = make_pos(id="base-ETH-1735689600001", symbol="ETH")
    s.open_position(gone, make_fill(gone, 0, float(T0), "entry", gone.entry, gone.qty, 0.94))
    s.close_position(make_trade(gone), make_fill(gone, 1, float(T0 + 3600), "exit", gone.stop, gone.qty, 0.96))
    s.record_funding(float(T0 + 600), "base", held.id, "BTC", 0.0001, 0.19, held)
    s.record_decision(Decision(ts=float(T0), symbol="BTC", variant="base", action="skip", code="score"))
    s.record_shadow(make_shadow())
    s.record_equity(float(T0 + 300), "base", 984.8, -15.2, 0.0, 1)
    s.record_ctx(MarketCtx("BTC", float(T0), "binance", mark=94_000.0))
    s.record_settlement("BTC", float(T0), 0.0001, 8.0, "binance", False)
    s.save_bars("BTC", "1m", [Bar(T0, 1.0, 1.0, 1.0, 1.0, 1.0, src="binance")])
    s.set_feed_status(FeedStatus("binance", "trades", True))
    s.put_many({"perps_setups": [{"name": "07", "version": "abc1234", "since": float(T0)}],     # the desk's note
                "flow_days:BTC": {"rows": [[20_818, 1.0]], "absent": []}})                          # the market's
    return s


def rows_in(s: PerpsStore) -> dict[str, int]:
    return {table: s._db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in sorted(SPEC_TABLES)}


def test_a_store_without_a_trade_a_position_or_an_account_value_holds_no_record(tmp_path):
    s = PerpsStore(tmp_path / "perps.sqlite")
    assert s.has_record() is False
    s.save_bars("BTC", "1m", [Bar(T0, 1.0, 1.0, 1.0, 1.0, 1.0, src="binance")])
    s.put("perps_venue", "hyperliquid")
    assert s.has_record() is False                         # what the market left is no record of the accounts
    s.record_equity(float(T0), "base", 1000.0, 0.0, 0.0, 0)
    assert s.has_record() is True
    assert used_store(tmp_path / "used.sqlite").has_record() is True


def test_copy_to_writes_a_whole_copy_that_opens_as_a_store_of_its_own(tmp_path):
    s = used_store(tmp_path / "perps.sqlite")
    before = rows_in(s)
    copy = tmp_path / "perps-archive" / "before-08" / "perps.sqlite"      # the folders are made
    s.copy_to(copy)
    assert rows_in(s) == before                                           # the store itself is as it was
    old = PerpsStore(copy, readonly=True)
    try:
        assert [(t.id, t.net) for t in old.trades()] == [("base-ETH-1735689600001", -15.2)]
        assert [p.id for p in old.positions()] == ["base-BTC-1735689600000"]
        assert old.realized("base") == -15.2 and old.equity_series("base") == [(T0 + 300, 984.8)]
        assert old.get("perps_setups") == [{"name": "07", "version": "abc1234", "since": float(T0)}]
        assert len(old.bars("BTC", "1m")) == 1 and len(old.shadow()) == 1 and len(old.decisions()) == 1
    finally:
        old.close()
    s.put("later", 1)                                                     # the copy is a file of its own
    assert query(copy, "SELECT COUNT(*) FROM kv WHERE key = 'later'") == [(0,)]


def test_copy_to_never_writes_over_a_file(tmp_path):
    s = used_store(tmp_path / "perps.sqlite")
    taken = tmp_path / "taken.sqlite"
    taken.write_bytes(b"someone else's file")
    with pytest.raises(StoreError, match="already exists"):
        s.copy_to(taken)
    assert taken.read_bytes() == b"someone else's file"


def test_start_over_empties_what_the_accounts_wrote_and_leaves_what_the_market_left(tmp_path):
    path = tmp_path / "perps.sqlite"
    s = used_store(path)
    assert all(rows_in(s).values())                                       # the picture before: a row in every table
    s.start_over({"perps_fresh_start": {"mark": "08", "at": NOW}}, keep=lambda key: key.startswith("flow_days:"))
    left = {"bars": 1, "ctx": 1, "settlements": 1, "feed_status": 1, "kv": 2}
    assert rows_in(s) == {table: left.get(table, 0) for table in SPEC_TABLES}
    assert s.get("perps_fresh_start") == {"mark": "08", "at": NOW}        # what it was handed
    assert s.get("flow_days:BTC") == {"rows": [[20_818, 1.0]], "absent": []} and s.get("perps_setups") is None
    assert s.has_record() is False and s.positions() == [] and s.trades() == [] and s.realized("base") == 0.0
    assert s.equity_series("base") == [] and s.decisions() == [] and s.shadow() == []
    assert len(s.bars("BTC", "1m")) == 1 and len(s.ctx_series("BTC", 0)) == 1 and len(s.settlements("BTC", 0)) == 1
    fresh = make_pos(id="base-SOL-1767225600000", symbol="SOL")           # and it is a working store
    s.open_position(fresh, make_fill(fresh, 0, NOW, "entry", fresh.entry, fresh.qty, 0.94))
    s.close()
    again = PerpsStore(path)                                              # the next start opens the same file
    assert [p.symbol for p in again.positions()] == ["SOL"] and again.trades() == []
    again.close()


def test_start_over_keeps_no_note_it_is_not_told_to_keep(tmp_path):
    s = used_store(tmp_path / "perps.sqlite")
    s.start_over({})
    assert rows_in(s)["kv"] == 0 and rows_in(s)["trades"] == 0 and rows_in(s)["bars"] == 1


def test_start_over_writes_what_it_is_handed_over_a_note_it_kept(tmp_path):
    s = used_store(tmp_path / "perps.sqlite")
    s.start_over({"flow_days:BTC": "new"}, keep=lambda key: True)
    assert s.get("flow_days:BTC") == "new" and s.get("perps_setups") is not None and s.trades() == []


def test_start_over_is_all_or_nothing(tmp_path):
    s = used_store(tmp_path / "perps.sqlite")
    before = rows_in(s)
    refuse_inserts(s, "kv")
    with pytest.raises(sqlite3.DatabaseError):
        s.start_over({"perps_fresh_start": {"mark": "08", "at": NOW}})
    assert rows_in(s) == before and s.get("perps_fresh_start") is None
    s = used_store(tmp_path / "second.sqlite")                            # a keep rule that fails halfway
    with pytest.raises(ZeroDivisionError):
        s.start_over({"perps_fresh_start": 1}, keep=lambda key: 1 / 0)
    assert rows_in(s) == before and s.get("perps_fresh_start") is None and len(s.trades()) == 1


def test_a_reader_cannot_copy_over_or_start_over(tmp_path):
    used_store(tmp_path / "perps.sqlite").close()
    r = PerpsStore(tmp_path / "perps.sqlite", readonly=True)
    with pytest.raises(StoreError, match="read-only"):
        r.start_over({})
    assert len(r.trades()) == 1
