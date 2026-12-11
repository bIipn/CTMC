"""Foundation: config defaults, the store's new columns and transactions, and pacing.

All offline. Coins are made-up names ("MintAAA"), never real addresses.
"""
from __future__ import annotations

import inspect
import sqlite3
from pathlib import Path

import pytest
import yaml

from ctmc import config, pacing
from ctmc.models import Position
from ctmc.pacing import VET_COST, Budget, ShadowGate, limits
from ctmc.storage import Store

ROOT = Path(__file__).parents[1]
FIXTURES = Path(__file__).parent / "fixtures"
CFG = config.load(ROOT / "config.yaml")
LEGACY_FLAG = "allow_cluster_entries_without_celebrity"
MISSING = object()


def leaves(d: dict, path: tuple = ()):
    """Every (path, value) of a nested dict; lists count as values."""
    for key, value in d.items():
        if isinstance(value, dict):
            yield from leaves(value, path + (key,))
        else:
            yield path + (key,), value


def dig(d, path: tuple):
    for key in path:
        d = d.get(key, MISSING) if isinstance(d, dict) else MISSING
    return d


class Clock:
    def __init__(self, t: float = 0.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


# ── config ───────────────────────────────────────────────────
def test_old_config_loads():
    path = FIXTURES / "config_before.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert not {"vault", "lanes", "journal"} & set(raw)              # really a file from before the change
    old = config.load(path)
    for where, default in leaves(config.DEFAULTS):                   # every new key has its default ...
        assert dig(old, where) == default, ".".join(where)
    for where, value in leaves(raw):                                 # ... and nothing the file said was lost
        if where != ("celebrities",):
            assert dig(old, where) == value, ".".join(where)
    assert old["celebrities"][0]["handle"] == "example_account"      # the accounts file next to it still resolves
    # attribute access works through the merged sections
    assert old.vault.sweep_pct == 50 and old.lanes.cluster.mode == "shadow" and old.lanes.budget["rugcheck"] == 10
    assert old.bankroll.starting_usd == 500 and old.bankroll.min_order_usd == 5
    assert old.safety.max_rugcheck_score == 1000 and old.safety.lp_min_pool_usd == 5000
    # a loaded config shares nothing with the defaults: changing one never changes the other
    old["lanes"]["cluster"]["mode"] = "live"
    old["hackguard"]["alert_sources"].append("someone")
    assert config.DEFAULTS["lanes"]["cluster"]["mode"] == "shadow"
    assert config.DEFAULTS["hackguard"]["alert_sources"] == ["SolanaFloor", "lookonchain"]
    assert config.load(path).lanes.cluster.mode == "shadow"

    # merge: deep, lists replace, inputs untouched, an empty section keeps the base
    base = {"a": {"x": 1, "y": [1, 2], "deep": {"k": 1, "m": 2}}, "b": 1}
    out = config.merge(base, {"a": {"y": [9], "z": 3, "deep": {"k": 7}}, "c": {"n": 1}, "b": 2})
    assert out == {"a": {"x": 1, "y": [9], "z": 3, "deep": {"k": 7, "m": 2}}, "b": 2, "c": {"n": 1}}
    assert base == {"a": {"x": 1, "y": [1, 2], "deep": {"k": 1, "m": 2}}, "b": 1}
    assert config.merge({"a": {"x": 1}}, {"a": None}) == {"a": {"x": 1}}


def test_shipped_config_matches_code_defaults():
    raw = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))   # the file itself: no defaults mixed in
    for where, default in leaves(config.DEFAULTS):
        assert dig(raw, where) == default, f"config.yaml {'.'.join(where)} differs from the code default"
    for section in ("vault", "lanes", "journal"):                    # new as a whole: no key without a code default
        assert raw[section] == config.DEFAULTS[section], section
    assert {"pausableConfig", "scaledUiAmountConfig"} <= set(raw["safety"]["block_token2022_extensions"])
    loaded = dict(CFG)                                               # loading adds nothing the file does not say
    assert {k: v for k, v in loaded.items() if k != "celebrities"} == {k: v for k, v in raw.items() if k != "celebrities"}
    # the defaults themselves are what the design says: discovery lanes record only, the old lanes trade
    lanes = config.DEFAULTS["lanes"]
    assert [lanes[n]["mode"] for n in ("cluster", "trend", "other")] == ["shadow"] * 3
    assert all(lanes[n]["discovery"] for n in ("cluster", "trend", "other"))
    assert not lanes["cluster"]["force_live"] and not lanes["trend"]["force_live"]
    assert all(lanes[n] == {"mode": "live"} for n in ("celebrity", "caller", "narrative", "wallet", "dip"))
    assert config.DEFAULTS["bankroll"] == {"max_position_pct": 15, "max_position_usd": 0, "min_order_usd": 5}
    assert config.DEFAULTS["vault"] == {"enabled": True, "sweep_pct": 50, "min_sweep_usd": 10, "release_delay_hours": 72}
    assert config.DEFAULTS["hackguard"]["caution_max_pct"] == 3.5


