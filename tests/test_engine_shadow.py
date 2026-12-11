"""Engine candidates, the shadow worker and the hack-report wiring — no network.

Every fake that stands for an outside call writes its name into one call log, so a test can
say exactly what was awaited and in which order. Pacing runs on a fake clock.
"""
import asyncio
import copy
import time
import types
from pathlib import Path

import pytest

from ctmc import config
from ctmc.bankroll import Bankroll
from ctmc.candidates import CandidateJournal
from ctmc.execution.broker import PaperBroker, TradeError
from ctmc.feeds.twitter import Tweet
from ctmc.models import PairSnapshot, Verdict
from ctmc.notify import Notifier, TelegramControl
from ctmc.pacing import Budget, ShadowGate, limits
from ctmc.signals.hackguard import HackGuard
from ctmc.storage import Store
from ctmc.strategy.engine import Event, Trader

ROOT = Path(__file__).parents[1]
CFG = config.load(ROOT / "config.yaml")
EX = dict(CFG["execution"], paper_fee_pct=0, network_fee_usd=0)
MINT = "7GCihgDB8fe6KNjn2MYtkzZcRjQy3t9GHdC8uHYmW2hr"                 # public sample coins (tests/fixtures/public_addresses.txt)
MINT2 = "9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin"
OLD = 1_600_000_000_000
ELON, TRUMP, CALLER, SLEUTH, FLOOR = "44196397", "25073877", "777", "888", "991"
CELEBS = [{"handle": "elonmusk", "id": ELON}, {"handle": "realDonaldTrump", "id": TRUMP},
          {"handle": "CallerX", "id": CALLER, "tier": "caller"},
          {"handle": "SleuthX", "id": SLEUTH, "tier": "watchdog"},
          {"handle": "SolanaFloor", "id": FLOOR, "tier": "caller"}]
PLAIN = dict(CFG, celebrities=CELEBS, exits=dict(CFG["exits"], est_sell_fee_usd=0))
SPACING = PLAIN["lanes"]["shadow_vet_spacing_s"]
QUIET = PLAIN["lanes"]["shadow_quiet_after_tweet_s"]


def run(coro):
    return asyncio.run(coro)


def snap(token=MINT, price=1.0, liq=2_000_000, mcap=0.0):
    return PairSnapshot(token, "MEME", "pair", "raydium", price, liq, 5_000_000, 600_000, 50_000,
                        0.0, 0.0, 50, 50, 600, 600, OLD, pools={"raydium": liq}, market_cap=mcap)


