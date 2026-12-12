"""The trend lane, the lane banner, the daily shadow digest and `ctmc lanes` - no network.

The trending list is served from the recorded 4-row sample through httpx.MockTransport. Coin
addresses are read from that sample or from config.yaml, never typed here.
"""
import argparse
import asyncio
import copy
import io
import json
import random
import sqlite3
import types
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from rich.console import Console

from ctmc import config, lanes, runner
from ctmc.bankroll import Bankroll
from ctmc.candidates import Candidate, CandidateJournal, GateVector
from ctmc.constants import STABLES, WSOL
from ctmc.execution.broker import PaperBroker
from ctmc.lanes import banner, cmd_lanes, digest, send_digest, start
from ctmc.lanes.trend import Trend, features, in_population, parse_rows, tag
from ctmc.models import PairSnapshot, Verdict
from ctmc.pacing import Budget, ShadowGate, limits
from ctmc.protections import Protections
from ctmc.storage import Store
from ctmc.strategy import engine
from ctmc.strategy.engine import Trader

ROOT = Path(__file__).parents[1]
CFG = config.load(ROOT / "config.yaml")
PLAIN = dict(CFG, celebrities=[{"handle": "elonmusk", "id": "44196397"}])
EX = dict(CFG["execution"], paper_fee_pct=0, network_fee_usd=0)
PAYLOAD = json.loads((ROOT / "tests/fixtures/jupiter_tokens_toptrending_1h.4rows.json").read_text(encoding="utf-8"))
MINTS = {row["symbol"]: row["id"] for row in PAYLOAD}
MEMBERS = ["TWO", "FWOG", "reUSD"]                  # AU79 is above the market-cap ceiling
SPACING = CFG["lanes"]["shadow_vet_spacing_s"]
SEED = 3
H, D = 3600, 86400


def at(iso: str) -> float:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


NOW = at("2026-12-10T12:00:00Z")


def norm(line: str) -> str:
    return " ".join(line.split())


def with_trend(cfg=PLAIN, **trend) -> dict:
    return dict(cfg, lanes=dict(cfg["lanes"], trend=dict(cfg["lanes"]["trend"], **trend)))


class Clock:
    def __init__(self, now: float = NOW):
        self.now = now

    def __call__(self) -> float:
        return self.now


class Market:
    def __init__(self, log):
        self.log, self.on_call = log, None

    async def snapshot(self, mint):
        self.log.append(("snapshot", mint))
        self.on_call("dexscreener", 1)
        return PairSnapshot(mint, "MEME", "pair", "raydium", 1.0, 2_000_000, 5_000_000, 600_000, 50_000,
                            0.0, 0.0, 50, 50, 600, 600, 1_600_000_000_000, pools={"raydium": 2_000_000})

    async def round_trip(self, mint, usd):
        self.log.append(("quote", mint))
        self.on_call("jupiter", 2)
        return 0.02

    async def search_ticker(self, ticker, min_liq):
        return None


class Safety:
    def __init__(self, log):
        self.log, self.on_call, self.last_report = log, None, {}

    async def report(self, mint):
        self.log.append(("report", mint))
        self.on_call("rugcheck", 1)
        return {"creator": None, "mint": mint}

    def evaluate_solana(self, rep, overrides=None):
        return Verdict(True, [])

    async def clusters_check(self, rep):
        return Verdict(True, [])


class Feed:
    """The trending endpoint: answers from a script (the last answer repeats), counts requests."""

    def __init__(self, *answers):
        self.answers, self.requests = list(answers) or [PAYLOAD], []

    def __call__(self, request):
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, int):
            return httpx.Response(answer, json={"error": "nope"})
        if isinstance(answer, bytes):
            return httpx.Response(200, content=answer)
        return httpx.Response(200, json=answer)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


