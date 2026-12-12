import asyncio
import time
from types import SimpleNamespace
import pytest

from test_engine import CFG, MINT, FakeMarket, FakeSafety, snap, run, elon_tweet
from ctmc.config import paper_config
from ctmc.execution.broker import PaperBroker, TradeError
from ctmc.notify import TelegramControl
from ctmc.research import Research
from ctmc.runner import build_trader, _run
from ctmc.storage import Store
from ctmc.protections import Protections
from ctmc.compare import replay
from ctmc.safety.clusters import ClusterAnalyzer
from ctmc.safety.checker import SafetyChecker


class Quotes(FakeMarket):
    async def round_trip(self, mint, usd):
        return .025

    async def snapshot(self, mint):
        s = snap(token=mint)
        s.market_cap = 900000
        return s


class Reports(FakeSafety):
    async def report(self, mint):
        return {"mint": mint}


def setup_bot(tmp_path, start=2000):
    cfg = paper_config(CFG)
    cfg["leader_guard"]["enabled"] = False
    store = Store(tmp_path / "paper.sqlite")
    t = build_trader(cfg, PaperBroker(start, cfg["execution"]), Quotes(), Reports(), None, store, False)
    t.protect = Protections(dict(cfg["protections"], halt_file=str(tmp_path/"HALT")), store)
    t.research = Research(store)
    return t, TelegramControl(t, t.protect, None)


def test_paste_check_partial_exit_and_pause(tmp_path):
    t, c = setup_bot(tmp_path)
    assert "CHECK ONLY" in run(c.handle("/check "+MINT)) and not t.positions
    response = run(c.handle(MINT))
    assert MINT in t.positions, response
    p = t.positions[MINT]
    assert 0 < p.cost_usd <= 40 and p.lane == "manual"
    assert "Already held" in run(c.handle("/buy "+MINT))
    assert "manual" in run(c.handle("/why "+MINT))
    before = p.qty
    run(c.handle("/pause"))
    run(c.handle("/sell "+MINT+" 50"))
    assert p.qty == pytest.approx(before / 2)
    run(c.handle("/sell "+MINT))
    assert not t.positions


def test_small_account_cost_skip(tmp_path):
    t, c = setup_bot(tmp_path, 500)
    assert "fees" in run(c.handle(MINT))
    assert not t.positions and t.broker.cash == 500


def test_same_mint_and_concurrent_entries(tmp_path):
    t, c = setup_bot(tmp_path)

    async def work():
        await asyncio.gather(c.handle(MINT), t.try_buy(MINT, "signal", signal="@one"),
                             *(t.try_buy(str(i), "signal", signal=f"@{i}") for i in range(9)))

    run(work())
    assert MINT in t.positions and len(t.positions) == 4
    assert sum(p.cost_usd for p in t.positions.values()) <= 160
    assert "unique" in run(c.handle("/sell MEME"))
    assert len(t.positions) == 4
    run(c.handle("/sellall"))
    assert t.protect.halted() and not t.positions


def test_replay_and_private_chat(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "44")
    monkeypatch.setenv("TELEGRAM_OWNER_ID", "44")
    t, c = setup_bot(tmp_path)
    msg = {"message_id": 9, "chat": {"id":44,"type":"private"}, "from":{"id":44},
           "text":MINT, "date":time.time()}
    for extra in [{"forward_origin":{}},{"from":{"id":5}},{"date":0},{"edit_date":1},
                  {"chat":{"type":"group","id":44}}]:
        assert not c.accept({"message":dict(msg, **extra)})
    assert c.accept({"message":msg})
    assert not TelegramControl(t, t.protect, None).accept({"message":msg})


def test_durable_halt_and_exit_failure(tmp_path):
    t, c = setup_bot(tmp_path)
    run(c.handle(MINT))
    t.last_snap[MINT].liquidity_usd = 0
    assert "unconfirmed" in run(c.handle("/sell "+MINT))
    assert MINT in t.positions
    t.broker.cash = 0
    t._check_daily_limit()
    assert t.halted


def test_unknown_funding_is_never_cached():
    class RPC:
        async def call(self, *args):
            raise RuntimeError()
    a = ClusterAnalyzer(CFG["clusters"], RPC())
    assert not run(a.analyze([{"owner":"wallet","pct":3}], None, set()))
    assert "wallet" not in a._funder_cache


def test_strict_lock_unknown():
    checker = SafetyChecker(paper_config(CFG)["safety"])
    v = checker.evaluate_solana({"markets":[{"lp":{"lpLockedPct":100}}]})
    assert not v and "safety.no_market" in v.codes


