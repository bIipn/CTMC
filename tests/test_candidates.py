"""Candidate journal and outcome tracker: what is written, what is followed, and how it ends.

All offline: prices come from a stand-in for the price reader, time from a clock the test moves.
Coins are made-up names ("MintAAA"), never real addresses; every price and figure is invented.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

from ctmc import config, outcomes, simulate
from ctmc.bankroll import REASONS
from ctmc.candidates import GATES, Candidate, CandidateJournal, GateVector, day_of, protect_code, rules_version
from ctmc.data.market import MARKS_BATCH
from ctmc.outcomes import OutcomeTracker, tier_interval
from ctmc.pacing import Budget
from ctmc.protections import Protections
from ctmc.safety.checker import SAFETY_CODES
from ctmc.storage import Store

ROOT = Path(__file__).parents[1]
CFG = config.load(ROOT / "config.yaml")
T0 = 1_800_000_000.0                       # an arbitrary moment, 08:00 UTC on some day
MIN, HOUR, DAY = 60.0, 3600.0, 86400.0
POOL, DEEP = "PoolAAA", 50_000.0           # the pool a price mark normally comes from, and its liquidity
HORIZON_COLUMNS = ("m_1h", "m_6h", "m_24h", "m_7d", "m_30d")
# every code section 2.5 of the design names, besides the safety checks and the protections
OTHER_GATES = """pre.not_ready pre.banned leader.guard vet.timeout vet.no_pool vet.rugcheck_unavailable
    universe.liquidity universe.volume_h1 universe.pair_age universe.mcap_liq trip.no_route trip.rate_limited
    trip.cost safety.parser clusters.linked clusters.timeout hype.grok smart.objection caller.unconfirmed
    hack.block hack.compromised hack.origin hack.report size.vault_unreadable size.vault_short size.slots
    size.no_cash size.cost budget.discovery budget.reserved budget.day budget.no_key budget.queue_full
    budget.stale broker.failed""".split()


class Clock:
    def __init__(self, t: float = T0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class Feed:
    """Stands in for the price reader (`Market.marks`). `price(mint, now)` answers with a price,
    a whole mark (price, pool, liquidity) or None for "no pool". Like the real reader it counts
    each call on the shared budget itself. `fail` = True, or the numbers of the calls that fail."""

    def __init__(self, clock, price=lambda mint, now: 1.0, budget=None) -> None:
        self.clock, self.price, self.budget = clock, price, budget
        self.calls: list[list[str]] = []
        self.fail: bool | set[int] = False

    async def __call__(self, mints):
        self.calls.append(list(mints))
        if self.budget is not None:
            self.budget.debit("dexscreener")
        if self.fail is True or (self.fail and len(self.calls) in self.fail):
            raise RuntimeError("price service is down")
        out = {}
        for mint in mints:
            mark = self.price(mint, self.clock())
            if mark is not None:
                out[mint] = mark if isinstance(mark, tuple) else (mark, POOL, DEEP)
        return out


def run(coro):
    return asyncio.run(coro)


def cfg_with(**sections) -> dict:
    """The shipped config with some keys changed (laid over it section by section)."""
    return config.merge(CFG, sections)


def journal(tmp_path, clock, name="candidates.sqlite", cfg=None, **settings) -> CandidateJournal:
    """A candidate journal on a temp file; `settings` change keys of the `journal` section."""
    return CandidateJournal(tmp_path / name, cfg or cfg_with(journal=settings), clock)


def cand(mint="MintAAA", lane="trend", decision="shadow", gates=(), price=1.0, trip=0.0, **kw) -> Candidate:
    """A candidate at price 1.0 with no trading cost, so a price mark is also its multiple."""
    vector = GateVector()
    for code in gates:
        vector.fail(code)
    return Candidate(mint=mint, lane=lane, decision=decision, gates=vector, price=price, trip=trip, **kw)


def row_of(cj, cand_id):
    """One candidate with its outcome columns (all empty when it is not followed)."""
    return cj.db.execute("SELECT c.*, o.* FROM candidates c LEFT JOIN outcomes o ON o.cand_id = c.id WHERE c.id = ?",
                         (cand_id,)).fetchone()


def outcome(cj, cand_id):
    return cj.db.execute("SELECT * FROM outcomes WHERE cand_id = ?", (cand_id,)).fetchone()


def total(cj, table="candidates", where="1") -> int:
    return cj.db.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}").fetchone()[0]


def everything_followed(cj) -> list:
    """Every outcome row and path point, to prove that nothing changed."""
    return [tuple(r) for table in ("outcomes", "cand_path") for r in cj.db.execute(f"SELECT * FROM {table} ORDER BY 1, 2")]


@contextlib.contextmanager
def sql_of(cj):
    """The statements the journal's connection runs inside the block (values filled in)."""
    seen: list[str] = []
    cj.db.set_trace_callback(seen.append)
    try:
        yield seen
    finally:
        cj.db.set_trace_callback(None)


def plan(cj, sql: str) -> str:
    return " | ".join(r[3] for r in cj.db.execute("EXPLAIN QUERY PLAN " + sql))


def follow(tracker, cj, clock, cand_id, until=None, limit=2000) -> int:
    """Run the tracker exactly on time - each pass at the moment the row is next due - until
    the row is finished or its next pass would fall after `until`. Returns the passes made."""
    async def go() -> int:
        passes = 0
        while passes < limit:
            due = outcome(cj, cand_id)["next_due"]
            if due is None or (until is not None and due > until):
                break
            clock.t = max(clock.t, due)
            await tracker.step()
            passes += 1
        return passes
    return run(go())


def first_look(cj) -> dict:
    """The newest followed row as the tracker gets it, as a dict a test can age by hand."""
    return dict(cj.due(cj.clock() + 1000 * DAY, 1)[0])


def journal_with_one(tmp_path, name: str) -> CandidateJournal:
    """A journal holding one would-buy candidate, recorded at T0."""
    cj = journal(tmp_path, Clock(), name=name)
    cj.record(cand())
    return cj


# ── the journal: what is written ─────────────────────────────