def make(tmp_path, keyed=True, cfg=PLAIN, store=None):
    """A trader on fakes, its candidate journal in a file, pacing and journal on one fake clock."""
    log, clock = [], Clock()
    budget = Budget(limits(cfg, keyed), clock=clock)
    market, safety = Market(log), Safety(log)
    market.on_call = safety.on_call = budget.debit
    t = Trader(cfg, PaperBroker(1000, EX), market, safety, store=store,
               bank=Bankroll(cfg, store) if store else None)
    t.cjournal = CandidateJournal(tmp_path / "paper-candidates.sqlite", cfg, clock=clock)
    t.gate = ShadowGate(budget, cfg, keyed, clock=clock)
    t.try_buy = lambda *a, **kw: pytest.fail("the trend lane reached try_buy")
    return t, log, clock, budget


def spy(t) -> list[dict]:
    """Every call the lane makes to Trader.consider, passed on unchanged."""
    offered, real = [], t.consider

    async def consider(mint, lane, reason, **kw):
        offered.append({"mint": mint, "lane": lane, "reason": reason, **kw})
        await real(mint, lane, reason, **kw)

    t.consider = consider
    return offered


def trend(t, budget, feed, cfg=PLAIN, clock=None) -> Trend:
    return Trend(t, t.cjournal, feed.client(), budget, cfg, rng=random.Random(SEED), clock=clock or t.gate.clock)


def rows_of(t) -> list[dict]:
    return [dict(r) for r in t.cjournal.db.execute(
        "SELECT c.*, o.cand_id FROM candidates c LEFT JOIN outcomes o ON o.cand_id = c.id ORDER BY c.id")]


@pytest.fixture
def key(monkeypatch):
    monkeypatch.setenv("JUPITER_API_KEY", "test-key")
    monkeypatch.delenv("JUPITER_API_URL", raising=False)


# ── the list ─────────────────────────────────────────────────
def test_parse_real_fixture_and_missing_fields():
    rows = parse_rows(PAYLOAD)
    assert [r["symbol"] for r in rows] == ["TWO", "AU79", "FWOG", "reUSD"]
    assert [r["mint"] for r in rows] == [raw["id"] for raw in PAYLOAD]
    two, au79, fwog, reusd = rows
    raw_two = PAYLOAD[0]
    assert two["first_pool_at"] == at(raw_two["firstPool"]["createdAt"]) and two["graduated_at"] == at(raw_two["graduatedAt"])
    assert two["price"] == raw_two["usdPrice"] and two["mcap"] == raw_two["mcap"] and two["launchpad"] == "pump.fun"
    assert two["holder_count"] == raw_two["holderCount"] and two["organic_buyers_1h"] == raw_two["stats1h"]["numOrganicBuyers"]
    assert two["top_holders_pct"] == raw_two["audit"]["topHoldersPercentage"]
    assert two["dev_balance_pct"] == raw_two["audit"]["devBalancePercentage"]
    assert au79["organic_score"] == 0                       # a real zero is kept
    # absent in the sample -> absent in the row, never a made-up zero
    assert "organic_buyers_1h" not in fwog and "launchpad" not in fwog and "dev_balance_pct" not in fwog
    assert "graduated_at" not in reusd and "launchpad" not in reusd and reusd["top_holders_pct"] == 100
    assert not any(k.startswith(("num", "trader")) or "traders" in k for r in rows for k in r)   # no raw trader counts
    assert "min_since_graduation" not in features(reusd, PLAIN, NOW)
    assert not any("trader" in k for r in rows for k in features(r, PLAIN, NOW))

    # take every key away, one at a time, at the top and one level down: never raises
    for i, raw in enumerate(PAYLOAD):
        for top in raw:
            broken = copy.deepcopy(PAYLOAD)
            del broken[i][top]
            assert len(parse_rows(broken)) == (3 if top == "id" else 4)
            for sub in raw[top] if isinstance(raw[top], dict) else ():
                broken = copy.deepcopy(PAYLOAD)
                del broken[i][top][sub]
                assert len(parse_rows(broken)) == 4
    assert "first_pool_at" not in parse_rows([{k: v for k, v in PAYLOAD[0].items() if k != "firstPool"}])[0]
    assert parse_rows(None) == [] and parse_rows({"data": PAYLOAD}) == [] and parse_rows([]) == []
    assert parse_rows([None, 3, "x", {}, {"id": 5}, {"id": "  "}]) == []
    odd = {"id": "MintAAA", "mcap": "big", "usdPrice": float("nan"), "holderCount": True, "firstPool": "x",
           "stats1h": None, "audit": [], "graduatedAt": "not a time", "symbol": 7, "launchpad": None}
    assert parse_rows([odd]) == [{"mint": "MintAAA"}]