def test_legacy_cluster_flag_mapping(tmp_path, capsys):
    def load_text(text: str):
        (tmp_path / "celebrities.yaml").write_text("[]", encoding="utf-8")
        (tmp_path / "config.yaml").write_text(text, encoding="utf-8")
        cfg = config.load(tmp_path / "config.yaml")
        return cfg, capsys.readouterr().out

    before = (FIXTURES / "config_before.yaml").read_text(encoding="utf-8")
    assert f"{LEGACY_FLAG}: false" in before
    # the old file as shipped (flag false): the lane only records, and nothing is printed
    cfg, said = load_text(before)
    assert cfg.lanes.cluster.mode == "shadow" and cfg.lanes.cluster.force_live is False and said == ""
    # an old file with the flag switched on and no lanes.cluster section: paper-live, at discovery size
    cfg, said = load_text(before.replace(f"{LEGACY_FLAG}: false", f"{LEGACY_FLAG}: true"))
    cluster = cfg.lanes.cluster
    assert cluster.mode == "live" and cluster.force_live is True
    assert cluster.discovery is True and cluster.risk_per_trade_pct == 2 and cluster.max_position_pct == 4
    assert said.strip() == config.LEGACY_CLUSTER_NOTE                # one line explains the change
    assert cfg.lanes.trend.mode == "shadow"                          # no other lane is touched
    assert config.DEFAULTS["lanes"]["cluster"]["mode"] == "shadow"   # and the defaults stay as they are
    # other lanes configured, but not cluster: the flag still counts
    cfg, _ = load_text(yaml.safe_dump({"kol": {LEGACY_FLAG: True}, "lanes": {"trend": {"mode": "off"}}}))
    assert cfg.lanes.cluster.mode == "live" and cfg.lanes.cluster.force_live is True
    assert cfg.lanes.trend.mode == "off" and cfg.lanes.trend.poll_seconds == 300
    # a lanes.cluster section wins over the flag, whatever it says
    for section in ({"mode": "shadow"}, {"mode": "off"}, {"mode": "live"}, {}):
        cfg, said = load_text(yaml.safe_dump({"kol": {LEGACY_FLAG: True}, "lanes": {"cluster": section}}))
        assert cfg.lanes.cluster.mode == section.get("mode", "shadow")
        assert cfg.lanes.cluster.force_live is False and said == ""
    # so flipping the flag in today's shipped file (which has the section) changes nothing
    shipped = (ROOT / "config.yaml").read_text(encoding="utf-8")
    cfg, said = load_text(shipped.replace(f"{LEGACY_FLAG}: false", f"{LEGACY_FLAG}: true"))
    assert cfg.kol[LEGACY_FLAG] is True and cfg.lanes.cluster.mode == "shadow" and said == ""