def test_first_flag_and_repeat_is_one_update(tmp_path):
    clock = Clock()
    cj = journal(tmp_path, clock)
    first = cj.record(cand(decision="skip", gates=("universe.liquidity", "safety.top10"), price=2.0, trip=0.04))
    row = row_of(cj, first)
    assert first == 1 and (row["is_first"], row["repeats"]) == (1, 0)
    assert row["day"] == day_of(T0) == time.strftime("%Y-%m-%d", time.gmtime(T0))
    assert row["rules"] == rules_version(cj.cfg, "trend") and len(row["rules"]) == 8
    assert (row["gate"], row["sole"]) == ("universe.liquidity", "")             # two gates failed: neither is the sole one
    assert json.loads(row["failed"]) == ["universe.liquidity", "safety.top10"]
    # followed from now on, against the price plus half the buy-then-sell cost
    assert row["ref_price"] == pytest.approx(2.0 * 1.02) and row["next_due"] == T0 and row["status"] == "open"

    clock.t = T0 + 59 * MIN                                       # the same lane, coin and first gate inside the hour
    with sql_of(cj) as sql:
        assert cj.record(cand(decision="skip", gates=("universe.liquidity",), price=2.2, trip=0.04)) is None
    assert sql == [f"UPDATE candidates SET repeats = repeats + 1 WHERE id = {first}"]   # one UPDATE, no SELECT, no row
    assert row_of(cj, first)["repeats"] == 1 and total(cj) == 1 and total(cj, "outcomes") == 1

    other = cj.record(cand(decision="skip", gates=("trip.cost",), price=2.0))   # stopped by another gate: its own row ...
    row = row_of(cj, other)
    assert (row["is_first"], row["gate"], row["sole"]) == (0, "trip.cost", "trip.cost")
    assert row["cand_id"] is None                                 # ... but the coin is followed once, through its first row

    clock.t = T0 + 61 * MIN                                       # past the hour: a row again, still not a first sighting
    later = cj.record(cand(decision="skip", gates=("universe.liquidity", "safety.top10"), price=2.0))
    assert later and row_of(cj, later)["is_first"] == 0 and row_of(cj, later)["cand_id"] is None
    assert row_of(cj, first)["repeats"] == 1

    elsewhere = cj.record(cand(lane="cluster", price=2.0))        # first sightings are counted per lane
    assert row_of(cj, elsewhere)["is_first"] == 1 and row_of(cj, elsewhere)["status"] == "open"

    buys = [cj.record(cand(decision="buy", price=2.0)), cj.record(cand(decision="buy", price=2.0))]
    assert all(buys) and buys[0] != buys[1]                       # a buy is always a row of its own ...
    for b in buys:                                                # ... and always followed, first sighting or not
        assert row_of(cj, b)["is_first"] == 0 and row_of(cj, b)["status"] == "open"

    # the look-back window: a coin the lane has not recorded for population_window_days is new again
    month = cj.j["population_window_days"] * DAY
    cj.record(cand(mint="MintBBB"))
    cj.record(cand(mint="MintCCC"))
    clock.t = T0 + 61 * MIN + month - 60
    inside = cj.record(cand(mint="MintBBB", decision="skip", gates=("trip.cost",)))
    clock.t = T0 + 61 * MIN + month + 60
    outside = cj.record(cand(mint="MintCCC", decision="skip", gates=("trip.cost",)))
    assert row_of(cj, inside)["is_first"] == 0 and row_of(cj, inside)["cand_id"] is None
    assert row_of(cj, outside)["is_first"] == 1 and row_of(cj, outside)["status"] == "open"

    # no quote for the buy-then-sell cost: the assumed one is used
    unquoted = cj.record(cand(mint="MintDDD", price=4.0, trip=None))
    assert row_of(cj, unquoted)["ref_price"] == pytest.approx(4.0 * (1 + CFG["checks"]["assumed_round_trip_pct"] / 200))
    assert row_of(cj, unquoted)["trip_pct"] is None and cj.errors == 0


def test_row_keeps_what_the_gates_measured(tmp_path):
    assert GateVector().first == "" == GateVector().sole
    gates = GateVector(values={"mcap": 2_000_000.0, "liquidity": 80_000.0, "volume_h1": 12_000.0, "age_min": 95.0,
                               "ratio": 25.0, "pump_h1": 140.0, "not_measured": None})
    gates.fail("safety.top10")
    gates.fail("safety.top10")                                    # failing twice is still one failure
    assert (gates.failed, gates.first, gates.sole) == (["safety.top10"], "safety.top10", "safety.top10")
    cj = journal(tmp_path, Clock())
    row = row_of(cj, cj.record(Candidate(
        mint="MintAAA", lane="trend", signal="trend:1h", symbol="AAA", decision="skip", reason="top 10 wallets hold 61%",
        profile="early", vetted=True, gates=gates, price=0.002, trip=0.035, trip_usd=50.0, size_usd=40.0, te=1000.0,
        latency_s=2.5, features={"tag": "new"},
        facts={"lp_locked_pct": 99.0, "top10_pct": 61.0, "single_pct": 12.5, "dev_pct": 0.0, "insider_pct": 3.0,
               "holders": 420, "score": 310})))
    assert (row["gate"], row["sole"], json.loads(row["failed"])) == ("safety.top10", "safety.top10", ["safety.top10"])
    assert [row[k] for k in ("mcap", "liquidity", "volume_h1", "age_min", "ratio")] == [2_000_000.0, 80_000.0, 12_000.0, 95.0, 25.0]
    assert [row[k] for k in ("lp_locked_pct", "top10_pct", "single_pct", "dev_pct", "insider_pct", "holders")] == [
        99.0, 61.0, 12.5, 0.0, 3.0, 420]
    assert row["trip_pct"] == pytest.approx(3.5) and (row["trip_usd"], row["size_usd"], row["te"], row["latency_s"]) == (
        50.0, 40.0, 1000.0, 2.5)
    assert [row[k] for k in ("symbol", "signal", "mode", "decision", "vetted", "reason", "profile")] == [
        "AAA", "trend:1h", "paper", "skip", 1, "top 10 wallets hold 61%", "early"]
    # what has no column of its own is kept with the features
    assert json.loads(row["features"]) == {"tag": "new", "values": {"pump_h1": 140.0}, "facts": {"score": 310}}
    assert row["ref_price"] == pytest.approx(0.002 * (1 + 0.035 / 2))


def test_record_never_raises(tmp_path):
    clock = Clock()
    cj = journal(tmp_path, clock)
    assert cj.record(cand()) == 1
    # odd input is written as well as it can be, never refused
    odd = cj.record(cand(mint="MintBBB", price=float("nan"), trip=float("inf"), facts={"holders": "many"},
                         features={"when": object(), "tags": {"a"}}))
    row = row_of(cj, odd)
    assert odd == 2 and (row["price"], row["trip_pct"], row["holders"], row["cand_id"]) == (None, None, None, None)
    assert cj.errors == 0
    # a candidate that is not one: swallowed and counted
    assert cj.record(Candidate(mint="MintCCC", lane="trend", gates=None)) is None
    assert cj.errors == 1 and cj.last_error.startswith("AttributeError")

    cj.close()                                                    # the file was closed under the bot
    assert cj.record(cand(mint="MintDDD")) is None                # a new row
    assert cj.record(cand()) is None                              # a repeat (the one-UPDATE path)
    assert cj.errors == 3 and "closed" in cj.last_error

    broken = journal(tmp_path, clock, name="broken.sqlite")       # a file that lost its table
    broken.db.execute("DROP TABLE candidates")
    assert broken.record(cand()) is None and broken.record(cand(decision="buy")) is None
    assert broken.errors == 2 and "no such table" in broken.last_error

    half = journal(tmp_path, clock, name="half.sqlite")           # the follow-up table is gone:
    half.db.execute("DROP TABLE outcomes")
    assert half.record(cand()) is None and total(half) == 0       # no half-written candidate is left behind ...
    assert half.record(cand(mint="MintBBB", price=None)) == 1     # ... and the journal still works where it can