def test_exchange_and_social_research(tmp_path):
    t, c = setup_bot(tmp_path)
    post = elon_tweet("Binance listing rumored "+MINT)
    run(t.on_tweet(post))
    assert not t.positions and t.research.pulse(MINT,time.time())["posts"] == 1
    assert t.research.social(post, [MINT], True) == "exchange post"
    for cap in [500000, 120000000, 125000000]:
        t.research.mark(MINT, cap, 50000)
    assert t.store.db.execute("SELECT count(*) FROM milestones").fetchone()[0] == 7


def test_replay_costs_and_rug():
    row = dict(mint=MINT,ts=100,trip_usd=40,trip_pct=2,m_24h=5,t_dead=30,gappy=0,suspect=0)
    assert replay([row],paper_config(CFG),500)["cost_skips"] == 1
    outcome = replay([row],paper_config(CFG),2000)
    assert outcome["deaths"] == 1 and outcome["end"] < 2000


def test_no_live_wallet():
    with pytest.raises(SystemExit, match="Paper-only"):
        run(_run(CFG, True, None, None))


def test_realistic_recovery(tmp_path):
    t, c = setup_bot(tmp_path)
    run(c.handle(MINT))
    p = t.positions[MINT]
    run(t.on_price(MINT, 2.1*p.entry_price))
    assert p.initial_taken
    assert p.realized_usd-p.fees_usd == pytest.approx(p.cost_usd)


def test_transaction_recovery_quarantines_unresolved(tmp_path):
    from ctmc.execution.broker import JupiterBroker
    broker = object.__new__(JupiterBroker)
    broker.store = Store(tmp_path / "offline.sqlite")
    broker.store.fill(MINT, "", "buy", 0, 0, 0, signature="offline", status="pending")
    state = {"value": [None]}

    async def rpc(*args):
        return state

    broker._rpc = rpc
    with pytest.raises(TradeError):
        run(broker.reconcile())
    state["value"] = [{"confirmationStatus": "confirmed", "err": None}]
    with pytest.raises(TradeError):
        run(broker.reconcile())
    state["value"][0]["err"] = "simulation"
    run(broker.reconcile())
    assert broker.store.db.execute("SELECT status FROM fills").fetchone()[0] == "failed"


def test_broadcast_interruption_records_intent(monkeypatch, tmp_path):
    import sys
    from ctmc.execution.broker import JupiterBroker
    broker = object.__new__(JupiterBroker)
    broker.store = Store(tmp_path/"offline.sqlite")
    broker._sign = lambda _: "AA=="
    tx = SimpleNamespace(from_bytes=lambda _: SimpleNamespace(signatures=["test-signature"]))
    monkeypatch.setitem(sys.modules, "solders.transaction", SimpleNamespace(VersionedTransaction=tx))

    async def broadcast(_):
        assert broker.store.db.execute("SELECT status FROM fills").fetchone()[0] == "pending"
        raise TimeoutError()

    broker._broadcast = broadcast
    with pytest.raises(TimeoutError):
        run(broker.send_and_confirm({}, "buy", MINT))
    assert broker.store.db.execute("SELECT status FROM fills").fetchone()[0] == "unresolved"


def test_missing_or_stale_quote_and_api_failure(tmp_path):
    t, c = setup_bot(tmp_path)
    async def invalid(*args):
        return float("nan")
    t.market.round_trip = invalid
    run(c.handle(MINT))
    assert not t.positions
    async def stale(mint):
        s = snap()
        s.market_cap = 1000000
        s.ts -= 90
        return s
    t.market = Quotes()
    t.market.snapshot = stale
    run(c.handle(MINT))
    assert not t.positions
    async def fail(*args):
        raise TimeoutError
    t.market.snapshot = fail
    run(c.handle(MINT))
    assert not t.positions


def test_exit_not_blocked_by_entry_lock(tmp_path):
    t, c = setup_bot(tmp_path)
    run(c.handle(MINT))
    async def work():
        async with t.lock:
            await asyncio.wait_for(c.handle("/sell "+MINT), timeout=1)
    run(work())
    assert not t.positions


def test_tight_aggregate_ceiling(tmp_path):
    t, c = setup_bot(tmp_path)
    t.cfg["bankroll"]["max_committed_pct"] = 2
    run(c.handle(MINT))
    run(t.try_buy("second", "another signal", signal="@one"))
    assert list(t.positions) == [MINT]