# ── store ────────────────────────────────────────────────────
def test_save_position_rebuy_updates_row_and_lane(tmp_path):
    store = Store(tmp_path / "t.sqlite")
    first = Position("MintAAA", "AAA", 1.0, 100, 100, opened_at=1000.0, source="@one post 1", profile="early",
                     signal="@one", lane="celebrity", quoted_trip_pct=2.5)
    store.save_position(first)
    (got,) = store.open_positions()
    assert (got.lane, got.quoted_trip_pct, got.opened_at) == ("celebrity", 2.5, 1000.0)
    first.qty = 50                                                   # an ordinary update of the open row
    store.save_position(first)
    (got,) = store.open_positions()
    assert (got.qty, got.lane, got.quoted_trip_pct, got.signal) == (50, "celebrity", 2.5, "@one")
    first.realized_usd = 130
    store.close_position(first, "laddered out")
    assert store.open_positions() == [] and store.buys_since(4000) == 0

    again = Position("MintAAA", "AAA", 2.0, 20, 40, opened_at=5000.0, source="dip after @one", profile="established",
                     signal="dip:@one", lane="dip")                  # bought again later, by another lane, no quote
    store.save_position(again)
    (got,) = store.open_positions()
    assert (got.opened_at, got.signal, got.profile, got.source) == (5000.0, "dip:@one", "established", "dip after @one")
    assert (got.lane, got.quoted_trip_pct) == ("dip", None)
    assert (got.entry_price, got.qty, got.cost_usd) == (2.0, 20, 40)
    assert store.buys_since(4000) == 1 and store.buys_since(4000, "dip:@one") == 1    # counted as a buy of today
    assert store.db.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 1      # still one row per coin


OLD_POSITIONS = """CREATE TABLE positions (
  token TEXT PRIMARY KEY, symbol TEXT, entry_price REAL, qty REAL, cost_usd REAL,
  opened_at REAL, peak_price REAL, initial_taken INTEGER, realized_usd REAL,
  ladder_hits TEXT, source TEXT, profile TEXT, signal TEXT, low_volume_streak INTEGER,
  status TEXT DEFAULT 'open', closed_at REAL, exit_reason TEXT, exit_code TEXT,
  pnl_usd REAL, peak_multiple REAL, exit_multiple REAL, hit_2x INTEGER, entry_latency_s REAL,
  fees_usd REAL DEFAULT 0);
CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT);"""


def test_old_database_gains_columns(tmp_path):
    path = tmp_path / "old.sqlite"
    old = sqlite3.connect(path)
    old.executescript(OLD_POSITIONS)
    old.execute("INSERT INTO positions (token, symbol, entry_price, qty, cost_usd, opened_at, peak_price, initial_taken,"
                " realized_usd, ladder_hits, source, profile, signal, low_volume_streak, status)"
                " VALUES ('MintOLD', 'OLD', 1.0, 10, 10, 100.0, 1.5, 0, 0, '[]', 'src', 'early', '@one', 0, 'open')")
    old.execute("INSERT INTO positions (token, symbol, status, pnl_usd) VALUES ('MintGONE', 'GONE', 'closed', -12.5)")
    old.execute("INSERT INTO kv VALUES ('cash', '432.1')")
    old.commit()
    assert old.execute("PRAGMA user_version").fetchone()[0] == 0
    old.close()

    store = Store(path)
    columns = {r[1] for r in store.db.execute("PRAGMA table_info(positions)")}
    assert {"lane", "quoted_trip_pct"} <= columns
    assert store.db.execute("PRAGMA user_version").fetchone()[0] == 2
    assert store.db.execute("SELECT COUNT(*) FROM vault_ledger").fetchone()[0] == 0   # the new table exists
    (p,) = store.open_positions()                                    # the old row reads back, new fields empty
    assert (p.token, p.signal, p.profile, p.lane, p.quoted_trip_pct) == ("MintOLD", "@one", "early", "", None)
    assert store.get("cash") == 432.1 and store.closed_pnl() == -12.5
    p.lane, p.quoted_trip_pct = "celebrity", 1.25                    # and the new fields can be written
    store.save_position(p)
    store.db.close()

    again = Store(path)                                              # opening twice changes nothing
    (p,) = again.open_positions()
    assert (p.lane, p.quoted_trip_pct) == ("celebrity", 1.25)
    assert again.db.execute("PRAGMA user_version").fetchone()[0] == 2 and again.closed_pnl() == -12.5