def test_daily_cap_counts_overflow_but_keeps_buys(tmp_path):
    clock = Clock()
    cj = journal(tmp_path, clock, max_new_per_day=3)
    today = f"overflow:{day_of(T0)}"
    assert [cj.record(cand(mint=f"Mint{i:03d}")) for i in range(3)] == [1, 2, 3]
    assert cj.get(today) is None
    assert cj.record(cand(mint="Mint003")) is None                # the fourth and fifth new coins of the day:
    assert cj.record(cand(mint="Mint004", decision="skip", gates=("trip.cost",))) is None
    assert total(cj) == 3 and cj.get(today) == 2                  # not written, but counted
    assert cj.record(cand(mint="Mint003")) is None and cj.get(today) == 2     # the same sighting again is not counted twice
    assert cj.errors == 0

    bought = cj.record(cand(mint="Mint005", decision="buy"))      # a buy is always written and followed
    assert bought == 4 and row_of(cj, bought)["is_first"] == 1 and row_of(cj, bought)["status"] == "open"
    known = cj.record(cand(mint="Mint000", decision="skip", gates=("trip.cost",)))
    assert known == 5 and row_of(cj, known)["is_first"] == 0      # the cap is on NEW coins only
    assert cj.get(today) == 2

    again = CandidateJournal(cj.file, cj.cfg, clock)              # after a restart the day's count is read from the file
    assert again.record(cand(mint="Mint006")) is None and again.get(today) == 3 and total(again) == 5

    clock.t = T0 + DAY                                            # a new day starts a new count
    tomorrow = again.record(cand(mint="Mint006"))
    assert tomorrow == 6 and row_of(again, tomorrow)["is_first"] == 1
    assert again.get(f"overflow:{day_of(T0 + DAY)}") is None and again.get(today) == 3


def test_seen_and_counts_use_indexes(tmp_path):
    clock = Clock()
    cj = journal(tmp_path, clock)
    cj.record(cand(mint="MintAAA"))                               # day one: would have bought
    cj.record(cand(mint="MintBBB", decision="skip", gates=("trip.cost",)))    # turned down: not an entry
    cj.record(cand(mint="MintCCC", decision="buy"))               # bought
    cj.record(cand(mint="MintCCC", decision="buy"))               # the same coin again: not a first sighting
    cj.record(cand(mint="MintAAA", lane="cluster"))               # another lane's entry
    clock.t = T0 + DAY
    cj.record(cand(mint="MintDDD"))                               # day two
    clock.t = T0 + DAY + 2 * HOUR
    cj.record(cand(mint="MintAAA"))                               # seen again a day later: one entry all the same
    assert cj.counts("trend") == (3, 2) and cj.counts("cluster") == (1, 1) and cj.counts("dip") == (0, 0)

    assert cj.seen("trend", "MintAAA", T0) and cj.seen("trend", "MintAAA", T0 + DAY + 2 * HOUR)
    assert not cj.seen("trend", "MintAAA", T0 + DAY + 2 * HOUR + 1)
    assert cj.seen("cluster", "MintAAA", T0) and not cj.seen("cluster", "MintAAA", T0 + 1)
    assert not cj.seen("dip", "MintAAA", 0) and not cj.seen("trend", "MintZZZ", 0)

    for ask, index in ((lambda: cj.seen("trend", "MintAAA", T0), "cand_mint"),
                       (lambda: cj.counts("trend"), "cand_lane_first")):
        with sql_of(cj) as sql:
            ask()
        assert len(sql) == 1, sql                                 # one query each ...
        how = plan(cj, sql[0])
        assert index in how and "SCAN" not in how, how            # ... answered from its index, never by reading the table through
    with sql_of(cj) as sql:                                       # the first-sighting test of `record`: one indexed lookup
        cj.record(cand(mint="MintEEE"))
    assert [s.split()[0] for s in sql] == ["SELECT", "BEGIN", "INSERT", "INSERT", "COMMIT"]
    assert "cand_mint" in plan(cj, sql[0]) and "SCAN" not in plan(cj, sql[0])

    # a rule changed: the lane's record starts again from nothing
    newer = CandidateJournal(cj.file, cfg_with(exits={"hard_stop_loss_pct": 25}), clock)
    assert newer.rules("trend") != cj.rules("trend") and newer.counts("trend") == (0, 0)
    newer.record(cand(mint="MintFFF"))
    assert newer.counts("trend") == (1, 1) and cj.counts("trend") == (4, 2)


def test_untracked_rows_are_kept(tmp_path):
    clock = Clock()
    cj = journal(tmp_path, clock)
    ids = [cj.record(cand(mint="MintAAA", decision="skip", gates=("vet.no_pool",), price=None)),
           cj.record(cand(mint="MintBBB", decision="skip", gates=("vet.timeout",), price=0.0)),
           cj.record(cand(mint="MintCCC", decision="buy", price=None)),          # bought, but the price was not known
           cj.record(cand(mint="MintDDD", price=float("nan")))]
    priced = cj.record(cand(mint="MintEEE", lane="cluster", price=3.0))
    assert ids == [1, 2, 3, 4] and priced == 5
    rows = cj.rows(None, 0)
    assert [r["mint"] for r in rows] == ["MintAAA", "MintBBB", "MintCCC", "MintDDD", "MintEEE"]
    assert len(set(rows[0].keys())) == len(rows[0].keys())        # one name per column: the join hides nothing
    for r in rows[:4]:                                            # no price: on record, never followed, never a win
        assert r["is_first"] == 1 and [r[k] for k in ("cand_id", "ref_price", "status", "max_mult", "m_24h", "sim_base")] == [None] * 6
    assert (rows[4]["status"], rows[4]["ref_price"], rows[4]["max_mult"]) == ("open", 3.0, 1.0)

    feed = Feed(clock, lambda mint, now: 3.0)
    tracker = OutcomeTracker(cj, feed, cj.cfg, clock=clock)
    assert [r["mint"] for r in cj.due(T0 + 1000 * DAY, 100)] == ["MintEEE"]
    assert run(tracker.step()) == 1 and feed.calls == [["MintEEE"]]             # no price is ever asked for the others

    clock.t = T0 + HOUR
    cj.record(cand(mint="MintFFF", decision="skip", gates=("vet.no_pool",), price=None))
    assert len(cj.rows("trend", 0)) == 5 and [r["mint"] for r in cj.rows("cluster", 0)] == ["MintEEE"]
    assert [r["mint"] for r in cj.rows(None, T0 + HOUR)] == ["MintFFF"]         # from `since` on ...
    assert len(cj.rows(None, T0, T0 + HOUR)) == 5                 # ... up to, not including, `until`
    assert cj.prune(T0 + 400 * DAY) == 0 and len(cj.rows(None, 0)) == 6         # and they stay on record for good