def test_population_excludes_majors_leaders_and_recent(tmp_path):
    leaders = set(PLAIN["leaders"].values())
    rows = parse_rows(PAYLOAD)
    assert [r["symbol"] for r in rows if in_population(r, PLAIN, leaders)] == MEMBERS
    for mint in (WSOL, *STABLES):
        assert not in_population({"mint": mint, "mcap": 1.0}, PLAIN, set())
    wif = PLAIN["leaders"]["WIF"]
    assert not in_population({"mint": wif, "mcap": 1.0}, PLAIN, leaders)
    assert in_population({"mint": wif, "mcap": 1.0}, PLAIN, set())        # it is the leader list that keeps it out
    two = rows[0]
    assert not in_population(two, with_trend(blocklist=[two["mint"]]), leaders)
    assert in_population(two, with_trend(max_mcap_usd=two["mcap"]), leaders)          # at the ceiling: in
    assert not in_population(two, with_trend(max_mcap_usd=two["mcap"] - 1), leaders)  # above it: out
    assert in_population({"mint": "MintAAA"}, PLAIN, leaders)              # no market cap on the list: in
    assert in_population(rows[1], with_trend(max_mcap_usd=10 ** 12), leaders)   # AU79 only by the ceiling

    # once per 24 hours is the journal's answer for the trend lane, nothing kept in the lane
    t, _, clock, budget = make(tmp_path)
    t.cjournal.record(Candidate(two["mint"], "trend", decision="shadow", price=1.0))
    t.cjournal.record(Candidate(MINTS["FWOG"], "cluster", decision="shadow", price=1.0))   # another lane's look
    clock.now += 23 * H
    for lane in (trend(t, budget, Feed()), trend(t, budget, Feed())):
        assert [r["symbol"] for r in lane._members(rows, clock.now)] == ["FWOG", "reUSD"]
    clock.now += H + 1
    assert [r["symbol"] for r in trend(t, budget, Feed())._members(rows, clock.now)] == MEMBERS
    assert [r["symbol"] for r in trend(t, budget, Feed(), cfg=with_trend(once_per_hours=48))._members(rows, clock.now)] \
        == ["FWOG", "reUSD"]


def test_tags_by_first_pool_age():
    rows = {r["symbol"]: r for r in parse_rows(PAYLOAD)}
    assert {s: tag(r, PLAIN, NOW) for s, r in rows.items()} == {"TWO": "new", "AU79": "new", "FWOG": "revival",
                                                                  "reUSD": "revival"}
    aged = lambda s: {"mint": "MintAAA", "first_pool_at": NOW - s}      # noqa: E731
    assert [tag(aged(s), PLAIN, NOW) for s in (0, 48 * H - 1, 48 * H, 30 * D, 30 * D + 1)] == \
        ["new", "new", "trend", "trend", "revival"]
    assert tag({"mint": "MintAAA"}, PLAIN, NOW) == "trend"           # age unknown
    short = with_trend(tags={"new_max_hours": 1, "revival_min_days": 2})
    assert [tag(aged(s), short, NOW) for s in (H - 1, 2 * H, 2 * D + 1)] == ["new", "trend", "revival"]
    assert tag(aged(H), {"tags": {"new_max_hours": 2}}, NOW) == "new"  # the section alone works too

    f = features(rows["TWO"], PLAIN, NOW)
    raw = PAYLOAD[0]
    assert f["tag"] == "new" and f["price"] == raw["usdPrice"] and f["launchpad"] == "pump.fun"
    assert f["min_since_graduation"] == round((NOW - at(raw["graduatedAt"])) / 60, 1)
    assert (f["holder_count"], f["organic_score"], f["buy_volume_1h"], f["sell_volume_1h"], f["organic_buyers_1h"],
            f["top_holders_pct"]) == (raw["holderCount"], raw["organicScore"], raw["stats1h"]["buyVolume"],
                                      raw["stats1h"]["sellVolume"], raw["stats1h"]["numOrganicBuyers"],
                                      raw["audit"]["topHoldersPercentage"])
    assert f["list_mcap"] == raw["mcap"] and f["list_liquidity"] == raw["liquidity"]
    g = features(rows["FWOG"], PLAIN, NOW)
    assert g["tag"] == "revival" and "organic_buyers_1h" not in g and "min_since_graduation" in g