class Clock:
    def __init__(self, now: float = 10_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


class Market:
    """Snapshot and buy-then-sell quote. `hold` makes a coin's snapshot wait for an event."""

    def __init__(self, log, trip=0.02, snaps=None):
        self.log, self.trip, self.snaps, self.hold = log, trip, snaps or {}, {}
        self.on_call = None
        self.seen_while = []                              # (lock held, buys in flight) at every snapshot

    async def snapshot(self, mint):
        self.log.append(("snapshot", mint))
        if self.on_call:
            self.on_call("dexscreener", 1)
        self.seen_while.append((self.trader.lock.locked(), bool(self.trader._buying)))
        if mint in self.hold:
            await self.hold[mint].wait()
        return self.snaps.get(mint) or snap(mint)

    async def round_trip(self, mint, usd):
        self.log.append(("quote", mint))
        if self.on_call:
            self.on_call("jupiter", 2)
        return self.trip

    async def search_ticker(self, ticker, min_liq):
        return None


class Safety:
    def __init__(self, log, verdict=None, broken=False):
        self.log, self.broken, self.last_report = log, broken, {}
        self.verdict = verdict if verdict is not None else Verdict(True, [])
        self.on_call = None

    async def report(self, mint):
        self.log.append(("report", mint))
        if self.on_call:
            self.on_call("rugcheck", 1)
        if self.broken:
            raise ConnectionError("rugcheck down")
        return {"creator": None, "mint": mint}

    def evaluate_solana(self, rep, overrides=None):
        return self.verdict

    async def clusters_check(self, rep):
        self.log.append(("clusters", rep["mint"]))       # the existing bubble-map step (no call of its own here)
        return Verdict(True, [])


class Broker(PaperBroker):
    def __init__(self, log, cash=1000, fail=False):
        super().__init__(cash, EX)
        self.log, self.fail = log, fail

    async def buy(self, token, usd, price, liquidity_usd):
        self.log.append(("buy", token))
        if self.fail:
            raise TradeError("route vanished")
        return await super().buy(token, usd, price, liquidity_usd)


class Rows:
    """Stand-in candidate journal: a copy of every row, in order, also noted in the call log."""

    def __init__(self, log, trader=None):
        self.log, self.trader, self.rows, self.errors, self.last_error = log, trader, [], 0, ""

    def record(self, c):
        self.rows.append(copy.deepcopy(c))
        self.log.append(("journal", c.decision, c.mint in self.trader.positions))
        return len(self.rows)


class Smart:
    """Just enough of the smart-money layer: optional objection, a cluster on every coin."""

    def __init__(self, objection=""):
        self.objection = objection

    async def confluence(self, mint):
        return None

    def entry_warning(self, mint, change_m5):
        return self.objection

    def size_multiplier(self, conf):
        return 1.0

    def consensus(self, mint):
        return types.SimpleNamespace(describe=lambda: "no smart wallets")

    def cluster(self, mint):
        return types.SimpleNamespace(describe=lambda: "4 proven wallets in")

    def is_cluster(self, c):
        return True

    def opened(self, mint, conf):
        pass

    def closed(self, mint):
        pass


def make(cfg=None, keyed=True, guard=False, store=None, **kw):
    """A trader on fakes with a call log, a row log, a shadow gate on a fake clock."""
    log, clock = [], Clock()
    cfg = cfg or PLAIN
    budget = Budget(limits(cfg, keyed), clock=clock)
    market, safety = kw.pop("market", None) or Market(log), kw.pop("safety", None) or Safety(log)
    market.log = safety.log = log
    market.on_call = safety.on_call = budget.debit
    broker = kw.pop("broker", None) or Broker(log)
    t = Trader(cfg, broker, market, safety, store=store, bank=Bankroll(cfg, store) if store else None, **kw)
    market.trader = t
    t.cjournal = Rows(log, t)
    t.gate = ShadowGate(budget, cfg, keyed, clock=clock)
    if guard:
        t.hackguard = HackGuard(dict(cfg["hackguard"]))
    return t, log, clock


def tweet(author, text):
    return Tweet(id=str(time.time_ns()), author_id=author, text=text, created_at=time.time())


def elon(text=f"this is going to be huge pump.fun/coin/{MINT}"):
    return tweet(ELON, text)


def calls(log, *names):
    return [entry for entry in log if entry[0] in names]


async def until(cond, turns=50):
    for _ in range(turns):
        if cond():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition never came true")


# ── every refusal is one row ─────────────────────────────────
def _setup(stage, t):
    """Put the trader into the state that makes `stage` refuse. Returns the coroutine to run."""
    buy = lambda **kw: t.try_buy(MINT, "test", signal="@elonmusk", **kw)    # noqa: E731
    if stage == "not_ready":
        t.ready = False
    elif stage == "banned":
        t.blacklist[MINT] = (time.time() + 60, "flagged by @SleuthX")
    elif stage == "protect":
        t.protect = types.SimpleNamespace(check_entry=lambda mint, sig: types.SimpleNamespace(
            ok=False, reason="paused until 18:00 (telegram /pause)", scale=1.0))
    elif stage == "leader":
        t.leaders = types.SimpleNamespace(entries_blocked=lambda: True, worst=lambda: ("SOL", -6.0), stale=lambda: False)
    elif stage == "vet":
        t.safety.verdict = Verdict(False, ["top 10 wallets hold 61%"], codes=["safety.top10"])
    elif stage == "objection":
        t.smart = Smart("smart money is selling into this hype")
    elif stage in ("hack_block", "hack_compromised"):
        t.hackguard = HackGuard(dict(CFG["hackguard"]))
        if stage == "hack_compromised":
            t.hackguard.mark_compromised("elonmusk", "said so itself")
            return t.on_tweet(elon())
        return t.on_tweet(elon(f"presale live, connect wallet and claim your tokens: pump.fun/coin/{MINT}"))
    elif stage == "origin":
        t.hackguard = HackGuard(dict(CFG["hackguard"]))
        t.hackguard.block("elonmusk", 2, "reported hacked", by="realDonaldTrump")
        return t.try_buy(MINT, "narrative", signal="narrative:@elonmusk", origin_handle="elonmusk")
    elif stage == "caller":
        return t.on_tweet(tweet(CALLER, f"aping pump.fun/coin/{MINT}"))
    elif stage == "size":
        t.cfg = dict(t.cfg, bankroll=dict(CFG["bankroll"], max_open_positions=0))
        t.bank.cfg = t.cfg
    elif stage == "cost":
        t.cfg = dict(t.cfg, execution=dict(CFG["execution"], network_fee_usd=2.0))
    elif stage == "broker":
        t.broker.fail = True
    elif stage == "halted":
        t.halted = True
    elif stage == "held":
        run(t.try_buy(MINT, "first", signal="@elonmusk"))
        t.cjournal.rows.clear()
        t.events.clear()
    elif stage == "leader_mint":
        t.leader_mints[MINT] = "SOL"
    elif stage == "buying":
        t._buying.add(MINT)
    return buy()


@pytest.mark.parametrize("stage,code,vetted", [
    ("not_ready", "pre.not_ready", False), ("banned", "pre.banned", False), ("protect", "protect.paused", False),
    ("leader", "leader.guard", False), ("vet", "safety.top10", True), ("objection", "smart.objection", True),
    ("hack_block", "hack.block", True), ("hack_compromised", "hack.compromised", True),
    ("origin", "hack.origin", True), ("caller", "caller.unconfirmed", True), ("size", "size.slots", True),
    ("cost", "size.cost", True), ("broker", "broker.failed", True),
    ("halted", None, None), ("held", None, None), ("leader_mint", None, None), ("buying", None, None)])
def test_every_skip_site_journals_one_row(stage, code, vetted):
    t, log, _ = make()
    run(_setup(stage, t))
    rows = t.cjournal.rows
    if code is None:                                      # the silent early returns stay silent
        assert rows == [] and not [e for e in t.events if e.kind == "SKIP"]
        return
    assert len(rows) == 1 and MINT not in t.positions
    row, skip = rows[0], t.events[-1]
    assert skip.kind == "SKIP" and row.decision == "skip" and row.gates.first == code
    assert row.reason == skip.detail and row.vetted is vetted and row.mint == MINT
    assert (row.price == 1.0 and row.symbol == "MEME") if vetted else row.price is None


def test_buy_row_written_after_fill():
    t, log, _ = make()
    run(t.on_tweet(elon()))
    assert log[-2:] == [("buy", MINT), ("journal", "buy", True)]      # the row comes once the position exists
    (row,) = t.cjournal.rows
    p = t.positions[MINT]
    assert row.decision == "buy" and row.lane == "celebrity" and row.signal == "@elonmusk"
    assert row.size_usd == pytest.approx(p.cost_usd) and row.price == 1.0 and row.vetted and row.gates.failed == []
    assert row.trip == pytest.approx(0.02) and row.trip_usd == pytest.approx(100) and row.latency_s is not None
    assert "origin_unknown" not in row.features and row.te == pytest.approx(1000)

    class Broken:                                         # a journal that cannot write never stops a trade
        errors, last_error = 0, ""

        def record(self, c):
            self.errors += 1
            self.last_error = "OperationalError: disk I/O error"

    t, log, _ = make()
    t.cjournal = Broken()
    run(t.on_tweet(elon()))
    run(t.try_buy(MINT2, "again", signal="@elonmusk"))
    assert MINT in t.positions and MINT2 in t.positions
    notes = [e for e in t.events if "candidate journal could not write" in e.detail]
    assert len(notes) == 1 and "disk I/O error" in notes[0].detail             # once a minute, not per row


def test_gate_vector_lists_every_failure_but_verdict_is_first():
    log = []
    m = Market(log, trip=0.5, snaps={MINT: snap(liq=1_000, mcap=5_000_000)})
    s = Safety(log, Verdict(False, ["mint authority NOT revoked", "top 10 hold 70%"],
                            codes=["safety.mint_authority", "safety.top10"], facts={"top10_pct": 70.0}))
    t, log, _ = make(market=m, safety=s)
    v, sn, _, profile = run(t.vet(MINT, "celebrity", 100))
    assert not v and "liquidity $1,000" in v.reasons[0] and v.codes[0] == "universe.liquidity"
    assert v.gates.failed == ["universe.liquidity", "universe.mcap_liq", "trip.cost",
                              "safety.mint_authority", "safety.top10"]
    assert v.gates.first == "universe.liquidity" and v.gates.sole == "" and v.facts["top10_pct"] == 70.0
    assert v.gates.values["liquidity"] == 1_000 and v.gates.values["ratio"] == pytest.approx(5_000)
    assert v.trip == pytest.approx(0.5) and not calls(log, "clusters")         # later checks wait for the static ones
    run(t.try_buy(MINT, "test", signal="@elonmusk"))
    (row,) = t.cjournal.rows
    assert row.gates.failed == v.gates.failed and row.facts["top10_pct"] == 70.0 and row.vetted
    assert t.events[-1].detail.startswith("liquidity $1,000")                  # the SKIP text is unchanged
    # only the safety report is missing: the cheap gates still run, the row is not a full vector
    t, log, _ = make(market=Market([], trip=0.5), safety=Safety([], broken=True))
    v, _, _, profile = run(t.vet(MINT))
    assert "rugcheck unavailable" in v.reasons[0] and profile == ""
    assert v.gates.failed == ["vet.rugcheck_unavailable", "trip.cost"]
    run(t.try_buy(MINT, "test", signal="@elonmusk"))
    assert t.cjournal.rows[0].gates.first == "vet.rugcheck_unavailable" and not t.cjournal.rows[0].vetted
    # every static gate passes: the bubble map runs and its refusal is the one gate
    t, log, _ = make()
    t.safety.clusters_check = lambda rep: _linked()
    v = run(t.vet(MINT))[0]
    assert not v and v.gates.failed == ["clusters.linked"] and v.gates.sole == "clusters.linked"


async def _linked():
    return Verdict(False, ["top holders funded by one wallet"])


def test_celebrity_path_adds_no_awaits():
    t, log, _ = make(guard=True)
    run(t.on_tweet(elon()))
    assert MINT in t.positions
    awaited = [name for name, *_ in log if name != "journal"]
    assert awaited == ["snapshot", "report", "quote", "clusters", "buy"]      # the outside calls, nothing else
    assert log[-1] == ("journal", "buy", True) and t.gate.pending == 0    # the row is a plain call after the fill


def test_forty_shadow_candidates_one_vet_per_window():
    t, log, clock = make()
    looks = []
    plain_look = t.shadow_look

    async def timed_look(**kw):
        looks.append(clock.now)
        return await plain_look(**kw)

    t.shadow_look = timed_look

    async def go():
        for i in range(40):                               # forty wallets, forty coins, one tick
            await t.consider(f"Mint{i:03d}", "cluster", "smart-money cluster", signal="kol-cluster")
        assert log == [] and t.gate.pending == 40 and t.cjournal.rows == []    # no call, no row yet
        await t.on_tweet(elon())                          # a celebrity post in the same tick
        assert calls(log, "snapshot", "report", "quote") == [("snapshot", MINT), ("report", MINT), ("quote", MINT)]
        assert MINT in t.positions
        start = clock.now
        for _ in range(125):                              # two minutes of the worker, one round a second
            clock.now += 1
            await t._shadow_step()
        return start

    start = run(go())
    assert [round(x - start) for x in looks] == [QUIET, QUIET + SPACING, QUIET + 2 * SPACING, QUIET + 3 * SPACING]
    shadow_calls = [c for c in calls(log, "snapshot") if c[1] != MINT]
    assert len(shadow_calls) == len(looks) and len(t.cjournal.rows) == 1 + len(looks)   # one vet per look
    assert all(r.decision == "shadow" and r.lane == "cluster" for r in t.cjournal.rows[1:])
    assert list(t.positions) == [MINT] and t.gate.pending == 40 - len(looks)


def test_no_shadow_vet_while_buying_or_right_after_a_tweet():
    t, log, clock = make()

    async def go():
        await t.consider("MintAAA", "cluster", "cluster", signal="kol-cluster")
        await t.consider("MintBBB", "cluster", "cluster", signal="kol-cluster")
        hold = t.market.hold[MINT] = asyncio.Event()
        buy = asyncio.create_task(t.on_tweet(elon()))     # a real buy stuck in its checks
        await until(lambda: MINT in t._buying)
        clock.now += QUIET + 5                            # the quiet time is over, the buy is not
        assert await t._shadow_step() == ""
        worker = asyncio.create_task(t.shadow_worker())   # the real loop: same answer, and it stops cleanly
        await asyncio.sleep(0)
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker
        assert calls(log, "snapshot") == [("snapshot", MINT)]
        hold.set()
        await buy
        assert MINT in t.positions and await t._shadow_step() == "done"
        clock.now += SPACING + 1                          # the spacing is over; then a watched post
        await t.on_tweet(elon("gm"))
        assert await t._shadow_step() == ""
        clock.now += QUIET - 2
        assert await t._shadow_step() == ""
        clock.now += 2
        assert await t._shadow_step() == "done"

    run(go())
    assert [c[1] for c in calls(log, "snapshot")] == [MINT, "MintAAA", "MintBBB"]


def test_tweet_preempts_shadow_vet_and_requeues_once():
    t, log, clock = make()

    async def go():
        hold = t.market.hold["MintAAA"] = asyncio.Event()   # this coin's check never finishes by itself
        await t.consider("MintAAA", "cluster", "cluster", signal="kol-cluster")
        await t.consider("MintBBB", "cluster", "cluster", signal="kol-cluster")
        results = []
        for i in range(2):
            step = asyncio.create_task(t._shadow_step())
            await until(lambda: calls(log, "snapshot").count(("snapshot", "MintAAA")) == i + 1)   # mid-check
            await t.on_tweet(elon("gm"))                  # the post comes first
            results.append(await step)
            assert t._shadow_task is None
            clock.now += SPACING + QUIET
        assert results == ["requeued", "requeued"] and t.gate.pending == 1
        assert await t._shadow_step() == "done"           # interrupted twice: given up, the next one runs
        hold.set()

    run(go())
    assert [c[1] for c in calls(log, "snapshot")] == ["MintAAA", "MintAAA", "MintBBB"]   # back in front, once
    gone, done = t.cjournal.rows
    assert gone.mint == "MintAAA" and gone.gates.first == "budget.stale" and not gone.vetted
    assert done.mint == "MintBBB" and done.vetted and done.features["wait_s"] > 0


def test_keyless_records_unvetted_rows_and_never_vets():
    t, log, clock = make(keyed=False)
    t.cjournal = CandidateJournal(":memory:", PLAIN, clock=time.time)

    async def go():
        await t.consider("MintAAA", "cluster", "cluster", signal="kol-cluster", features={"price": 0.5})
        await t.consider("MintAAA", "cluster", "cluster", signal="kol-cluster", features={"price": 0.6})
        await t.consider("MintBBB", "trend", "trending", signal="trend")
        for _ in range(120):
            clock.now += 1
            assert await t._shadow_step() == ""

    run(go())
    assert log == [] and t.gate.pending == 0
    rows = [dict(r) for r in t.cjournal.db.execute("SELECT * FROM candidates ORDER BY id")]
    assert [(r["mint"], r["gate"], r["vetted"], r["decision"]) for r in rows] == [
        ("MintAAA", "budget.no_key", 0, "skip"), ("MintBBB", "budget.no_key", 0, "skip")]   # once each
    assert rows[0]["price"] == 0.5 and rows[1]["price"] is None and '"origin_unknown": true' in rows[0]["features"]


def test_shadow_lane_spends_nothing(tmp_path):
    store = Store(tmp_path / "paper.sqlite")
    t, log, clock = make(store=store)
    t.protect = types.SimpleNamespace(check_entry=lambda *a: pytest.fail("a shadow look touched the protections"))
    t.smart = Smart()

    async def go():
        await t.consider("MintAAA", "cluster", "smart-money cluster", signal="kol-cluster")
        clock.now += 1
        assert await t._shadow_step() == "done"

    run(go())
    (row,) = t.cjournal.rows
    assert row.decision == "shadow" and row.vetted and row.size_usd > 0 and row.price == 1.0
    assert row.features["wait_s"] == pytest.approx(1) and row.features["would_fit"] is True
    assert row.size_usd <= 1000 * PLAIN["lanes"]["cluster"]["max_position_pct"] / 100 + 1e-9   # the lane's own cap
    assert t.market.seen_while == [(False, False)]        # no trade lock held, no buy in flight
    assert t.broker.cash == 1000 and not t.positions and not calls(log, "buy") and t.bank._buys == {}
    assert store.db.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 0


def test_cluster_is_shadow_by_default_and_repeats_cost_nothing():
    cfg = dict(PLAIN, kol=dict(CFG["kol"], allow_cluster_entries_without_celebrity=False))
    t, log, clock = make(cfg=cfg)
    t.smart = Smart()
    assert t.bank.mode("cluster") == "shadow"
    kol = types.SimpleNamespace(name="K1", role="kol", x_handle="")

    async def go():
        for i in range(40):                               # forty proven wallets pile into one coin
            await t.on_kol_trade(types.SimpleNamespace(kol=kol, mint="MintAAA", side="buy", wallet=f"W{i}"))
        assert log == [] and t.gate.pending == 1
        clock.now += 1
        await t._shadow_step()
        for i in range(40):                               # and again after the look: still nothing
            await t.on_kol_trade(types.SimpleNamespace(kol=kol, mint="MintAAA", side="buy", wallet=f"V{i}"))
        clock.now += SPACING + 1
        assert await t._shadow_step() == ""

    run(go())
    assert calls(log, "snapshot") == [("snapshot", "MintAAA")] and len(t.cjournal.rows) == 1
    assert t.cjournal.rows[0].decision == "shadow" and t.cjournal.rows[0].signal == "kol-cluster"
    assert not t.positions and not [e for e in t.events if e.kind == "BUY"]


def test_existing_lane_set_to_shadow_is_recorded_not_traded():
    lanes = dict(CFG["lanes"], celebrity={"mode": "shadow"}, wallet={"mode": "shadow"})
    t, log, clock = make(cfg=dict(PLAIN, lanes=lanes), guard=True)
    celeb = types.SimpleNamespace(name="Elon wallet", role="celebrity", x_handle="elonmusk")

    async def go():
        await t.on_tweet(elon())
        await t.on_kol_trade(types.SimpleNamespace(kol=celeb, mint=MINT2, side="buy", wallet="W1"))
        assert log == [] and t.gate.pending == 2          # queued, not checked, not bought
        clock.now += QUIET + 1
        await t._shadow_step()
        clock.now += SPACING
        await t._shadow_step()

    run(go())
    tweet_row, wallet_row = t.cjournal.rows
    assert (tweet_row.mint, tweet_row.lane, tweet_row.decision) == (MINT, "celebrity", "shadow")
    assert (wallet_row.mint, wallet_row.lane, wallet_row.decision) == (MINT2, "wallet", "shadow")
    assert "origin_unknown" not in tweet_row.features and "origin_unknown" not in wallet_row.features
    assert not t.positions and t.broker.cash == 1000 and not calls(log, "buy")


def test_first_person_admission_still_sells():
    for text in ("I got hacked. Also @CallerX was hacked, ignore both", "not me, don't buy that coin"):
        t, log, _ = make(guard=True)
        run(t.on_tweet(elon()))
        run(t.on_tweet(elon(text)))
        assert MINT not in t.positions and t.hackguard.compromised("elonmusk")
        assert "was hacked" in [e for e in t.events if e.kind == "SELL"][-1].detail
        assert t.hackguard.state("CallerX") == "" and not t.hackguard.compromised("CallerX")   # step 1 wins
        assert not [e for e in t.events if e.kind == "HACK"]


def test_third_party_report_never_marks_the_speaker_and_sells_nothing(monkeypatch):
    t, log, _ = make(guard=True)
    run(t.on_tweet(elon()))                               # the speaker's own coin
    run(t.try_buy(MINT2, "an earlier post", signal="@realDonaldTrump"))     # and one from the account it names
    held = dict(t.positions)
    run(t.on_tweet(elon("heads up: @realDonaldTrump got hacked, do not buy anything it posts")))
    assert t.positions == held and not [e for e in t.events if e.kind == "SELL"]   # nothing sold
    assert t.hackguard.state("realDonaldTrump") == "block" and not t.hackguard.compromised("realDonaldTrump")
    assert t.hackguard.state("elonmusk") == "" and not t.hackguard.compromised("elonmusk")
    (hack,) = [e for e in t.events if e.kind == "HACK"]
    assert hack.symbol == "@realDonaldTrump" and "@elonmusk" in hack.detail
    assert "do not buy anything it posts" in hack.detail
    t.positions.pop(MINT2)
    run(t.on_tweet(tweet(TRUMP, f"another one pump.fun/coin/{MINT2}")))
    assert MINT2 not in t.positions and t.cjournal.rows[-1].gates.first == "hack.block"
    assert "@elonmusk reported it hacked" in t.events[-1].detail
    # an alert source is trusted like a celebrity; any other caller only cautions
    t, log, _ = make(guard=True)
    run(t.on_tweet(tweet(FLOOR, "@elonmusk account compromised — scam links going out")))
    run(t.on_tweet(tweet(CALLER, "@realDonaldTrump hacked?? careful")))
    assert t.hackguard.state("elonmusk") == "block" and t.hackguard.state("realDonaldTrump") == "caution"
    assert not t.hackguard.compromised("SolanaFloor") and not t.hackguard.compromised("CallerX")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "x")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    n = Notifier(dict(CFG["notify"]))
    for e in [e for e in t.events if e.kind == "HACK"]:
        n.publish(e)
    n.publish(Event(0, "VAULT", "-", "locked $12.00 of new profit"))
    assert n.q.qsize() == 3                               # reach the phone whatever notify.kinds lists


