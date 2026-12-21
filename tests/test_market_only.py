"""Regression tests for the paper-only, no-X session. No outside calls."""
import asyncio
import sqlite3
import time

import pytest

from ctmc.bankroll import Bankroll
from ctmc.checkin import message, deliver
from ctmc.config import paper_config
from ctmc.market_only import configure, single_runner
from ctmc.notify import TelegramControl
from ctmc.runner import build_trader
from ctmc.execution.broker import PaperBroker
from ctmc.signals.leader import LeaderGuard
from ctmc.storage import Store
from ctmc.safety.clusters import ClusterAnalyzer
from test_engine import CFG
from test_paper_controls import Quotes, Reports


def test_market_mode():
    cfg = paper_config(configure(CFG))
    assert cfg["mode"] == "paper" and not cfg.kol.enabled and cfg.twitter.source == "off"
    assert cfg["celebrities"] == [] and not cfg.kol.callers_from_registry
    assert cfg.bankroll.max_position_pct == 2 and cfg.bankroll.max_committed_pct == 8
    assert cfg.bankroll.starting_usd == 2000 and CFG.bankroll.starting_usd == 500
    assert set(cfg.leaders)=={"SOL"} and set(cfg.established)=={"WIF","FARTCOIN"}
    for name in ["trend","established"]:
        assert Bankroll(cfg).mode(name) == "live"
        assert Bankroll(cfg,live=True).mode(name) == "shadow"
    with pytest.raises(SystemExit):
        configure(dict(CFG,mode="live"))


@pytest.mark.parametrize("symbol", ["WIF","FARTCOIN"])
def test_established_can_enter_and_exit(tmp_path,symbol):
    cfg = paper_config(configure(CFG))
    mint = cfg.established[symbol]
    class Market(Quotes):
        async def snapshot(self, mint):
            s = await super().snapshot(mint)
            s.symbol = symbol
            s.market_cap = 120_000_000
            s.liquidity_usd = 6_000_000
            s.change_m5 = 3
            s.buys_m5 = 60
            s.volume_m5 = 80_000
            return s

    t = build_trader(cfg,PaperBroker(2000,cfg.execution),Market(),Reports(),None,Store(tmp_path/"paper.sqlite"),False)
    async def test():
        await t.on_price(cfg.leaders["SOL"],60)
        assert not (await t.vet(mint, "trend"))[0]
        await t.try_buy(mint,"watchlist",signal="established")
        assert mint in t.positions
        p = t.positions[mint]
        assert p.lane=="established" and p.cost_usd<=40
        await t.on_price(mint, 0.6*p.entry_price)
        assert mint not in t.positions
        assert t.store.closed()[0]["pnl_usd"] < 0
    asyncio.run(test())


def test_leader_and_runner_lock(tmp_path):
    g=LeaderGuard(dict(required=["SOL"],stale_seconds=90))
    assert g.entries_blocked()
    g.update("SOL",50,time.time()-100)
    assert g.entries_blocked()
    g.update("SOL",50)
    assert not g.entries_blocked()
    with single_runner(tmp_path/"instance.sqlite"):
        with pytest.raises(SystemExit):
            with single_runner(tmp_path/"instance.sqlite"):
                pass


def test_alerts_fail_closed(tmp_path,monkeypatch):
    summary,ok,done=message(tmp_path,time.time(),"Hourly")
    assert not ok and not done and "unavailable" in summary
    monkeypatch.setenv("TELEGRAM_CHAT_ID","21")
    monkeypatch.setenv("TELEGRAM_OWNER_ID","22")
    with pytest.raises(ValueError):
        deliver(summary,None)


def test_unknown_distinct_from_linked():
    class RPC:
        async def call(self,*args):
            return []
    result=asyncio.run(ClusterAnalyzer({},RPC()).analyze([{"owner":"a","pct":4}],None,set()))
    assert result.codes==["clusters.unknown"] and not result


def test_checkin_tracks_mint_even_with_bad_ticker(tmp_path):
    now = time.time()
    with sqlite3.connect(tmp_path / "paper-candidates.sqlite") as db:
        db.execute("CREATE TABLE candidates (ts, lane, mint, symbol, decision, gate, reason)")
        db.executemany("INSERT INTO candidates VALUES (?, 'established', ?, ?, 'skip', ?, '')", [
            (now-10, CFG.leaders["FARTCOIN"], "Fartcoin ", "market.momentum"),
            (now-1, "wrong", "FARTCOIN", "market.price"),
        ])
    summary, _, _ = message(tmp_path, now, "Hourly")
    assert "CTMC Desk · Paper" in summary and "No real orders" in summary