# ── the poller ───────────────────────────────────────────────
def test_poll_offers_every_member_once_and_never_vets(tmp_path, key):
    t, log, clock, budget = make(tmp_path)
    offered, feed = spy(t), Feed()
    lane = trend(t, budget, feed)
    expected = [MINTS[s] for s in MEMBERS]
    random.Random(SEED).shuffle(expected)
    assert expected != [MINTS[s] for s in MEMBERS]                  # the seed really reorders them

    async def go():
        assert await lane.poll_once() == 3
        assert log == [] and t.gate.pending == 3                    # queued, nothing checked by the lane
        clock.now += CFG["lanes"]["shadow_max_wait_s"] + 1          # nobody checks them in time
        assert await t._shadow_step() == ""
        assert await lane.poll_once() == 0                          # recorded: not offered again today
        clock.now += 24 * H + 1
        assert await lane.poll_once() == 3                          # a day later: members again
        for _ in range(3):
            clock.now += SPACING + 1
            assert await t._shadow_step() == "done"                 # the shadow worker checks them, not the lane

    asyncio.run(go())
    assert [o["mint"] for o in offered[:3]] == expected and sorted(o["mint"] for o in offered[3:]) == sorted(expected)
    assert {(o["lane"], o["signal"]) for o in offered} == {("trend", "trend")}
    assert all(o["features"]["tag"] in ("new", "trend", "revival") and o["features"]["price"] > 0 for o in offered)
    assert all("trending" in o["reason"] for o in offered) and MINTS["AU79"] not in {o["mint"] for o in offered}
    assert len(feed.requests) == 3 and {r.url.path for r in feed.requests} == {"/tokens/v2/toptrending/1h"}
    assert {r.headers["x-api-key"] for r in feed.requests} == {"test-key"}
    assert {name for name, _ in log} == {"snapshot", "report", "quote"} and len([n for n, _ in log if n == "snapshot"]) == 3

    rows = rows_of(t)
    first, later = rows[:3], rows[3:]
    price = {raw["id"]: raw["usdPrice"] for raw in PAYLOAD}
    assert {(r["gate"], r["vetted"], r["decision"], r["is_first"]) for r in first} == {("budget.stale", 0, "skip", 1)}
    assert all(r["price"] == price[r["mint"]] and r["cand_id"] == r["id"] for r in first)   # unvetted, still followed
    assert [r["decision"] for r in later] == ["shadow"] * 3 and all(r["vetted"] for r in later)
    assert not t.positions and t.broker.cash == 1000


def test_trend_stops_while_halted_and_resumes_the_next_utc_day(tmp_path, key, monkeypatch):
    day = {"now": "2030-01-01"}
    monkeypatch.setattr(engine, "utc_day", lambda: day["now"])
    t, log, clock, budget = make(tmp_path)
    feed = Feed()
    lane = trend(t, budget, feed)
    t._check_daily_limit()                                          # start-up
    t.broker.cash = 800                                             # -20% today, and nothing is held
    t._check_daily_limit()
    assert t.halted and not t.positions

    async def go():
        assert await lane.poll_once() == 0 and feed.requests == []  # stopped while halted
        day["now"] = "2030-01-02"                                   # no price tick of a held coin runs
        assert await lane.poll_once() == 3                          # the poll itself sees the new day

    asyncio.run(go())
    assert not t.halted and len(feed.requests) == 1