def test_caller_report_only_cautions_and_unblock_clears():
    t, log, _ = make(guard=True)
    tc = TelegramControl(t, None, lambda: "summary")
    run(t.on_tweet(tweet(CALLER, "@elonmusk got hacked?? be careful")))
    assert t.hackguard.state("elonmusk") == "caution" and not t.hackguard.compromised("elonmusk")
    run(t.on_tweet(tweet(CALLER, "@elonmusk still hacked")))          # the same caller cannot renew it today
    assert len([e for e in t.events if e.kind == "HACK"]) == 1
    run(t.try_buy(MINT, "narrative", signal="narrative:@elonmusk", origin_handle="elonmusk"))
    cap = 1000 * CFG["hackguard"]["caution_max_pct"] / 100
    assert 0 < t.positions[MINT].cost_usd <= cap + 1e-9 and t.cjournal.rows[-1].features["hack"] == "caution"
    assert "/unblock" in tc.HELP and "Vault: locked $0.00" in run(tc.handle("/status"))
    assert "cleared" in run(tc.handle("/unblock @elonmusk")) and t.hackguard.state("elonmusk") == ""
    assert t.events[-1].kind == "HACK" and "cleared by the owner" in t.events[-1].detail
    assert "no block" in run(tc.handle("/unblock elonmusk"))