def test_txn_commit_and_rollback_and_closed_pnl(tmp_path):
    path = tmp_path / "t.sqlite"
    store = Store(path)
    ledger = "INSERT INTO vault_ledger (ts, kind, usd, locked_after, hwm_after) VALUES (?, 'sweep', ?, ?, ?)"
    with store.txn() as db:                                          # success: both writes land together
        store.put("vault", {"locked": 10})
        db.execute(ledger, (1.0, 10, 10, 20))
    other = Store(path)                                              # a second connection sees them: committed
    assert other.get("vault") == {"locked": 10}
    assert other.db.execute("SELECT kind, usd, locked_after, hwm_after, note FROM vault_ledger").fetchall()[0][:] \
        == ("sweep", 10, 10, 20, "")
    with pytest.raises(RuntimeError):                                # an exception: neither write survives
        with store.txn() as db:
            store.put("vault", {"locked": 99})
            db.execute(ledger, (2.0, 89, 99, 200))
            raise RuntimeError("boom")
    assert store.get("vault") == {"locked": 10} and other.get("vault") == {"locked": 10}
    assert store.db.execute("SELECT COUNT(*) FROM vault_ledger").fetchone()[0] == 1
    # the write lock is taken at BEGIN: a second writer cannot start until the first is done
    other.db.execute("PRAGMA busy_timeout = 0")
    with store.txn():
        with pytest.raises(sqlite3.OperationalError):
            with other.txn():
                pass
    with other.txn():                                                # ... and can afterwards (nothing left open)
        other.put("vault", {"locked": 11})
    assert store.get("vault") == {"locked": 11}

    assert store.closed_pnl() == 0.0                                 # no trades yet
    win = Position("MintWIN", "WIN", 1.0, 100, 100, realized_usd=150.0, fees_usd=2.0)      # +48
    loss = Position("MintLOSS", "LOSS", 1.0, 100, 100, realized_usd=60.0, fees_usd=1.0)    # -41
    held = Position("MintHELD", "HELD", 1.0, 100, 100, realized_usd=500.0)                 # still open: not counted
    for p in (win, loss, held):
        store.save_position(p)
    assert store.closed_pnl() == 0.0
    store.close_position(win, "laddered out")
    store.close_position(loss, "hard stop (-40%)")
    assert store.closed_pnl() == pytest.approx(7.0)
    # the same coin bought again: its banked result stays counted while the row is open again ...
    again = Position("MintWIN", "WIN", 2.0, 25, 50)
    store.save_position(again)
    assert store.closed_pnl() == pytest.approx(7.0)
    again.realized_usd = 40.0
    store.save_position(again)                                       # (an update of the open row adds nothing)
    assert store.closed_pnl() == pytest.approx(7.0)
    store.close_position(again, "hard stop (-20%)")                  # ... and both rounds count once it closes
    assert store.closed_pnl() == pytest.approx(-3.0)
    assert Store(path).closed_pnl() == pytest.approx(-3.0)           # read back after a restart


# ── pacing: Budget ───────────────────────────────────────────
def test_budget_counts_never_refuses_and_has_no_coroutine():
    b = Budget({"jupiter": 3, "dexscreener": 5}, Clock())
    for _ in range(10):                                              # far beyond the limit: still just counted
        assert b.debit("jupiter") is None
    b.debit("dexscreener", 4)
    b.debit("somewhere-else")                                        # a host without a limit is counted too
    assert (b.used("jupiter"), b.used("dexscreener"), b.used("somewhere-else"), b.used("rugcheck")) == (10, 4, 1, 0)
    b.pause(60)
    b.debit("jupiter", 2)                                            # a pause stops discovery, never the counting
    assert b.used("jupiter") == 12

    # nothing in the module can be awaited: no coroutine, no async generator, no asyncio at all
    callables = [f for f in vars(pacing).values() if inspect.isfunction(f) and f.__module__ == pacing.__name__]
    for cls in (Budget, ShadowGate):
        for member in vars(cls).values():
            callables.append(member.fget if isinstance(member, property) else member)
    callables = [f for f in callables if callable(f)]
    names = {f.__name__ for f in callables}
    assert {"limits", "debit", "used", "can", "pause", "paused",
            "offer", "take", "stale", "requeue", "note_tweet", "pending"} <= names
    for f in callables:
        assert not inspect.iscoroutinefunction(f) and not inspect.isasyncgenfunction(f), f.__name__
    assert not hasattr(pacing, "asyncio") and "await " not in inspect.getsource(pacing)
    assert isinstance(ShadowGate.pending, property)
    assert VET_COST == {"jupiter": 2, "rugcheck": 1, "dexscreener": 1}