def test_keyless_trend_is_inert_and_says_so(tmp_path, monkeypatch):
    monkeypatch.delenv("JUPITER_API_KEY", raising=False)
    t, log, clock, budget = make(tmp_path, keyed=False)
    feed = Feed()
    assert [name for name, _ in start(t, t.cjournal, feed.client(), budget, PLAIN, False)] == []
    assert [name for name, _ in start(t, t.cjournal, feed.client(), budget, PLAIN, True)] == ["trend list"]
    assert start(t, None, feed.client(), budget, PLAIN, True) == []       # no journal: no lane task either
    offered = spy(t)
    assert asyncio.run(trend(t, budget, feed).poll_once()) == 0
    assert feed.requests == [] and budget.used("jupiter") == 0 and offered == [] and log == []

    lines = [norm(x) for x in banner(PLAIN, t.bank, t.cjournal, 0, False, False)]
    assert "trend shadow INERT: set JUPITER_API_KEY (free) - without it discovery makes no Jupiter call" in lines
    assert lines[-3] == "vault: in-memory (tests only) · shadow vets: OFF - no JUPITER_API_KEY"
    keyed = [norm(x) for x in banner(PLAIN, t.bank, t.cjournal, 0, False, True)]
    assert "trend shadow 0 of 100 would-buy entries, 0 of 45 days (real money: not in this version)" in keyed

    # the command line on a fresh checkout: the same banner, nothing started, nothing created
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(httpx.AsyncClient, "send", lambda *a, **kw: pytest.fail("ctmc lanes made a call"))
    out = io.StringIO()
    cmd_lanes(PLAIN, argparse.Namespace(live=False), Console(file=out, width=200))
    printed = [norm(x) for x in out.getvalue().splitlines()]
    assert printed[0] == "lane mode status"
    assert "cluster shadow INERT: data/kols.json is empty - run `python -m ctmc kols discover` (needs HELIUS_API_KEY)" in printed
    assert "trend shadow INERT: set JUPITER_API_KEY (free) - without it discovery makes no Jupiter call" in printed
    assert "vault: persistent (data/paper.sqlite) · shadow vets: OFF - no JUPITER_API_KEY" in printed
    assert not (tmp_path / "data" / "paper-candidates.sqlite").exists()
    assert Store(tmp_path / "data" / "paper.sqlite").get("vault") is None

    # the runner's start-up: the same banner, printed once, and no trend task without a key
    class Past(Exception):
        pass

    async def no_ids(*a, **kw):
        return []

    def stop_here(*a, **kw):                              # the first thing after the lanes block
        raise Past

    started, real_start = [], lanes.start
    monkeypatch.setattr(lanes, "start", lambda *a, **kw: started.extend(real_start(*a, **kw)) or started)
    monkeypatch.setattr(runner, "RugWatch", stop_here)
    monkeypatch.setattr(runner, "resolve_ids", no_ids)
    monkeypatch.setattr(runner, "httpx", types.SimpleNamespace(Limits=httpx.Limits, AsyncClient=lambda **kw: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: pytest.fail(f"no network in tests: {r.url}")))))
    (tmp_path / "run").mkdir()
    monkeypatch.chdir(tmp_path / "run")
    cfg = config.load(ROOT / "config.yaml")
    cfg["rugwatch"]["enabled"] = True
    out = io.StringIO()
    with pytest.raises(Past):
        asyncio.run(runner.run(cfg, False, Console(file=out, width=200)))
    shown = [norm(x) for x in out.getvalue().splitlines()]
    assert shown.count("lane mode status") == 1 and shown == printed
    assert [name for name, _ in started] == ["shadow digest"]