# ── the tracker: what happened afterwards ────────────────────

def test_tier_interval_follows_the_tiers():
    tiers = CFG["journal"]["tiers"]
    ages = (0, 29.9, 30, 119, 120, 1439, 1440, 10079, 10080, 43199, 43200, 99999)          # minutes
    assert [tier_interval(a, tiers) for a in ages] == [30, 30, 60, 60, 300, 300, 1800, 1800, 14400, 14400, 14400, 14400]
    assert tier_interval(5, [[120, 60], [30, 30]]) == 30          # the order in the file does not matter
    assert tier_interval(5, []) == 30                             # no tiers given: the built-in ones
    assert outcomes.BATCH == MARKS_BATCH == 30                    # a call carries what the price reader takes


def curve(age: float) -> float:
    """A made-up life: 2.6x after an hour, 0.4x from hour six, 0.8x from day seven."""
    if age <= HOUR:
        return 1 + 1.6 * age / HOUR
    if age < 6 * HOUR:
        return 2.6 - 2.2 * (age - HOUR) / (5 * HOUR)
    return 0.4 if age < 7 * DAY else 0.8


def test_horizons_extremes_and_gappy(tmp_path):
    clock = Clock()
    cj = journal(tmp_path, clock)
    cid = cj.record(cand())
    feed = Feed(clock, lambda mint, now: curve(now - T0))
    tracker = OutcomeTracker(cj, feed, cj.cfg, clock=clock)
    passes = follow(tracker, cj, clock, cid)                      # thirty days, every mark exactly on time
    o = outcome(cj, cid)
    assert passes == len(feed.calls) == o["n_samples"] == 61 + 90 + 264 + 288 + 138        # marks per tier, 30 s to 4 h
    assert o["status"] == "done" and o["next_due"] is None and clock.t == T0 + 30 * DAY == o["last_ts"]
    assert [o[k] for k in HORIZON_COLUMNS] == pytest.approx([2.6, 0.4, 0.4, 0.8, 0.8])
    assert o["max_mult"] == pytest.approx(2.6) and o["max_ts"] == T0 + HOUR
    assert o["min_mult"] == pytest.approx(0.4) and o["min_ts"] == T0 + 6 * HOUR
    assert (o["t_2x"], o["t_half"]) == (2280, 21000)              # the first marks at or past 2x and one half (seconds)
    assert (o["gappy"], o["max_gap_s"], o["suspect"], o["t_dead"]) == (0, 14400, 0, None)
    assert o["last_price"] == pytest.approx(0.8) and o["pair"] == POOL

    # a horizon takes the first mark at or after it: never an earlier one, never a later one
    look = Clock()
    late = journal(tmp_path, look, name="late.sqlite")
    late.record(cand())
    t = OutcomeTracker(late, feed, late.cfg, clock=look)
    row = first_look(late)
    assert "m_1h" not in t.apply(row, (1.5, POOL, DEEP), T0 + HOUR - 1)[0]
    out, _ = t.apply(row, (1.5, POOL, DEEP), T0 + HOUR + 100)
    assert out["m_1h"] == 1.5 and "m_6h" not in out
    row.update(out)
    out, _ = t.apply(row, (3.0, POOL, DEEP), T0 + 7 * HOUR)
    assert "m_1h" not in out and out["m_6h"] == 3.0 and out["max_mult"] == 3.0 and out["t_2x"] == 7 * HOUR
    assert out["max_ts"] == T0 + 7 * HOUR
    row.update(out)
    assert "max_ts" not in t.apply(row, (3.0, POOL, DEEP), T0 + 8 * HOUR)[0]    # the same high again is not a new high
    # 2x and one half count from exactly 2.0 and 0.5, and only the first time
    row = first_look(late)
    assert t.apply(row, (2.0, POOL, DEEP), T0 + 60)[0]["t_2x"] == 60 and "t_2x" not in t.apply(row, (1.99, POOL, DEEP), T0 + 60)[0]
    assert t.apply(row, (0.5, POOL, DEEP), T0 + 60)[0]["t_half"] == 60 and "t_half" not in t.apply(row, (0.51, POOL, DEEP), T0 + 60)[0]
    row.update(t_2x=60.0, t_half=90.0)
    assert not {"t_2x", "t_half"} & set(t.apply(row, (2.5, POOL, DEEP), T0 + 120)[0])
    assert not {"t_2x", "t_half"} & set(t.apply(row, (0.4, POOL, DEEP), T0 + 120)[0])

    # late marks: more than three times its interval late makes a row gappy, and it stays gappy
    row = first_look(late)                                        # first mark due at once, in the 30-second tier
    assert t.apply(row, (1.0, POOL, DEEP), T0 + 90)[0]["gappy"] == 0            # three intervals late: still fine
    out, _ = t.apply(row, (1.0, POOL, DEEP), T0 + 91)
    assert (out["gappy"], out["max_gap_s"]) == (1, 91)
    row.update(last_ts=T0 + 2 * HOUR, next_due=T0 + 2 * HOUR + 300, n_samples=9, pair=POOL)   # in the 5-minute tier
    assert t.apply(row, (1.0, POOL, DEEP), T0 + 2 * HOUR + 300 + 900)[0]["gappy"] == 0
    assert t.apply(row, (1.0, POOL, DEEP), T0 + 2 * HOUR + 300 + 901)[0]["gappy"] == 1
    assert t.apply(row, None, T0 + 2 * HOUR + 300 + 901)[0]["gappy"] == 1       # late is late, pool or no pool
    row["gappy"] = 1
    assert t.apply(row, (1.0, POOL, DEEP), T0 + 2 * HOUR + 300)[0]["gappy"] == 1

    # the same through the tracker: one starved pass is on the row for good
    gid = late.record(cand(mint="MintBBB"))
    live = OutcomeTracker(late, Feed(look), late.cfg, clock=look)
    run(live.step())                                              # on time; next due 30 s later
    look.t = T0 + 30 + 91
    run(live.step())
    o = outcome(late, gid)
    assert (o["gappy"], o["max_gap_s"], o["n_samples"]) == (1, 121, 2)
    follow(live, late, look, gid, until=T0 + 10 * MIN)
    assert outcome(late, gid)["gappy"] == 1 and outcome(late, gid)["max_gap_s"] == 121