def test_budget_window_pause_and_can():
    clock = Clock(1000.0)
    b = Budget({"jupiter": 4, "rugcheck": 2, "dexscreener": 10}, clock)
    assert b.can(VET_COST)
    b.debit("jupiter", 2)                                            # 2 used + 2 needed = the limit: still fine
    assert b.can(VET_COST)
    b.debit("jupiter")                                               # 3 used + 2 needed > 4
    assert not b.can(VET_COST)                                       # one short host is enough to say no
    assert b.can({"dexscreener": 1, "rugcheck": 2}) and not b.can({"dexscreener": 1, "rugcheck": 3})
    assert not b.can({"dexscreener": 1, "unlisted-host": 1})         # a host without a limit has no budget
    clock.t += 59.9                                                  # calls are remembered for 60 seconds ...
    assert b.used("jupiter") == 3 and not b.can(VET_COST)
    clock.t += 0.1                                                   # ... and forgotten after that
    assert b.used("jupiter") == 0 and b.can(VET_COST)

    b.debit("rugcheck", 2)                                           # the window slides: old calls leave one by one
    clock.t += 30
    b.debit("rugcheck")
    assert b.used("rugcheck") == 3
    clock.t += 30
    assert b.used("rugcheck") == 1
    clock.t += 30
    assert b.used("rugcheck") == 0

    assert not b.paused()
    b.pause(60)
    assert b.paused() and not b.can(VET_COST) and not b.can({})      # paused: no to everything
    b.pause(5)                                                       # a shorter pause never shortens a longer one
    clock.t += 59.9
    assert b.paused() and not b.can(VET_COST)
    clock.t += 0.1
    assert not b.paused() and b.can(VET_COST)


def test_keyless_budget_never_allows_a_vet():
    assert limits(CFG, keyed=False) == {"jupiter": 24, "dexscreener": 240, "rugcheck": 10}
    assert limits(CFG, keyed=False)["jupiter"] == CFG["lanes"]["budget"]["jupiter_keyless"]
    assert limits(CFG, keyed=True)["jupiter"] == CFG["lanes"]["budget"]["jupiter_keyed"] == 48
    assert limits({"lanes": {"budget": {"jupiter_keyless": 7}}}, keyed=False) == {"jupiter": 7, "dexscreener": 240, "rugcheck": 10}

    def feed(keyed: bool) -> list[bool]:
        """The price feed alone: one Jupiter call every 2 s. Could a vet start, second by second?"""
        clock = Clock()
        b = Budget(limits(CFG, keyed), clock)
        answers = []
        for second in range(0, 600):
            clock.t = float(second)
            if second % 2 == 0:
                b.debit("jupiter")
            if second >= 60:                                         # once the feed has run for a full window
                assert b.used("jupiter") == 30
                answers.append(b.can(VET_COST) or b.can({"jupiter": 1}))
        return answers

    assert not any(feed(keyed=False))                                # keyless: never room, not even for one call
    assert all(feed(keyed=True))                                     # with the free key there is

    # and in the first minute, before the feed has filled the window, the gate itself says no
    clock = Clock()
    fresh = Budget(limits(CFG, keyed=False), clock)
    gate = ShadowGate(fresh, CFG, keyed=False, clock=clock)
    assert fresh.can(VET_COST)                                       # the budget alone would still allow it here
    assert gate.offer("trend", "MintAAA", {"mint": "MintAAA", "lane": "trend"}) == "budget.no_key"
    assert gate.pending == 0 and gate.take(buying=False) is None and gate.stale() == []
    clock.t = 30.0
    assert gate.offer("trend", "MintAAA", {"mint": "MintAAA", "lane": "trend"}) == "budget.cooldown"   # recorded once
    assert gate.take(buying=False) is None


# ── pacing: ShadowGate ───────────────────────────────────────
def make_gate(keyed: bool = True, **lanes):
    clock = Clock()
    cfg = config.merge(CFG, {"lanes": lanes})
    budget = Budget(limits(cfg, keyed), clock)
    return clock, budget, ShadowGate(budget, cfg, keyed, clock=clock)


def cand(mint: str, lane: str = "trend") -> dict:
    return {"mint": mint, "lane": lane, "reason": "test", "signal": lane}