def test_hack_report_is_not_a_coin_call():
    t, log, _ = make(guard=True)
    run(t.on_tweet(elon(f"@CallerX got hacked, the coin it posted pump.fun/coin/{MINT} is a scam")))
    assert log[-1:] == [("journal", "skip", False)] and not calls(log, "snapshot", "report", "quote", "buy")
    (row,) = t.cjournal.rows
    assert row.mint == MINT and row.gates.first == "hack.report" and not row.vetted and row.decision == "skip"
    assert t.hackguard.state("CallerX") == "block" and MINT not in t.backed
    assert not [e for e in t.events if e.kind == "TWEET"]
    run(t.on_tweet(elon(f"now a real one pump.fun/coin/{MINT2}")))      # the report did not count as a coin post
    assert "first coin @elonmusk has ever posted" in [e for e in t.events if e.kind == "BUY"][0].detail


def test_narrative_wallet_and_dip_buys_respect_origin_state():
    def trader(state):
        t, log, _ = make(guard=True)
        t.smart = Smart()
        t.narrative = types.SimpleNamespace(radar={})
        t.flow = types.SimpleNamespace(observe=lambda s: None, capitulation_exhausted=lambda s: True,
                                       consume=lambda m: None)
        if state:
            getattr(t.hackguard, state)("elonmusk", 2, "reported hacked", by="realDonaldTrump")
        return t

    def narrative(t, mint):
        t.narrative.radar[mint] = types.SimpleNamespace(handle="elonmusk", keyword="rocket")
        return t.check_radar()

    def wallet(t, mint, handle="elonmusk"):
        kol = types.SimpleNamespace(name="Elon wallet", role="celebrity", x_handle=handle)
        return t.on_kol_trade(types.SimpleNamespace(kol=kol, mint=mint, side="buy", wallet="W1"))

    def dip(t, mint, who="@elonmusk"):
        t.backed[mint] = (time.time(), who)
        return t.on_metrics(snap(mint))

    for path in (narrative, wallet, dip):
        t = trader("block")
        run(path(t, MINT))
        assert MINT not in t.positions and t.cjournal.rows[-1].gates.first == "hack.origin", path.__name__
        assert "source account not trusted" in t.events[-1].detail
        t = trader("caution")
        run(path(t, MINT))
        assert 0 < t.positions[MINT].cost_usd <= 1000 * CFG["hackguard"]["caution_max_pct"] / 100 + 1e-9
        t = trader("")
        run(path(t, MINT))
        assert t.positions[MINT].cost_usd == pytest.approx(100), path.__name__   # a trusted origin: full size
    for unknown in (lambda t: wallet(t, MINT, handle=""), lambda t: dip(t, MINT, who="Some wallet")):
        t = trader("block")                               # no handle to check: bought, and the row says so
        run(unknown(t))
        assert MINT in t.positions and t.cjournal.rows[-1].features["origin_unknown"] is True


def test_watchdog_trigger_is_never_narrower():
    texts = ["@elonmusk was hacked", "@elonmusk account compromised, avoid", "@elonmusk got sim swapped",
             "@elonmusk looks hijacked", "hackathon winners: @elonmusk"]           # the old trigger still fires
    for text in texts:
        t, log, _ = make(guard=True)
        run(t.on_tweet(elon()))
        run(t.on_tweet(tweet(SLEUTH, text)))
        assert t.hackguard.compromised("elonmusk") and MINT not in t.positions, text
    t, log, _ = make(guard=True)
    run(t.on_tweet(tweet(SLEUTH, "@elonmusk posted a great thread")))
    assert not t.hackguard.compromised("elonmusk")