def test_poll_failure_backs_off_and_records_gap(tmp_path, key, monkeypatch):
    t, log, clock, budget = make(tmp_path)
    offered = spy(t)
    feed = Feed(500, {"tokens": PAYLOAD}, 429, [{"no": "id"}], b"<html>", PAYLOAD, 503)
    lane = trend(t, budget, feed)
    debits, debit = [], budget.debit
    budget.debit = lambda name, n=1: (debits.append((name, n)), debit(name, n))
    notes = lambda: [e.detail for e in t.events if e.kind == "KOL" and e.symbol == "trend"]   # noqa: E731

    async def go():
        times, delays = [], []
        for step in range(7):
            if step == 3:
                assert budget.paused() and await lane.poll_once() == 0      # a 429 paused discovery: no call
                assert len(feed.requests) == 3
                clock.now += CFG["lanes"]["backoff_seconds"]
            clock.now += 10
            times.append(clock.now)
            assert await lane.poll_once() == (3 if step == 5 else 0)
            delays.append(lane.delay)
            if step == 4:
                assert offered == [] and len(notes()) == 1                  # one note for the whole bad run
        return times, delays

    times, delays = asyncio.run(go())
    assert delays == [600, 1200, 1800, 1800, 1800, 300, 600]
    assert len(feed.requests) == 7 and debits == [("jupiter", 1)] * 7     # every call debited, nothing else
    assert t.cjournal.get("gap:trend") == [[times[0], times[5]], [times[6], times[6]]]
    assert len(notes()) == 2 and notes()[0].startswith("trending list unavailable (HTTP 500)")
    assert len(offered) == 3                                                 # only the good answer reached the trader

    # a failure half-way through the members: nobody is offered anything
    clock.now += 24 * H + 1
    real, calls = t.cjournal.seen, []

    def seen(*a):
        calls.append(a)
        if len(calls) == 2:
            raise sqlite3.OperationalError("disk I/O error")
        return real(*a)

    t.cjournal.seen = seen
    feed.answers = [PAYLOAD]
    assert asyncio.run(lane.poll_once()) == 0 and len(offered) == 3 and len(calls) == 2
    t.cjournal.seen = real

    # the gap list keeps the last 50 stretches
    t.cjournal.put("gap:trend", [[i, i] for i in range(60)])
    lane.failing, feed.answers = False, [500]
    asyncio.run(lane.poll_once())
    gaps = t.cjournal.get("gap:trend")
    assert len(gaps) == 50 and gaps[0] == [11, 11] and gaps[-1] == [clock.now, clock.now]

    # run() never raises into the runner: it backs off and goes on
    class Stop(BaseException):
        pass

    slept = []

    async def sleep(s):
        slept.append(s)
        if len(slept) == 4:
            raise Stop

    async def broken():
        raise RuntimeError("bug")

    other = trend(t, budget, Feed())
    other.poll_once = broken
    monkeypatch.setattr(asyncio, "sleep", sleep)
    before = len(notes())
    with pytest.raises(Stop):
        asyncio.run(other.run())
    assert slept == [600, 1200, 1800, 1800] and len(notes()) == before + 1


def test_shadow_poll_spends_nothing(tmp_path, key):
    store = Store(tmp_path / "paper.sqlite")
    t, log, clock, budget = make(tmp_path, store=store)
    t.protect = Protections(dict(CFG["protections"], halt_file=str(tmp_path / "HALT")), store)
    t.protect.check_entry = lambda *a: pytest.fail("a shadow poll touched the protections")
    t.protect.after_close = lambda *a: pytest.fail("a shadow poll touched the protections")
    t.bank.vault.ensure(0.0)
    tables = ("positions", "fills", "locks", "kv", "vault_ledger", "equity")

    def state():
        return (t.broker.cash, dict(t.positions), dict(t.bank._buys), t.halted, t.protect.halted(), t.closed_pnl,
                {name: store.db.execute(f"SELECT * FROM {name}").fetchall() for name in tables})

    before = state()

    async def go():
        assert await trend(t, budget, Feed()).poll_once() == 3
        for _ in range(3):
            clock.now += SPACING + 1
            assert await t._shadow_step() == "done"

    asyncio.run(go())
    assert state() == before
    rows = rows_of(t)
    assert [r["decision"] for r in rows] == ["shadow"] * 3 and all(r["size_usd"] > 0 for r in rows)
    assert not [e for e in t.events if e.kind in ("BUY", "SELL")]