def test_death_fills_zero_not_win(tmp_path):
    clock = Clock()
    cj = journal(tmp_path, clock)
    cid = cj.record(cand())
    marks = {0: 2.5, 30: 2.5}                                     # seconds after the look -> price; later: no pool
    tracker = OutcomeTracker(cj, Feed(clock, lambda mint, now: marks.get(now - T0)), cj.cfg, clock=clock)
    follow(tracker, cj, clock, cid, until=T0 + 90)
    o = outcome(cj, cid)
    assert (o["status"], o["misses"], o["n_samples"], o["t_dead"]) == ("open", 2, 2, None)   # two looks without a pool
    follow(tracker, cj, clock, cid, until=T0 + 120)               # the third in a row
    o = outcome(cj, cid)
    assert (o["status"], o["t_dead"]) == ("dead", 120) and o["next_due"] == T0 + 120 + DAY   # now looked at once a day
    assert [o[k] for k in HORIZON_COLUMNS] == [None] * 5          # no horizon reached yet
    follow(tracker, cj, clock, cid, until=T0 + 120 + DAY)
    o = outcome(cj, cid)
    assert [o[k] for k in HORIZON_COLUMNS] == [0.0, 0.0, 0.0, None, None] and o["status"] == "dead"
    assert follow(tracker, cj, clock, cid) == 29                  # one look a day up to day thirty
    o = outcome(cj, cid)
    assert o["status"] == "done" and o["next_due"] is None
    assert [o[k] for k in HORIZON_COLUMNS] == [0.0] * 5           # a vanished pool is worth nothing ...
    assert (o["max_mult"], o["t_2x"], o["n_samples"]) == (2.5, 0, 2)            # ... whatever its best mark was

    # all but gone yet still with a pool: dead, and its horizons hold the multiple last seen
    clock = Clock()
    cj = journal(tmp_path, clock, name="worthless.sqlite")
    cid = cj.record(cand())
    tracker = OutcomeTracker(cj, Feed(clock, lambda mint, now: 1.0 if now == T0 else 0.015), cj.cfg, clock=clock)
    follow(tracker, cj, clock, cid, until=T0 + 60)
    assert (outcome(cj, cid)["status"], outcome(cj, cid)["misses"]) == ("open", 2)
    follow(tracker, cj, clock, cid, until=T0 + 90 + DAY)
    o = outcome(cj, cid)
    assert (o["status"], o["t_dead"], o["n_samples"]) == ("dead", 90, 5)
    assert o["m_24h"] == pytest.approx(0.015) and o["min_mult"] == pytest.approx(0.015) and o["m_7d"] is None

    t, row = tracker, first_look(journal_with_one(tmp_path, "edges.sqlite"))
    low, alive = (0.03, POOL, DEEP), (0.9, POOL, DEEP)

    def age(row: dict, marks, start: float = T0, every: float = 30) -> dict:
        row = dict(row)
        for n, mark in enumerate(marks):
            row.update(t.apply(row, mark, start + every * n)[0])
        return row

    after = age(row, [low] * 6)                                   # 97% down is not dead: the line is 98%
    assert (after["status"], after["misses"], after["t_dead"]) == ("open", 0, None)
    after = age(row, [None, None, alive, None, None])             # never three in a row: a live mark starts the count again
    assert (after["status"], after["misses"]) == ("open", 2)
    assert t.apply(after, None, T0 + 150)[0]["status"] == "dead"
    out, _ = t.apply(row, None, T0 + 2 * HOUR)                    # one look without a pool decides nothing:
    assert "m_1h" not in out and (out["status"], out["misses"]) == ("open", 1)  # the horizon waits for the next look
    end = T0 + 30 * DAY
    assert t.apply(row, None, end)[0]["status"] == "open"         # nor does it close a row on its last day
    assert t.apply(row, alive, end)[0]["status"] == "done" and t.apply(row, alive, end)[0]["next_due"] is None
    dead = age(row, [None] * 3)
    back, point = t.apply(dead, (0.5, POOL, DEEP), T0 + DAY + 60)     # a dead coin whose pool is back keeps its verdict
    assert back["status"] == "dead" and back["m_24h"] == 0.5 and "t_dead" not in back
    assert point is None and back["next_due"] == T0 + 2 * DAY + 60              # its path ended when it died