def test_gate_cooldown_makes_repeat_offers_free():
    clock, budget, gate = make_gate()
    assert gate.offer("cluster", "MintHOT", cand("MintHOT", "cluster")) == ""
    for _ in range(39):                                              # forty tracked wallets buy the same hot coin
        clock.t += 1
        assert gate.offer("cluster", "MintHOT", cand("MintHOT", "cluster")) == "budget.cooldown"
    assert gate.pending == 1                                         # one queue entry, not forty
    assert [budget.used(h) for h in VET_COST] == [0, 0, 0]           # and no call was made for any of them
    # the cooldown is per lane and coin
    assert gate.offer("trend", "MintHOT", cand("MintHOT")) == "" and gate.offer("cluster", "MintTWO", cand("MintTWO")) == ""
    assert gate.pending == 3
    # it runs from the accepted offer (journal.dedupe_minutes); the repeats in between did not extend it
    clock.t = 60 * 60 - 0.1
    assert gate.offer("cluster", "MintHOT", cand("MintHOT", "cluster")) == "budget.cooldown"
    clock.t = 60 * 60
    assert gate.offer("cluster", "MintHOT", cand("MintHOT", "cluster")) == ""
    # the window comes from the config
    clock, _, gate = make_gate()
    gate = ShadowGate(gate.budget, config.merge(CFG, {"journal": {"dedupe_minutes": 1}}), True, clock=clock)
    assert gate.offer("trend", "MintAAA", cand("MintAAA")) == ""
    clock.t = 59.0
    assert gate.offer("trend", "MintAAA", cand("MintAAA")) == "budget.cooldown"
    clock.t = 60.0
    assert gate.offer("trend", "MintAAA", cand("MintAAA")) == ""
    # without a Jupiter key: told once that there is no key, then the same cooldown; nothing is ever queued
    clock, _, gate = make_gate(keyed=False)
    assert gate.offer("trend", "MintAAA", cand("MintAAA")) == "budget.no_key"
    assert gate.offer("trend", "MintAAA", cand("MintAAA")) == "budget.cooldown"
    assert gate.offer("trend", "MintBBB", cand("MintBBB")) == "budget.no_key" and gate.pending == 0


def test_gate_take_respects_spacing_buying_quiet_and_budget():
    # spacing: one check per shadow_vet_spacing_s, whatever is waiting
    clock, budget, gate = make_gate()
    a, b = cand("MintAAA"), cand("MintBBB")
    assert gate.take(buying=False) is None                           # nothing queued
    gate.offer("trend", "MintAAA", a)
    gate.offer("trend", "MintBBB", b)
    first = gate.take(buying=False)
    assert first is a and first["features"]["wait_s"] == 0.0 and gate.pending == 1
    clock.t = 29.9
    assert gate.take(buying=False) is None
    clock.t = 30.0
    second = gate.take(buying=False)
    assert second is b and second["features"]["wait_s"] == 30.0 and gate.pending == 0
    assert set(b) == {"mint", "lane", "reason", "signal", "features"}   # nothing else is added to an item

    # at most two a minute by construction: ask every second for two minutes with plenty queued
    clock, budget, gate = make_gate()
    for i in range(10):
        gate.offer("trend", f"Mint{i}", cand(f"Mint{i}"))
    taken_at = []
    for second in range(120):
        clock.t = float(second)
        if gate.take(buying=False):
            taken_at.append(second)
    assert taken_at == [0, 30, 60, 90]

    # a real buy in flight: nothing is handed out, and nothing is lost
    clock, budget, gate = make_gate()
    gate.offer("trend", "MintAAA", a := cand("MintAAA"))
    assert gate.take(buying=True) is None and gate.pending == 1
    assert gate.take(buying=False) is a

    # quiet period after a watched account posts
    clock, budget, gate = make_gate()
    gate.offer("trend", "MintAAA", a := cand("MintAAA"))
    clock.t = 100.0
    gate.note_tweet()
    assert gate.take(buying=False) is None
    clock.t = 119.9
    assert gate.take(buying=False) is None
    clock.t = 120.0
    assert gate.take(buying=False) is a

    # paused after a "too many requests" answer
    clock, budget, gate = make_gate()
    gate.offer("trend", "MintAAA", a := cand("MintAAA"))
    budget.pause(CFG["lanes"]["backoff_seconds"])
    clock.t = 59.9
    assert gate.take(buying=False) is None
    clock.t = 60.0
    assert gate.take(buying=False) is a

    # call budget short on any one host of a full check
    for host, limit in (("jupiter", 48), ("rugcheck", 10), ("dexscreener", 240)):
        clock, budget, gate = make_gate()
        gate.offer("trend", "MintAAA", a := cand("MintAAA"))
        budget.debit(host, limit - VET_COST[host] + 1)               # one call too many for a full check
        assert gate.take(buying=False) is None, host
        clock.t = 60.0                                               # the window has moved on
        assert gate.take(buying=False) is a, host

    # the timings come from the config
    clock, budget, gate = make_gate(shadow_vet_spacing_s=5, shadow_quiet_after_tweet_s=2)
    gate.offer("trend", "MintAAA", a := cand("MintAAA"))
    gate.offer("trend", "MintBBB", b := cand("MintBBB"))
    gate.note_tweet()
    clock.t = 1.9
    assert gate.take(buying=False) is None
    clock.t = 2.0
    assert gate.take(buying=False) is a
    clock.t = 6.9
    assert gate.take(buying=False) is None
    clock.t = 7.0
    assert gate.take(buying=False) is b


