import asyncio
import time
import sqlite3

import httpx
import pytest

from ctmc.constants import USDC, WSOL
from ctmc.data.jupiter import Jupiter, parse_quote, review
from ctmc.forward import candidate, init, enter, net, report, settle
from ctmc.models import Position
from ctmc.report import comparison
from ctmc.storage import Store


def test_roundtrip_read_only_and_wrong_token():
    calls = []

    async def get(host, url, params, headers):
        assert url == "https://api.jup.ag/swap/v2/order"
        assert set(params) == {"inputMint", "outputMint", "amount"}
        calls.append(params)
        return httpx.Response(200, request=httpx.Request("GET",url),
                              json=dict(params, inAmount=str(params["amount"]), swapMode="ExactIn",
                                        outAmount="2700" if len(calls)==1 else "39000000"))

    j = Jupiter(get, key="", interval=0)
    assert asyncio.run(j.round_trip(WSOL,40)) == pytest.approx(.025)
    assert calls[1]["amount"] == 2700 and calls[1]["outputMint"] == USDC
    with pytest.raises(ValueError):
        parse_quote({"inputMint":"copycat","outAmount":"10"},WSOL,USDC,20)


def test_exact_mint_and_verification():
    async def get(host,url,**kw):
        return httpx.Response(200, request=httpx.Request("GET",url),
                              json=[{"id":"other","isVerified":True},{"id":"target"}])
    j = Jupiter(get,key="",interval=0)
    assert asyncio.run(j.token("target")) == {"id":"target"}
    with pytest.raises(ValueError):
        asyncio.run(j.token("missing"))
    assert review(dict(isVerified=True,audit={"isSus":False}))
    assert review(dict(isVerified=True,audit={}))
    assert not review(dict(audit=dict(mintAuthorityDisabled=True,freezeAuthorityDisabled=True)))


def test_bad_prices_and_chunking():
    batches = []
    async def get(host,url,params,headers):
        ids = params["ids"].split(",")
        assert len(ids)<=50
        batches.append(ids)
        rows = {k:{"blockId":1000, "usdPrice":2} for k in ids}
        rows["bad"]={"blockId":980,"usdPrice":-1}
        rows["old"]={"blockId":500,"usdPrice":99}
        return httpx.Response(200, request=httpx.Request("GET",url),json=rows)
    j = Jupiter(get,key="",interval=0)
    prices=asyncio.run(j.prices([str(i) for i in range(50)]+["bad","old"]))
    assert len(prices)==50 and len(batches)==2


class Fake:
    async def quote(self, src, dst, amount):
        if src==USDC:
            return 1100
        assert amount==1100
        return 40_000_000

    async def prices(self, mints):
        return {m:2 for m in mints}


def test_first_observation_and_timed_outcome(monkeypatch):
    db=sqlite3.connect(":memory:")
    init(db)
    t=dict(id="test",mcap=1_000_000, liquidity=100_000,holderCount=500,organicScore=80,
           audit=dict(mintAuthorityDisabled=True,freezeAuthorityDisabled=True,topHoldersPercentage=20))
    assert candidate(dict(t,mcap=100_000_000))
    assert asyncio.run(enter(db,Fake(),t,"trending"))
    assert not asyncio.run(enter(db,Fake(),t,"manual"))
    now=time.time()
    asyncio.run(settle(db,Fake()))
    assert report(db)["outcomes"][0]["net"] is None
    monkeypatch.setattr(time,"time",lambda:now+310)
    asyncio.run(settle(db,Fake()))
    asyncio.run(settle(db,Fake()))
    first=report(db)["outcomes"][0]
    assert first["net"]==round(net(40),4)<0 and first["quoted"]==1
    monkeypatch.setattr(time,"time",lambda:now+4100)
    asyncio.run(settle(db,Fake()))
    assert report(db)["outcomes"][1]["stressed_missing"]==1
    assert report(db)["outcomes"][1]["net"]==-40.4
    assert report(db)["outcomes"][1]["observed_net"] is None


def test_closed_trade_preserved_after_rebuy(tmp_path):
    store=Store(tmp_path/"test.sqlite")
    for lane, proceeds in [("manual",120),("trend",90),("trend",130)]:
        p=Position("coin","COIN",1,100,100,lane=lane)
        store.save_position(p)
        p.realized_usd=proceeds
        p.fees_usd=1
        store.close_position(p,"test")
    rows=store.closed()
    assert len(rows)==3 and sum(r["pnl_usd"] for r in rows)==store.closed_pnl()==37
    summary=comparison(rows)
    assert "Your picks | 1 closed" in summary and "Automatic | 2 closed" in summary
    assert "without biggest win $-11.00" in summary


def test_offline_scorecard_escapes_and_keeps_pending():
    from ctmc.scorecard import render
    db = sqlite3.connect(":memory:")
    init(db)
    db.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?,?)",
               ("coin","<bad>",0,100000,50000,0,90,"tracked","trending"))
    db.execute("INSERT INTO entries VALUES(?,?,?,?,?,?)",("coin",100,"100",1,1,39))
    html = render(db)
    assert "&lt;bad&gt;" in html and "<bad>" not in html
    assert "Pending" in html and "Not checked" in html


def test_cross_provider_disagreement_and_suspicious_status():
    from ctmc.data.market import Market
    from test_engine import snap
    class Feed:
        async def snapshot(self, mint):
            return snap(price=1)
        async def token(self, mint):
            return dict(isVerified=True, audit=dict(isSus=True))
        async def prices(self, mints):
            return {"mint":self.price}
    f=Feed()
    f.jupiter=f
    f.price=2
    assert "divergence" in asyncio.run(Market.entry_snapshot(f,"mint")).jupiter_warning
    f.price=1
    assert "suspicious" in asyncio.run(Market.entry_snapshot(f,"mint")).jupiter_warning