# ── banner and digest ────────────────────────────────────────
def test_banner_names_inert_unproven_and_live_guard(tmp_path):
    clock = Clock()
    cj = CandidateJournal(":memory:", PLAIN, clock=clock)
    cj.record(Candidate("MintAAA", "trend", decision="shadow", price=1.0))
    cj.record(Candidate("MintBBB", "trend", decision="skip", price=1.0))      # not a would-buy
    clock.now += D
    cj.record(Candidate("MintCCC", "trend", decision="shadow", price=1.0))
    lines = banner(PLAIN, Bankroll(PLAIN, None), cj, 0, False, True)
    assert lines[0] == "lane       mode     status"
    table = [x for x in lines[1:] if not x.startswith(("vault:", "leader", "smart-money"))]
    assert {x.index(x.split()[2]) for x in table} == {len("lane       mode     ")}   # one status column
    flat = [norm(x) for x in lines]
    assert "celebrity live primary path" in flat
    for lane in ("caller", "narrative", "wallet", "dip"):
        assert f"{lane} live UNPROVEN - kept as before (no finding); `mode: shadow` records without trading" in flat
    assert "cluster shadow INERT: data/kols.json is empty - run `python -m ctmc kols discover` (needs HELIUS_API_KEY)" in flat
    assert "trend shadow 2 of 100 would-buy entries, 2 of 45 days (real money: not in this version)" in flat
    assert flat[-3:] == ["vault: in-memory (tests only) · shadow vets: 1 per 30 s",
                         "leader mints (never bought): WIF, FARTCOIN",
                         "smart-money registry: 0 entries in data/kols.json"]
    assert "cluster shadow 0 of 100 would-buy entries, 0 of 45 days (real money: not in this version)" in \
        [norm(x) for x in banner(PLAIN, Bankroll(PLAIN, None), cj, 12, False, True)]

    forced = with_trend(mode="live", force_live=True)
    paper = [norm(x) for x in banner(forced, Bankroll(forced, None), cj, 0, False, True)]
    assert "trend live UNPROVEN - paper-trading without a record" in paper
    live = [norm(x) for x in banner(forced, Bankroll(forced, None, live=True), cj, 0, True, True)]
    assert "trend shadow configured live, running SHADOW - discovery lanes cannot trade real money in this version" in live
    off = with_trend(mode="off")
    assert "trend off switched off - nothing traded, nothing recorded" in \
        [norm(x) for x in banner(off, Bankroll(off, None), cj, 0, False, True)]
    shadowed = dict(PLAIN, lanes=dict(PLAIN["lanes"], caller={"mode": "shadow"}))
    assert any(x.startswith("caller shadow UNPROVEN") for x in
               (norm(y) for y in banner(shadowed, Bankroll(shadowed, None), cj, 0, False, True)))

    store = Store(tmp_path / "paper.sqlite")
    persistent = [norm(x) for x in banner(PLAIN, Bankroll(PLAIN, store), None, 0, False, True)]
    assert f"vault: persistent ({store.path.as_posix()}) · shadow vets: OFF - the candidate journal is off" in persistent
    assert "trend shadow nothing recorded - the candidate journal is off" in persistent
    assert store.get("vault") is None                                       # the banner creates no vault row


def test_commands_named_to_the_user_can_be_typed():
    # nothing installs a `ctmc` command: whatever the banner or the docs tell the user to run is `python -m ctmc ...`
    shown = banner(PLAIN, Bankroll(PLAIN, None), CandidateJournal(":memory:", PLAIN), 0, False, False)
    assert any("`python -m ctmc kols discover`" in x for x in shown)
    texts = {"banner": "\n".join(shown),
             **{rel: (ROOT / rel).read_text(encoding="utf-8") for rel in ("README.md", "docs/METRICS.md")}}
    assert [name for name, text in texts.items() if "`ctmc " in text] == []


def _cand(mint, lane, decision, symbol="", failed=(), vetted=True, price=1.0):
    return Candidate(mint, lane, decision=decision, symbol=symbol, vetted=vetted, price=price,
                     gates=GateVector(list(failed)))


