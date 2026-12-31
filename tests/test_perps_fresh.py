"""fresh.py: perps.fresh_start lets a setup begin with its starting money and nothing behind it.

The record so far is put away whole, as a store of its own, before the accounts are emptied; when it cannot be
put away nothing is emptied. What the market left stays. Every file lives under tmp_path, and every number is
made up.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from ctmc.perps import fresh
from ctmc.perps.models import Bar, ClosedTrade, Position
from ctmc.perps.store import PerpsStore, StoreError

NOW = 1_798_756_000.0                 # Thu Dec 31 2026
OPENED = NOW - 86_400.0


def position(book: str, coin: str) -> Position:
    return Position(id=f"{book}-{coin}-1", variant=book, symbol=coin, side="long", opened_at=OPENED, entry=100.0,
                    qty=2.0, leverage=2.0, margin=100.0, stop=95.0, initial_stop=95.0, liq_price=60.0, r_usd=10.0,
                    r_dist=5.0, score=66.0, kind="breakout", trigger_id=f"{coin}-long-breakout-100", venue="test",
                    meta={})


def fill(pos: Position, seq: int, ts: float, kind: str) -> dict:
    return {"id": f"{pos.id}:{seq}", "ts": ts, "variant": pos.variant, "symbol": pos.symbol, "side": pos.side,
            "kind": kind, "px": pos.entry, "qty": pos.qty, "fee": 0.1, "reason": kind}


def lose(store: PerpsStore, book: str, coin: str, net: float) -> None:
    """One closed losing trade of `book`."""
    pos = position(book, coin)
    store.open_position(pos, fill(pos, 0, OPENED, "entry"))
    store.close_position(
        ClosedTrade(id=pos.id, variant=book, symbol=coin, side="long", opened_at=OPENED, closed_at=NOW - 3600.0,
                    entry=100.0, exit=95.0, qty=2.0, leverage=2.0, margin=100.0, gross=net + 0.2, fees=0.2,
                    funding=0.0, net=net, r_multiple=-1.0, reason="stop_initial"),
        fill(pos, 1, NOW - 3600.0, "exit"))


def used(path: Path) -> PerpsStore:
    """A desk two days in: the short-term book lost $201.66 and holds SOL, the buyers' account holds BTC."""
    store = PerpsStore(path)
    lose(store, "base", "ETH", -201.66)
    for book, coin in (("base", "SOL"), ("flow", "BTC")):
        held = position(book, coin)
        store.open_position(held, fill(held, 0, OPENED, "entry"))
    store.record_equity(NOW - 300.0, "base", 798.34, -201.66, 0.0, 1)
    store.save_bars("BTC", "1m", [Bar(int(NOW) // 60 * 60 - 60, 1.0, 1.0, 1.0, 1.0, 1.0, src="hyperliquid")])
    store.put_many({**DESK_NOTES, **MARKET_NOTES})
    return store


# What the desk noted about its accounts, and what it keeps of the market: both under kv.
DESK_NOTES = {"flow_refills": [[OPENED, 2500.0]], "flow_state": {"traded": 20818, "told": 20818},
              "flow_plan": {"day": 20818}, "perps_starts": [OPENED], "perps_health": {"ts": NOW - 5.0},
              "perps_setups": [{"name": "07 · Follow the buyers", "version": "8af4d19", "since": OPENED}],
              "perps_last_bar": {"BTC": 1_798_755_900}, "alert_state": {"v": 1}, "trigger_ids:base": {"x": 1}}
MARKET_NOTES = {"perps_venue": "hyperliquid", "flow_usd": {"BTC": [[20818, 1e9]]},
                "flow_days:BTC": {"rows": [[20818, 1.0]], "absent": []}, "flow_funding:BTC": [[20818, 0.0001]]}


def archive(tmp_path: Path, name: str = "before-08") -> Path:
    return tmp_path / "perps-archive" / name / "perps.sqlite"


def test_without_a_mark_nothing_happens(tmp_path):
    store = used(tmp_path / "perps.sqlite")
    for mark in (None, ""):
        assert fresh.start_fresh(store, tmp_path, mark, NOW) is None
    assert len(store.trades()) == 1 and len(store.positions()) == 2
    assert store.get(fresh.KEY) is None and not (tmp_path / "perps-archive").exists()


def test_a_store_without_a_record_is_only_marked(tmp_path):
    """A first start (a new VM, a smoke run): there is nothing to put away."""
    store = PerpsStore(tmp_path / "perps.sqlite")
    done = fresh.start_fresh(store, tmp_path, "08", NOW)
    assert done == {"mark": "08", "at": NOW, "archive": None, "trades": 0, "open": 0}
    assert store.get(fresh.KEY) == done and not (tmp_path / "perps-archive").exists()
    assert fresh.start_fresh(store, tmp_path, "08", NOW + 60) is None


def test_the_record_so_far_is_put_away_whole_and_the_store_starts_empty(tmp_path):
    store = used(tmp_path / "perps.sqlite")
    done = fresh.start_fresh(store, tmp_path, "08", NOW)
    assert done == {"mark": "08", "at": NOW, "archive": "perps-archive/before-08", "trades": 1, "open": 2}
    # the accounts are as new: no trade, no position, no money added, nothing the desk noted about them
    assert store.trades() == [] and store.positions() == [] and store.realized("base") == 0.0
    assert store.equity_series("base") == [] and store.has_record() is False
    assert {key: store.get(key) for key in DESK_NOTES} == dict.fromkeys(DESK_NOTES)
    assert store.get(fresh.KEY) == done and store.get(fresh.PENDING) is None
    # what the market left stays: the start that follows loads its history as after any restart
    assert len(store.bars("BTC", "1m")) == 1 and {key: store.get(key) for key in MARKET_NOTES} == MARKET_NOTES
    # and everything it held is in the archive, a store of its own
    old = PerpsStore(archive(tmp_path), readonly=True)
    try:
        assert [(t.variant, t.symbol, t.net) for t in old.trades()] == [("base", "ETH", -201.66)]
        assert sorted((p.variant, p.symbol) for p in old.positions()) == [("base", "SOL"), ("flow", "BTC")]
        assert old.equity_series("base") == [(NOW - 300.0, 798.34)] and len(old.bars("BTC", "1m")) == 1
        assert {key: old.get(key) for key in DESK_NOTES | MARKET_NOTES} == DESK_NOTES | MARKET_NOTES
        assert old.get(fresh.KEY) is None
    finally:
        old.close()


def test_only_the_notes_the_market_data_is_kept_under_stay(tmp_path):
    """Named by the code that writes them, so a renamed key fails here; a note nobody has listed goes."""
    from ctmc.perps import flow_data
    for key in (flow_data._key("BTC"), flow_data._funding_key("kPEPE"), "perps_venue", "flow_usd"):
        assert fresh.is_market(key), key
    for key in (*DESK_NOTES, fresh.KEY, fresh.PENDING, "a_note_added_later", "flow_days", "perps_venue2"):
        assert not fresh.is_market(key), key
    assert all(fresh.is_market(key) for key in MARKET_NOTES)


def test_one_mark_starts_over_once(tmp_path):
    """A restart, or new code under the same mark, carries on."""
    store = used(tmp_path / "perps.sqlite")
    fresh.start_fresh(store, tmp_path, "08", NOW)
    lose(store, "base", "SOL", -10.0)
    assert fresh.start_fresh(store, tmp_path, "08", NOW + 3600) is None
    assert [t.net for t in store.trades()] == [-10.0]
    assert sorted(p.name for p in (tmp_path / "perps-archive").iterdir()) == ["before-08"]


def test_a_new_mark_starts_over_again_beside_the_first_archive(tmp_path):
    store = used(tmp_path / "perps.sqlite")
    fresh.start_fresh(store, tmp_path, "08", NOW)
    lose(store, "base", "SOL", -10.0)
    done = fresh.start_fresh(store, tmp_path, "09", NOW + 3600)
    assert done == {"mark": "09", "at": NOW + 3600, "archive": "perps-archive/before-09", "trades": 1, "open": 0}
    assert store.trades() == []
    old = PerpsStore(archive(tmp_path, "before-09"), readonly=True)
    try:
        assert [t.net for t in old.trades()] == [-10.0] and old.get(fresh.KEY)["mark"] == "08"
    finally:
        old.close()
    assert archive(tmp_path).exists()


def test_an_archive_that_is_already_there_is_never_written_over(tmp_path):
    """A mark used a second time, or a folder someone made: the record goes beside it."""
    store = used(tmp_path / "perps.sqlite")
    archive(tmp_path).parent.mkdir(parents=True)
    archive(tmp_path).write_bytes(b"an earlier record")
    done = fresh.start_fresh(store, tmp_path, "08", NOW)
    assert done["archive"] == "perps-archive/before-08-2" and store.trades() == []
    assert archive(tmp_path).read_bytes() == b"an earlier record"
    old = PerpsStore(archive(tmp_path, "before-08-2"), readonly=True)
    try:
        assert len(old.trades()) == 1
    finally:
        old.close()


def test_what_a_start_that_was_cut_off_left_behind_is_cleared_away(tmp_path):
    """The copy is written under another name and takes the archive's name only once it was checked, so a
    half-written copy (the power went, the container was stopped) is never taken for an archive."""
    store = used(tmp_path / "perps.sqlite")
    half = archive(tmp_path).with_name("perps.sqlite.part")
    half.parent.mkdir(parents=True)
    half.write_bytes(b"SQLite format 3\x00 and then the power went")
    done = fresh.start_fresh(store, tmp_path, "08", NOW)
    assert done["archive"] == "perps-archive/before-08" and store.trades() == []
    assert sorted(p.name for p in archive(tmp_path).parent.iterdir()) == ["perps.sqlite"]
    old = PerpsStore(archive(tmp_path), readonly=True)
    try:
        assert len(old.trades()) == 1 and len(old.positions()) == 2
    finally:
        old.close()


def test_a_copy_that_fails_leaves_the_accounts_as_they_were_and_says_why(tmp_path, monkeypatch):
    store = used(tmp_path / "perps.sqlite")

    def refuse(self, path):
        raise StoreError("cannot copy: disk I/O error")
    monkeypatch.setattr(PerpsStore, "copy_to", refuse)
    done = fresh.start_fresh(store, tmp_path, "08", NOW)
    assert done == {"mark": "08", "at": NOW, "why": "cannot copy: disk I/O error"}
    assert len(store.trades()) == 1 and len(store.positions()) == 2 and store.get(fresh.KEY) is None
    assert store.get(fresh.PENDING) == done


def test_too_little_disk_for_the_copy_is_refused_before_anything_is_written(tmp_path, monkeypatch):
    store = used(tmp_path / "perps.sqlite")
    monkeypatch.setattr(fresh.shutil, "disk_usage", lambda path: shutil._ntuple_diskusage(10**9, 10**9 - 1000, 1000))
    done = fresh.start_fresh(store, tmp_path, "08", NOW)
    assert "disk" in done["why"] and len(store.trades()) == 1
    assert not (tmp_path / "perps-archive").exists()


def test_an_emptying_that_fails_takes_its_copy_back(tmp_path, monkeypatch):
    """All or nothing: no archive is left that says the desk started over when it did not."""
    store = used(tmp_path / "perps.sqlite")

    def refuse(self, items, keep=None):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(PerpsStore, "start_over", refuse)
    done = fresh.start_fresh(store, tmp_path, "08", NOW)
    assert done["why"] == "database is locked" and len(store.trades()) == 1 and len(store.positions()) == 2
    assert not archive(tmp_path).exists()


def test_a_start_that_could_not_be_made_is_tried_again_at_the_next_start(tmp_path, monkeypatch):
    store = used(tmp_path / "perps.sqlite")
    with monkeypatch.context() as patch:
        patch.setattr(PerpsStore, "copy_to", lambda self, path: (_ for _ in ()).throw(StoreError("no room")))
        assert fresh.start_fresh(store, tmp_path, "08", NOW)["why"] == "no room"
    done = fresh.start_fresh(store, tmp_path, "08", NOW + 60)
    assert done["archive"] == "perps-archive/before-08" and store.trades() == []
    assert store.get(fresh.PENDING) is None


def test_a_copy_that_does_not_hold_the_record_is_not_trusted(tmp_path, monkeypatch):
    """The store is emptied only after the copy was opened and found to hold every trade and position."""
    store = used(tmp_path / "perps.sqlite")

    def empty_copy(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        PerpsStore(path).close()
    monkeypatch.setattr(PerpsStore, "copy_to", empty_copy)
    done = fresh.start_fresh(store, tmp_path, "08", NOW)
    assert "copy" in done["why"] and len(store.trades()) == 1 and not archive(tmp_path).exists()


def test_the_copy_is_on_the_disk_before_anything_is_emptied(tmp_path, monkeypatch):
    """SQLite syncs nothing of the file VACUUM INTO writes. After a power cut the emptied store may be on the disk
    and its copy not, so the copy and every folder name it is found under are synced first."""
    store = used(tmp_path / "perps.sqlite")
    order: list = []
    sync, empty = os.fsync, PerpsStore.start_over

    def synced(fd):
        order.append(os.fstat(fd).st_ino)
        sync(fd)

    def emptied(self, items, keep=None):
        order.append("emptied")
        empty(self, items, keep)
    monkeypatch.setattr(fresh.os, "fsync", synced)
    monkeypatch.setattr(PerpsStore, "start_over", emptied)
    assert fresh.start_fresh(store, tmp_path, "08", NOW)["archive"] == "perps-archive/before-08"
    before = order[:order.index("emptied")]
    folder = archive(tmp_path).parent
    assert archive(tmp_path).stat().st_ino in before                                   # the copy itself
    assert {folder.stat().st_ino, folder.parent.stat().st_ino, tmp_path.stat().st_ino} <= set(before)


def test_a_copy_the_disk_cannot_take_empties_nothing(tmp_path, monkeypatch):
    store = used(tmp_path / "perps.sqlite")

    def refuse(fd):
        raise OSError(5, "Input/output error")
    monkeypatch.setattr(fresh.os, "fsync", refuse)
    done = fresh.start_fresh(store, tmp_path, "08", NOW)
    assert "Input/output error" in done["why"] and len(store.trades()) == 1 and len(store.positions()) == 2
    assert store.get(fresh.KEY) is None and not (tmp_path / "perps-archive").exists()


def test_a_record_that_cannot_be_counted_is_left_alone_and_does_not_stop_the_desk(tmp_path, monkeypatch):
    """The count runs before the copy. When it fails, the desk is told why and starts with what it has."""
    store = used(tmp_path / "perps.sqlite")

    def unreadable(self, *args, **kwargs):
        raise StoreError("trade x piece 0 cannot be read")
    with monkeypatch.context() as patch:
        patch.setattr(PerpsStore, "trades", unreadable)
        done = fresh.start_fresh(store, tmp_path, "08", NOW)
    assert done == {"mark": "08", "at": NOW, "why": "trade x piece 0 cannot be read"}
    assert len(store.trades()) == 1 and store.get(fresh.KEY) is None and not (tmp_path / "perps-archive").exists()


@pytest.mark.parametrize("mark", ["../08", "08/x", ".hidden", "a b"])
def test_a_mark_that_is_no_plain_word_is_refused(tmp_path, mark):
    """config.py refuses these first; a folder name is never built from one all the same."""
    store = used(tmp_path / "perps.sqlite")
    with pytest.raises(ValueError):
        fresh.start_fresh(store, tmp_path, mark, NOW)
    assert len(store.trades()) == 1 and not (tmp_path / "perps-archive").exists()