def test_gate_queue_bound_stale_and_requeue():
    # bound: the queue holds shadow_queue items; the oldest gives way and comes back through stale()
    clock, budget, gate = make_gate(shadow_queue=3)
    items = [cand(f"Mint{i}") for i in range(5)]
    for i, item in enumerate(items):
        clock.t = float(i)
        assert gate.offer("trend", item["mint"], item) == ""
    assert gate.pending == 3
    dropped = gate.stale()
    assert [(d["mint"], d["code"]) for d in dropped] == [("Mint0", "budget.queue_full"), ("Mint1", "budget.queue_full")]
    assert [d["features"]["wait_s"] for d in dropped] == [3.0, 3.0] and dropped[0]["lane"] == "trend"
    assert "code" not in items[0] and "features" not in items[0]     # handed back as copies
    assert gate.stale() == []                                        # ... and only once

    # stale: waited longer than shadow_max_wait_s -> never checked late
    clock.t = 2.0 + 600                                              # Mint2 has waited exactly the limit: still fine
    assert gate.stale() == [] and gate.pending == 3
    clock.t = 3.0 + 600.5                                            # Mint2 and Mint3 are over it, Mint4 is not
    took = gate.take(buying=False)                                   # take never hands out an expired item
    assert took is items[4] and took["features"]["wait_s"] == 599.5
    late = gate.stale()
    assert [(d["mint"], d["code"], d["features"]["wait_s"]) for d in late] == [
        ("Mint2", "budget.stale", 601.5), ("Mint3", "budget.stale", 600.5)]
    assert gate.pending == 0 and gate.stale() == []
    clock, budget, gate = make_gate(shadow_max_wait_s=10)            # the limit comes from the config
    gate.offer("trend", "MintAAA", cand("MintAAA"))
    clock.t = 10.5
    assert [d["code"] for d in gate.stale()] == ["budget.stale"] and gate.take(buying=False) is None

    # requeue: an interrupted check goes back to the front, once
    clock, budget, gate = make_gate()
    a, b = cand("MintAAA"), cand("MintBBB")
    gate.offer("trend", "MintAAA", a)
    clock.t = 1.0
    gate.offer("trend", "MintBBB", b)
    assert gate.take(buying=False) is a
    gate.requeue(a)
    assert gate.pending == 2
    gate.requeue(a)                                                  # only what is out can come back
    gate.requeue(cand("MintZZZ"))
    assert gate.pending == 2
    clock.t = 31.0
    again = gate.take(buying=False)                                  # in front of MintBBB, with its full waiting time
    assert again is a and again["features"]["wait_s"] == 31.0
    gate.requeue(a)                                                  # interrupted a second time: given up, visibly
    assert gate.pending == 1
    gave_up = gate.stale()
    assert [(d["mint"], d["code"]) for d in gave_up] == [("MintAAA", "budget.stale")]
    clock.t = 61.0
    assert gate.take(buying=False) is b
    # a requeued item still ages from its first offer
    clock, budget, gate = make_gate()
    gate.offer("trend", "MintAAA", a := cand("MintAAA"))
    assert gate.take(buying=False) is a
    gate.requeue(a)
    clock.t = 600.5
    assert gate.take(buying=False) is None and [d["code"] for d in gate.stale()] == ["budget.stale"]