def test_digest_lists_would_buys_and_is_empty_without_rows(tmp_path, monkeypatch):
    assert digest([], 12.5) == ""

    def row(mint, lane, decision, symbol="", failed=(), vetted=1):
        return {"mint": mint, "lane": lane, "decision": decision, "symbol": symbol, "vetted": vetted,
                "failed": json.dumps(list(failed)), "gate": failed[0] if failed else "", "day": "2026-12-10"}

    rows = [row(f"Mint{i:02d}", "trend", "shadow", f"S{i}") for i in range(1, 13)]
    rows += [row("Mint01", "trend", "shadow", "S1"),                         # seen twice, counted once
             row("MintL1", "trend", "skip", "L1", ["safety.lp_locked"]),
             row("MintL2", "trend", "skip", "L2", ["safety.lp_locked"]),
             row("MintQ1", "trend", "skip", "Q1", ["universe.liquidity"]),
             row("MintT1", "trend", "skip", "T1", ["safety.top10", "safety.lp_locked"]),     # two gates: not sole
             row("MintU1", "trend", "skip", "U1", ["budget.no_key"], vetted=0),
             row("MintC1", "cluster", "shadow", "BAD\nNAME\x1b[31m")]
    text = digest(rows, 12.5)
    lines = text.splitlines()
    assert lines[0] == "SHADOW LANES · 2026-12-10 (UTC)"
    assert lines[1:4] == ["cluster: 1 coin seen", "  would have bought 1: BAD NAME [31m", "  blocked by one gate only: none"]
    assert lines[4:8] == ["trend: 17 coins seen",
                          "  would have bought 12: S1, S2, S3, S4, S5, S6, S7, S8, S9, S10 and 2 more",
                          "  blocked by one gate only: 3, most often liquidity not locked (safety.lp_locked, 2)",
                          "  not fully checked: 1"]
    assert lines[-1] == "Unproven lanes - not orders. Cap per coin if one were live: $12.50." and "S11" not in text
    assert "\x1b" not in text

    # the daily task: yesterday's shadow rows, read in a thread on a connection of its own, sent once
    clock = Clock(at("2026-12-10T09:00:00Z"))
    t, _, _, _ = make(tmp_path)
    cj = t.cjournal = CandidateJournal(tmp_path / "digest-candidates.sqlite", PLAIN, clock=clock)
    cj.record(_cand("MintAAA", "trend", "shadow", "AAA"))
    cj.record(_cand("MintBBB", "trend", "skip", "BBB", ["safety.top10"]))
    cj.record(_cand("MintCCC", "celebrity", "buy", "CCC"))                  # a live lane: not in the digest
    clock.now = at("2026-12-09T09:00:00Z")
    cj.record(_cand("MintDDD", "trend", "shadow", "DDD"))                    # the day before: not in it either
    sent, threads, real = [], [], asyncio.to_thread

    async def send(text):
        sent.append(text)

    async def to_thread(fn, *a):
        threads.append(fn.__name__)
        return await real(fn, *a)

    monkeypatch.setattr(asyncio, "to_thread", to_thread)
    now = at("2026-12-11T00:01:00Z")
    text = asyncio.run(send_digest(t, cj, PLAIN, send, now))
    cap = t.bank._cap("trend", t.bank.te(t.broker.cash, t.banked()))
    assert sent == [text] and threads == ["_day_rows"]
    assert "trend: 2 coins seen" in text and "would have bought 1: AAA" in text and "CCC" not in text and "DDD" not in text
    assert "most often top 10 wallets hold too much (safety.top10, 1)" in text
    assert text.endswith(f"Cap per coin if one were live: ${cap:,.2f}.") and cap > 0
    assert asyncio.run(send_digest(t, cj, PLAIN, send, now + H)) == "" and len(sent) == 1   # once per day
    assert asyncio.run(send_digest(t, cj, PLAIN, send, now + D)) == "" and len(sent) == 1   # an empty day: nothing sent

    names = lambda cfg, send: [n for n, _ in start(t, cj, None, None, cfg, False, send=send)]   # noqa: E731
    assert names(PLAIN, send) == ["shadow digest"] and names(PLAIN, None) == []
    assert names(dict(PLAIN, notify=dict(PLAIN["notify"], shadow_digest=False)), send) == []