def test_pair_change_thin_pool_and_far_first_mark_are_suspect(tmp_path):
    clock = Clock()
    cj = journal(tmp_path, clock)
    script = {                                                    # one mark per pass, three passes 30 s apart
        "MintAAA": [(1.0, "PoolAAA", DEEP)] * 3,                                              # nothing odd
        "MintBBB": [(1.0, "PoolBBB", DEEP), (1.0, "PoolXXX", DEEP), (1.0, "PoolBBB", DEEP)],  # another pool answers
        "MintCCC": [(1.0, "PoolCCC", DEEP), (1.0, "PoolCCC", 999.0), (1.0, "PoolCCC", DEEP)],  # a pool nearly empty
        "MintDDD": [(1.0, "PoolDDD", 1000.0)] * 3,                                            # thin, but not under the line
        "MintEEE": [(1.11, "PoolEEE", DEEP)] * 3,                 # checked at 1.00, first mark 11% above: another pool
        "MintFFF": [(1.09, "PoolFFF", DEEP), (3.0, "PoolFFF", DEEP), (3.0, "PoolFFF", DEEP)],  # 9% is fine; later moves are prices
        "MintGGG": [(0.89, "PoolGGG", DEEP)] * 3,                 # 11% below
        "MintHHH": [(1.5, "PoolHHH", DEEP)] * 3,                  # never checked: there is no price to compare with
    }
    ids = {m: cj.record(cand(mint=m, trip=0.04, vetted=m in ("MintEEE", "MintFFF", "MintGGG"))) for m in script}
    tracker = OutcomeTracker(cj, Feed(clock, lambda mint, now: script[mint][int((now - T0) // 30)]), cj.cfg, clock=clock)

    def suspects() -> list[str]:
        return sorted(m for m, i in ids.items() if outcome(cj, i)["suspect"])

    run(tracker.step())
    assert suspects() == ["MintEEE", "MintGGG"]
    assert {m: outcome(cj, i)["pair"] for m, i in ids.items()} == {m: s[0][1] for m, s in script.items()}   # the first mark names the pool
    clock.t = T0 + 30
    run(tracker.step())
    assert suspects() == ["MintBBB", "MintCCC", "MintEEE", "MintGGG"]
    assert outcome(cj, ids["MintBBB"])["pair"] == "PoolBBB"                     # the first pool stays the reference
    clock.t = T0 + 60
    run(tracker.step())
    assert suspects() == ["MintBBB", "MintCCC", "MintEEE", "MintGGG"]           # once suspect, always suspect
    assert outcome(cj, ids["MintBBB"])["pair"] == "PoolBBB"
    assert all(outcome(cj, i)["n_samples"] == 3 for i in ids.values())          # suspect rows are followed all the same
    assert outcome(cj, ids["MintFFF"])["max_mult"] == pytest.approx(3.0 / 1.02)


def test_path_only_for_would_buy_and_bounded(tmp_path):
    clock = Clock()
    cj = journal(tmp_path, clock)
    shadow = cj.record(cand(mint="MintAAA"))
    bought = cj.record(cand(mint="MintBBB", decision="buy"))
    skipped = cj.record(cand(mint="MintCCC", decision="skip", gates=("trip.cost",)))
    prices = [1.0, 1.049, 1.06, 1.09, 1.12, 1.07, 1.0]            # one pass every 30 s
    tracker = OutcomeTracker(cj, Feed(clock, lambda mint, now: prices[int((now - T0) // 30)]), cj.cfg, clock=clock)
    for n in range(len(prices)):
        clock.t = T0 + 30 * n
        run(tracker.step())
    # a point per move of 5% or more since the last STORED point, up or down: +4.9% no, +6% yes, +2.8% no,
    # +5.7% yes, -4.5% no, -10.7% yes
    assert cj.path(shadow) == cj.path(bought) == [(0.0, 1.0), (60.0, 1.06), (120.0, 1.12), (180.0, 1.0)]
    assert all(isinstance(t, float) for t, _ in cj.path(shadow))  # (seconds, multiple): what the time machine takes
    assert cj.path(skipped) == [] and outcome(cj, skipped)["n_samples"] == 7    # turned down: followed, but no path

    clock = Clock()
    small = journal(tmp_path, clock, name="small.sqlite", path_max_points=5)
    cid = small.record(cand())

    def zigzag(mint, now):                                        # 50% up or down on every pass for ten minutes, then no pool
        return (1.0, 1.5)[int((now - T0) // 30) % 2] if now - T0 < 600 else None

    tracker = OutcomeTracker(small, Feed(clock, zigzag), small.cfg, clock=clock)
    assert follow(tracker, small, clock, cid, until=T0 + 570) == 20             # twenty marks, every one a big move
    assert small.path(cid) == [(0.0, 1.0), (30.0, 1.5), (60.0, 1.0), (90.0, 1.5)]   # the last place is kept for the end
    follow(tracker, small, clock, cid, until=T0 + 660)            # three looks without a pool: dead
    assert outcome(small, cid)["status"] == "dead"
    assert small.path(cid)[4:] == [(660.0, 0.0)] and len(small.path(cid)) == 5  # the path ends where the coin did
    follow(tracker, small, clock, cid)
    assert outcome(small, cid)["status"] == "done" and len(small.path(cid)) == 5    # and nothing is added afterwards


def crowd(tmp_path, name: str, **settings):
    """A journal with 70 coins seen by one lane and the newest of them also by a second lane,
    three hours ago (so every row is due and, once marked, not due again for five minutes)."""
    clock = Clock()
    cj = journal(tmp_path, clock, name=name, **settings)
    for i in range(70):
        cj.record(cand(mint=f"Mint{i:03d}"))
    cj.record(cand(mint="Mint000", lane="cluster"))
    clock.t = T0 + 3 * HOUR
    return cj, clock


def test_step_one_commit_per_batch_and_respects_budget(tmp_path):
    cj, clock = crowd(tmp_path, "free.sqlite")
    feed = Feed(clock)
    tracker = OutcomeTracker(cj, feed, cj.cfg, clock=clock)       # no budget given: nothing to ask
    with sql_of(cj) as sql:
        assert run(tracker.step()) == 71
    assert [len(call) for call in feed.calls] == [30, 30, 10]     # 70 coins: three calls of at most 30
    assert sql.count("BEGIN") == sql.count("COMMIT") == 3         # each call's results in one transaction
    inside = 0
    for s in sql:
        inside += (s == "BEGIN") - (s == "COMMIT")
        assert inside == 1 or not s.startswith(("UPDATE", "INSERT")), s         # and nothing written outside one
    assert sum(s.startswith("UPDATE outcomes") for s in sql) == 71
    # the youngest rows first; a coin two lanes saw is asked for once and marks both rows
    assert feed.calls[0][:3] == ["Mint000", "Mint069", "Mint068"] and feed.calls[2][-1] == "Mint001"
    assert sorted(m for call in feed.calls for m in call) == [f"Mint{i:03d}" for i in range(70)]
    assert total(cj, "outcomes", "n_samples = 1") == 71
    assert run(tracker.step()) == 0 and len(feed.calls) == 3      # nothing is due: no call

    # a failed call changes nothing and is tried again on the next pass
    clock.t += 10 * MIN
    before = everything_followed(cj)
    feed.fail = True
    with sql_of(cj) as sql:
        assert run(tracker.step()) == 0
    assert everything_followed(cj) == before and "BEGIN" not in sql and len(feed.calls) == 4
    assert "price service is down" in tracker.last_error
    feed.fail = {6}                                               # the next pass: its second call fails
    assert run(tracker.step()) == 31 and len(feed.calls) == 6     # the first call's rows are in, the rest untouched
    assert total(cj, "outcomes", "n_samples = 2") == 31 and total(cj, "outcomes", "n_samples = 1") == 40
    feed.fail = False
    clock.t += 1
    assert run(tracker.step()) == 40 and total(cj, "outcomes", "n_samples = 2") == 71

    # a shared call budget: asked before every call; when it is short the tracker goes without
    cj, clock = crowd(tmp_path, "budget.sqlite")
    budget = Budget({"dexscreener": 2}, clock)
    feed = Feed(clock, budget=budget)                             # the price reader counts its own calls, as the real one does
    tracker = OutcomeTracker(cj, feed, cj.cfg, budget=budget, clock=clock)
    assert run(tracker.step()) == 61 and len(feed.calls) == 2     # two calls fit, the third is not made
    assert budget.used("dexscreener") == 2                        # the tracker itself counts nothing on top
    assert total(cj, "outcomes", "n_samples = 0") == 10
    assert run(tracker.step()) == 0 and len(feed.calls) == 2      # no room at all: not one call
    clock.t += 60
    assert run(tracker.step()) == 10 and len(feed.calls) == 3     # a minute later the rest is caught up
    clock.t += 10 * MIN
    budget.pause(60)                                              # a "too many requests" answer paused discovery
    assert run(tracker.step()) == 0 and len(feed.calls) == 3
    clock.t += 60
    assert run(tracker.step()) == 61 and len(feed.calls) == 5

    # the tracker's own ceiling: max_calls_per_min, whatever is waiting
    cj, clock = crowd(tmp_path, "ceiling.sqlite", max_calls_per_min=2)
    feed = Feed(clock)
    tracker = OutcomeTracker(cj, feed, cj.cfg, clock=clock)
    assert run(tracker.step()) == 60 and [len(call) for call in feed.calls] == [30, 30]
    waiting = [r["cand_id"] for r in cj.db.execute("SELECT cand_id FROM outcomes WHERE n_samples = 0")]
    assert sorted(waiting) == list(range(1, 12)) and feed.calls[0][0] == "Mint000"      # the 60 youngest went first
    clock.t += 59
    assert run(tracker.step()) == 0 and len(feed.calls) == 2      # the minute is not over
    clock.t += 1
    assert run(tracker.step()) == 11 and len(feed.calls) == 3     # then the older rows get their turn
    assert total(cj, "outcomes", "n_samples = 1") == 71


def test_finish_stores_replay_of_unchanged_simulate(tmp_path):
    assert outcomes.replay is simulate.replay                     # the time machine itself, not a copy of it
    cfg = cfg_with(journal={"follow_days": 1})
    clock = Clock()
    cj = journal(tmp_path, clock, cfg=cfg)
    stopped = cj.record(cand(mint="MintAAA", trip=0.04))          # would have bought; quoted buy-then-sell cost 4%
    skipped = cj.record(cand(mint="MintBBB", decision="skip", gates=("trip.cost",), trip=0.04))
    rugged = cj.record(cand(mint="MintCCC", trip=0.04))           # would have bought; the pool is gone a moment later
    falls = {0: 1.02, 30: 0.6 * 1.02}                             # at the reference price, 40% under it, then no pool
    marks = {"MintAAA": falls, "MintBBB": falls, "MintCCC": {0: 1.02}}
    feed = Feed(clock, lambda mint, now: marks[mint].get(now - T0))
    tracker = OutcomeTracker(cj, feed, cfg, clock=clock)
    follow(tracker, cj, clock, stopped, until=T0 + 90)
    assert outcome(cj, stopped)["status"] == "open" and outcome(cj, stopped)["sim_base"] is None   # not before the end
    r = outcome(cj, rugged)                                       # the rug is over already: its path ends at nothing,
    assert r["status"] == "dead" and cj.path(rugged) == [(0.0, 1.0), (90.0, 0.0)]
    assert r["sim_base"] == simulate.replay(cj.path(rugged), cfg["exits"], 0.02) == 0.0     # and so does the replay
    follow(tracker, cj, clock, stopped, until=T0 + 120)
    o, path = outcome(cj, stopped), cj.path(stopped)
    assert o["status"] == "dead" and path == [(0.0, 1.0), (30.0, pytest.approx(0.6)), (120.0, 0.0)]
    assert o["sim_base"] == simulate.replay(path, cfg["exits"], 0.02)           # the configured exits over the stored path
    assert o["sim_base"] == pytest.approx(0.6 * 0.98)             # by hand: the -30% stop sells all at 0.6x, less half the cost
    assert o["sim_rules"] == rules_version(cfg, "trend")
    s = outcome(cj, skipped)
    assert (s["status"], s["sim_base"], s["sim_rules"]) == ("dead", None, "")   # turned down: nothing to replay

    # stored once, when the path ended - not worked out again later, under other rules
    other = cfg_with(journal={"follow_days": 1}, exits={"hard_stop_loss_pct": 50})
    assert simulate.replay(path, other["exits"], 0.02) != o["sim_base"]
    later = OutcomeTracker(cj, feed, other, clock=clock)
    follow(later, cj, clock, stopped)
    end = outcome(cj, stopped)
    assert end["status"] == "done" and (end["sim_base"], end["sim_rules"]) == (o["sim_base"], o["sim_rules"])
    assert outcome(cj, skipped)["sim_base"] is None

    # a row that lives to the end of its follow-up: replayed when it is done; no quote -> the assumed cost
    clock = Clock()
    cj = journal(tmp_path, clock, name="winner.sqlite", cfg=cfg)
    won = cj.record(cand(mint="MintCCC", decision="buy", trip=None))
    ref = outcome(cj, won)["ref_price"]
    feed = Feed(clock, lambda mint, now: ref * min(3.0, 1 + (now - T0) / HOUR))  # 2x after an hour, 3x after two, then flat
    tracker = OutcomeTracker(cj, feed, cfg, clock=clock)
    follow(tracker, cj, clock, won, until=T0 + DAY - 1)
    assert outcome(cj, won)["status"] == "open" and outcome(cj, won)["sim_base"] is None
    follow(tracker, cj, clock, won)
    o = outcome(cj, won)
    fee = CFG["checks"]["assumed_round_trip_pct"] / 100 / 2
    assert o["status"] == "done" and o["sim_base"] == simulate.replay(cj.path(won), cfg["exits"], fee)
    assert o["sim_base"] > 2 and o["sim_rules"] == rules_version(cfg, "trend") and o["t_2x"] == HOUR


def test_prune_retention(tmp_path):
    clock = Clock()
    cj = journal(tmp_path, clock)
    old_done = cj.record(cand(mint="MintAAA"))                    # finished long ago: its path goes, its result stays
    old_open = cj.record(cand(mint="MintBBB"))                    # old but still followed: its path is needed
    old_repeat = cj.record(cand(mint="MintAAA", decision="skip", gates=("trip.cost",)))      # a repeat sighting
    old_buy = cj.record(cand(mint="MintAAA", decision="buy"))     # not a first sighting either, but a buy
    unpriced = cj.record(cand(mint="MintCCC", decision="skip", gates=("vet.no_pool",), price=None))
    cj.put(f"overflow:{day_of(T0)}", 7)
    cj.put("note", {"kept": True})
    clock.t = T0 + 50 * DAY
    young_done = cj.record(cand(mint="MintDDD"))                  # finished, but not long enough ago
    young_repeat = cj.record(cand(mint="MintDDD", decision="skip", gates=("trip.cost",)))
    cj.put(f"overflow:{day_of(T0 + 50 * DAY)}", 3)
    cj.save_marks([(old_done, {"status": "done", "sim_base": 1.4, "m_30d": 0.2}), (old_buy, {"status": "done"}),
                   (young_done, {"status": "dead"})],
                  [(old_done, 0, 1.0), (old_done, 60, 1.3), (old_open, 0, 1.0), (old_buy, 0, 1.0), (old_buy, 30, 2.0),
                   (young_done, 0, 1.0)])
    assert total(cj) == 7 and total(cj, "cand_path") == 6

    now = T0 + 94 * DAY                                           # the old rows are 94 days old, the young ones 44
    assert cj.prune(now) == 2 + 2 + 1 + 1                         # two finished paths, one repeat row, one overflow count
    assert cj.path(old_done) == [] and cj.path(old_buy) == []
    assert cj.path(old_open) == [(0.0, 1.0)] and cj.path(young_done) == [(0.0, 1.0)]
    o = outcome(cj, old_done)
    assert (o["status"], o["sim_base"], o["m_30d"]) == ("done", 1.4, 0.2)       # the result outlives the path
    assert {r["id"] for r in cj.rows(None, 0)} == {old_done, old_open, old_buy, unpriced, young_done, young_repeat}
    assert old_repeat not in {r["id"] for r in cj.rows(None, 0)} and total(cj, "outcomes") == 4
    assert cj.get(f"overflow:{day_of(T0)}") is None and cj.get(f"overflow:{day_of(T0 + 50 * DAY)}") == 3
    assert cj.get("note") == {"kept": True} and cj.get("never set", "default") == "default"
    assert cj.prune(now) == 0                                     # nothing left to do

    assert cj.prune(T0 + 141 * DAY) == 3                          # 47 days on: the young path, repeat row and count go too
    assert {r["id"] for r in cj.rows(None, 0)} == {old_done, old_open, old_buy, unpriced, young_done}
    assert cj.path(old_open) == [(0.0, 1.0)] and total(cj, "outcomes") == 4     # first sightings, buys and results stay

    with pytest.raises(ValueError):                               # the tracker may write outcome columns, nothing else
        cj.save_marks([(old_open, {"cand_id": 99})], [])
    assert outcome(cj, old_open)["cand_id"] == old_open


def test_run_steps_every_five_seconds_and_prunes_once_a_day(tmp_path, monkeypatch):
    clock = Clock()
    cj = journal(tmp_path, clock)
    tracker = OutcomeTracker(cj, Feed(clock), cj.cfg, clock=clock)
    log: list[str] = []
    naps: list[float] = []

    class Stop(Exception):
        pass

    async def step() -> int:
        log.append("step")
        return 0

    async def nap(seconds: float) -> None:
        naps.append(seconds)
        if len(naps) == 4:
            raise Stop
        clock.t += DAY if len(naps) == 2 else seconds             # the second nap crosses into the next day

    async def to_thread(fn, *args):                               # the prune runs off the loop, on its own connection
        return fn(*args)

    monkeypatch.setattr(tracker, "step", step)
    monkeypatch.setattr(outcomes, "prune_file", lambda file, cfg, now: log.append("prune") or 0)
    monkeypatch.setattr(outcomes, "asyncio", types.SimpleNamespace(sleep=nap, to_thread=to_thread))
    with pytest.raises(Stop):
        run(tracker.run())
    assert naps == [5.0] * 4
    assert log == ["step", "prune", "step", "step", "prune", "step"]


# ── names other parts rely on ────────────────────────────────

def test_rules_version_changes_with_the_rules_that_decide():
    base = rules_version(CFG, "trend")
    assert len(base) == 8 and int(base, 16) >= 0 and base == rules_version(cfg_with(), "trend")
    assert rules_version(CFG, "cluster") != base                  # every lane has its own
    for section in ("universe", "safety", "checks", "exits", "profiles"):
        assert rules_version(cfg_with(**{section: {"made_up_rule": 1}}), "trend") != base, section
    changed = cfg_with(lanes={"trend": {"made_up_rule": 1}})
    assert rules_version(changed, "trend") != base and rules_version(changed, "cluster") == rules_version(CFG, "cluster")
    # what decides nothing about a candidate leaves the version alone
    assert rules_version(cfg_with(journal={"follow_days": 7}, execution={"made_up": 1}), "trend") == base
    assert len(rules_version({}, "trend")) == 8                   # an empty config is no error


def test_every_gate_code_has_a_plain_label(tmp_path):
    for code in (*OTHER_GATES, *SAFETY_CODES, *REASONS):
        assert GATES.get(code), code
    assert all(label == label.strip() and 5 < len(label) < 45 for label in GATES.values())

    # each brake of Protections.check_entry has a code of its own, found from the text it answers with
    store = Store(tmp_path / "store.sqlite")
    halt, soon = str(tmp_path / "HALT"), time.time() + 600

    def refusal(**rules) -> str:
        gate = Protections(dict(CFG["protections"], halt_file=halt, **rules), store).check_entry("MintAAA", "@someone")
        assert not gate.ok
        return protect_code(gate.reason)

    assert refusal(max_buys_per_day=0) == "protect.day_cap"
    assert refusal(max_buys_per_signal_per_day=0) == "protect.signal_cap"
    store.lock("signal:@someone", soon, "one of its last forty trades reached 2x")
    assert refusal() == "protect.benched"
    store.lock("mint:MintAAA", soon, "stopped out a moment ago")
    assert refusal() == "protect.cooldown"
    store.lock("*", soon, "three rugs in a row")
    assert refusal() == "protect.paused"
    Path(halt).write_text("manual\n")
    assert refusal() == "protect.halt"
    assert protect_code("@someone benched: 3% of 40 trades reached 2x") == "protect.benched"
    assert protect_code("something new") == protect_code("") == protect_code(None) == "protect.other"
    assert all(GATES[code] for code in ("protect.halt", "protect.paused", "protect.cooldown", "protect.benched",
                                        "protect.day_cap", "protect.signal_cap", "protect.other"))


def test_candidates_imports_nothing_from_strategy():
    code = "import sys, ctmc.candidates; print(sorted(m for m in sys.modules if m.startswith('ctmc.strategy')))"
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"


def test_for_mode_keeps_paper_and_live_apart(tmp_path):
    paper = CandidateJournal.for_mode("paper", CFG, folder=str(tmp_path))
    live = CandidateJournal.for_mode("live", CFG, folder=str(tmp_path))
    assert paper.file == tmp_path / "paper-candidates.sqlite" and live.file == tmp_path / "live-candidates.sqlite"
    assert paper.record(cand()) == 1 and len(paper.rows(None, 0)) == 1 and live.rows(None, 0) == []
    # a second reader on the same file (the command line, the daily digest) never waits for a write in progress
    paper.db.execute("BEGIN IMMEDIATE")
    paper.db.execute("UPDATE candidates SET repeats = 9")
    reader = CandidateJournal.for_mode("paper", CFG, folder=str(tmp_path))
    assert [r["repeats"] for r in reader.rows("trend", 0)] == [0]
    paper.db.execute("COMMIT")
    assert [r["repeats"] for r in reader.rows("trend", 0)] == [9]
