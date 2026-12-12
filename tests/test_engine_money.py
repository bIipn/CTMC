"""Engine money path — no network. Order size, quote, vault sweep, day start and start-up wiring."""
import asyncio
import io
import json
import time
import types
from pathlib import Path

import httpx
import pytest
from rich.console import Console

from ctmc import config, constants, runner
from ctmc.bankroll import Bankroll
from ctmc.data.market import Market
from ctmc.execution.broker import PaperBroker
from ctmc.feeds.twitter import Tweet
from ctmc.models import PairSnapshot, Position, Verdict
from ctmc.safety.checker import SafetyChecker
from ctmc.signals.hackguard import HackGuard
from ctmc.storage import Store
from ctmc.strategy import engine
from ctmc.strategy.engine import Trader

ROOT = Path(__file__).parents[1]
CFG = config.load(ROOT / "config.yaml")
PLAIN = dict(CFG, exits=dict(CFG["exits"], est_sell_fee_usd=0))
EX = dict(CFG["execution"], paper_fee_pct=0, network_fee_usd=0)      # exact fills; the cost rule still counts fees
ELON = "44196397"
MINT = "7GCihgDB8fe6KNjn2MYtkzZcRjQy3t9GHdC8uHYmW2hr"                 # public sample coins (tests/fixtures/public_addresses.txt)
MINT2 = "9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin"
OLD = 1_600_000_000_000
FACT_KEYS = {"lp_locked_pct", "lp_depth_usd", "top10_pct", "single_pct", "dev_pct", "insider_pct", "holders", "score"}


def run(coro):
    return asyncio.run(coro)


def snap(price=1.0, token=MINT, liq=2_000_000):
    return PairSnapshot(token, "MEME", "pair", "raydium", price, liq, 5_000_000, 600_000, 50_000,
                        0.0, 0.0, 50, 50, 600, 600, OLD, pools={"raydium": liq})


class FakeMarket:
    def __init__(self, price=1.0):
        self.price, self.calls = price, 0

    async def snapshot(self, mint):
        self.calls += 1
        return snap(self.price, token=mint)

    async def search_ticker(self, ticker, min_liq):
        return None


class QuoteMarket(FakeMarket):
    """A market with a buy-then-sell quote: a cost fraction, or an error to raise."""

    def __init__(self, trip):
        super().__init__()
        self.trip, self.quotes = trip, []

    async def round_trip(self, mint, usd):
        self.quotes.append((mint, usd))
        if isinstance(self.trip, Exception):
            raise self.trip
        return self.trip


class FakeSafety:
    def __init__(self):
        self.last_report = {}

    async def report(self, mint):
        return {"creator": None}

    def evaluate_solana(self, rep, overrides=None):
        return Verdict(True, [])

    async def clusters_check(self, rep):
        return Verdict(True, [])


class BrokenSafety(FakeSafety):
    def __init__(self, where):
        super().__init__()
        self.where = where

    def evaluate_solana(self, rep, overrides=None):
        if self.where == "evaluate":
            raise KeyError("mint")
        return super().evaluate_solana(rep, overrides)

    async def clusters_check(self, rep):
        if self.where == "clusters":
            raise TypeError("holders")
        return await super().clusters_check(rep)


class Conf:
    def describe(self):
        return "2 smart wallets in"


class FakeSmart:
    """Just enough of the smart-money layer to multiply the order size."""

    def __init__(self, mult):
        self.mult = mult

    async def confluence(self, mint):
        return Conf()

    def size_multiplier(self, conf):
        return self.mult

    def entry_warning(self, mint, change_m5):
        return ""

    def consensus(self, mint):
        return Conf()

    def opened(self, mint, conf):
        pass

    def closed(self, mint):
        pass


def trader(market=None, safety=None, cash=1000, cfg=None, **kw):
    return Trader(cfg or PLAIN, PaperBroker(cash, EX), market or FakeMarket(), safety or FakeSafety(), **kw)


def elon_tweet(mint=MINT):
    return Tweet(id=str(time.time_ns()), author_id=ELON, text=f"this is going to be huge pump.fun/coin/{mint}",
                 created_at=time.time())


def status_error(code):
    req = httpx.Request("GET", "https://quote.invalid/swap/v2/order")
    return httpx.HTTPStatusError(str(code), request=req, response=httpx.Response(code, request=req))


def take_profit(t, mint, px=3.0):
    t.last_px[mint] = px
    run(t.close(t.positions[mint], "take profit"))


# ── order size ───────────────────────────────────────────────
def test_order_never_exceeds_cap_with_confluence():
    t = trader()
    t.smart = FakeSmart(3.0)
    run(t.on_tweet(elon_tweet()))
    assert t.positions[MINT].cost_usd == pytest.approx(150)     # $300 wanted; 15% of the $1,000 tradable bankroll
    t = trader(cfg=dict(PLAIN, bankroll=dict(CFG["bankroll"], max_position_usd=120)))
    t.smart = FakeSmart(3.0)
    run(t.on_tweet(elon_tweet()))
    assert t.positions[MINT].cost_usd == pytest.approx(120)     # the dollar dial wins when it is lower


def test_quote_taken_once_at_lane_base_size():
    m = QuoteMarket(0.02)
    t = trader(market=m)
    run(t.on_tweet(elon_tweet()))
    assert m.quotes == [(MINT, 100.0)]                         # the base order (10% of $1,000), not a fixed $50
    p = t.positions[MINT]
    assert p.lane == "celebrity" and p.quoted_trip_pct == pytest.approx(2.0)
    m = QuoteMarket(0.02)
    run(trader(market=m, cash=500).on_tweet(elon_tweet()))
    assert m.quotes == [(MINT, 50.0)]                          # the default bankroll quotes today's $50
    m = QuoteMarket(0.02)
    v = run(trader(market=m).vet(MINT))[0]                      # a caller passing neither new parameter
    assert m.quotes == [(MINT, 50)] and v.trip == pytest.approx(0.02) and v.trip_usd == 50


def test_order_never_exceeds_quoted_size():
    m = QuoteMarket(0.02)
    t = trader(market=m)
    t.smart = FakeSmart(1.4)
    run(t.on_tweet(elon_tweet()))
    assert m.quotes == [(MINT, 100.0)] and t.positions[MINT].cost_usd == pytest.approx(100)   # $140 fits the cap
    t = trader()                                                 # no quote: only the cap applies
    t.smart = FakeSmart(1.4)
    run(t.on_tweet(elon_tweet()))
    assert t.positions[MINT].cost_usd == pytest.approx(140)


def test_fee_floor_raise_stops_at_quote_and_cap():
    # $1.50 a transaction x 4 at a 3% round trip needs $120 to stay under the 8% cost limit
    cfg = dict(PLAIN, execution=dict(CFG["execution"], network_fee_usd=1.5))
    t = trader(market=QuoteMarket(0.03), cfg=cfg)
    run(t.on_tweet(elon_tweet()))
    assert not t.positions and "fees + slippage would eat" in t.events[-1].detail   # quoted at $100: no raise past it
    t = trader(cfg=cfg)                                          # no quote: raised within the $150 cap
    run(t.on_tweet(elon_tweet()))
    assert t.positions[MINT].cost_usd == pytest.approx(120)
    assert "raised to $120" in [e for e in t.events if e.kind == "BUY"][0].detail
    assert t.cost_viable_size(100, 0.03, 1000, ceiling=110)[0] == 0          # the ceiling stops the raise
    assert t.cost_viable_size(100, 0.03, 1000)[0] == pytest.approx(120)      # no ceiling: today's room
    t = trader(cfg=dict(PLAIN, execution=dict(CFG["execution"], network_fee_usd=2.0)))   # needs $160 > the cap
    run(t.on_tweet(elon_tweet()))
    assert not t.positions and "fees + slippage would eat" in t.events[-1].detail


# ── gates ────────────────────────────────────────────────────
def test_quote_429_is_named_not_honeypot():
    t = trader(market=QuoteMarket(status_error(429)))
    v = run(t.vet(MINT))[0]
    assert not v and v.codes == ["trip.rate_limited"] and "rate-limited" in v.reasons[0]
    assert "honeypot" not in v.reasons[0]
    run(t.on_tweet(elon_tweet()))
    assert not t.positions and "quote rate-limited" in t.events[-1].detail and "honeypot" not in t.events[-1].detail
    for err in (status_error(500), RuntimeError("no route")):    # anything else stays a missing sell route
        v = run(trader(market=QuoteMarket(err)).vet(MINT))[0]
        assert not v and v.codes == ["trip.no_route"] and "possible honeypot" in v.reasons[0]


def test_parser_exception_is_a_rejection():
    for where in ("evaluate", "clusters"):
        t = trader(market=QuoteMarket(0.02), safety=BrokenSafety(where))
        v = run(t.vet(MINT))[0]
        assert not v and v.codes == ["safety.parser"] and "fail closed" in v.reasons[0]
        assert v.trip == pytest.approx(0.02)                     # the quote rides on a rejection too
        run(t.on_tweet(elon_tweet()))
        assert not t.positions and "safety parser error" in t.events[-1].detail


def test_first_celebrity_coin_post_is_bought_at_500():
    t = Trader(CFG, PaperBroker(500, EX), QuoteMarket(0.03), FakeSafety())
    t.hackguard = HackGuard(dict(CFG["hackguard"]))
    run(t.on_tweet(elon_tweet()))
    p, buy = t.positions[MINT], [e for e in t.events if e.kind == "BUY"][0]
    assert "first coin @elonmusk has ever posted" in buy.detail and "raised to $16" in buy.detail
    assert p.cost_usd == pytest.approx(16)                       # $12.50 wanted, fee floor $16, caution limit $17.50
    assert p.cost_usd <= 500 * CFG["hackguard"]["caution_max_pct"] / 100
    assert t.bank.viability() == []
    t = Trader(CFG, PaperBroker(500, EX), QuoteMarket(0.03), FakeSafety())
    t.hackguard, t.smart = HackGuard(dict(CFG["hackguard"])), FakeSmart(3.0)
    run(t.on_tweet(elon_tweet()))
    assert t.positions[MINT].cost_usd == pytest.approx(17.5)    # $37.50 wanted: the caution limit holds it


def test_shadow_or_off_lane_never_buys_through_try_buy():
    m = FakeMarket()
    t = trader(market=m)
    for signal in ("kol-cluster", "trend", "", "something odd"):          # discovery and unknown lanes: record only
        run(t.try_buy(MINT, "test", signal=signal))
    assert not t.positions and not t.events and m.calls == 0               # not even checked
    for mode in ("shadow", "off"):
        t = trader(market=m, cfg=dict(PLAIN, lanes=dict(CFG["lanes"], celebrity={"mode": mode})))
        run(t.on_tweet(elon_tweet()))
        run(t.try_buy(MINT, "test", signal="@elonmusk"))
        assert not t.positions and m.calls == 0
    t = trader(market=m)
    run(t.try_buy(MINT, "test", signal="@elonmusk"))
    assert MINT in t.positions and m.calls == 1                             # a live lane still buys
    cluster = dict(CFG["lanes"]["cluster"], mode="live", force_live=True, max_buys_per_day=1)
    t = trader(cfg=dict(PLAIN, lanes=dict(CFG["lanes"], discovery_slots=2, cluster=cluster)))
    run(t.try_buy(MINT, "test", signal="kol-cluster"))                      # paper force_live: the one way in
    run(t.try_buy(MINT2, "test", signal="kol-cluster"))
    assert list(t.positions) == [MINT] and "buys for today" in t.events[-1].detail   # each fill is counted


# ── vault ────────────────────────────────────────────────────
def test_sell_triggers_sweep_and_next_entry_sizes_on_te():
    t = trader()
    run(t.on_tweet(elon_tweet()))
    take_profit(t, MINT)
    locked = t.bank.vault.state()["locked"]
    assert t.closed_pnl > 150 and locked == pytest.approx(t.closed_pnl / 2)    # half of the new profit high
    assert [e.kind for e in t.events][-2:] == ["VAULT", "SELL"]
    assert f"locked ${locked:,.2f} of new profit" in t.events[-2].detail and "vault moved" not in t.events[-2].detail
    banked = t.banked()
    run(t.on_tweet(elon_tweet(MINT2)))
    assert t.positions[MINT2].cost_usd == pytest.approx((banked - locked) * 0.10)   # 10% of what is tradable
    assert t.positions[MINT2].cost_usd < banked * 0.10 - 5                          # the locked money is left out
    t = trader()                                                            # a ladder sale that keeps the position
    run(t.on_tweet(elon_tweet()))
    run(t.on_price(MINT, 2.05))
    assert MINT in t.positions and [e.kind for e in t.events][-2:] == ["VAULT", "SELL"]
    assert t.bank.vault.state()["locked"] == pytest.approx(t.pnl() / 2)    # the held rest counts at cost only
    live = trader(bank=Bankroll(PLAIN, None, live=True))
    run(live.on_tweet(elon_tweet()))
    take_profit(live, MINT)
    note = [e for e in live.events if e.kind == "VAULT"][0].detail
    assert "python -m ctmc vault moved" in note and "--live" in note


def test_sweep_skipped_while_an_open_position_has_no_price():
    t = trader()
    run(t.on_tweet(elon_tweet()))
    t.positions["MintBBB"] = Position("MintBBB", "BBB", 1.0, 50, 50)      # restored after a restart, no price yet
    t.last_snap["MintBBB"] = snap(token="MintBBB")
    take_profit(t, MINT)
    assert t.closed_pnl > 150 and t.bank.vault.state()["locked"] == 0 and "VAULT" not in [e.kind for e in t.events]
    t.last_px["MintBBB"] = 1.0                                              # its price arrives: the next sell sweeps
    run(t.trim(t.positions["MintBBB"], 0.5, "trim"))
    assert t.bank.vault.state()["locked"] == pytest.approx(t.pnl() / 2) and "VAULT" in [e.kind for e in t.events]


def test_trader_without_store_still_buys():
    t = trader()
    assert t.store is None and t.bank is not None and not t.bank.persistent
    run(t.on_tweet(elon_tweet()))
    assert t.positions[MINT].cost_usd == pytest.approx(100)
    take_profit(t, MINT)
    assert t.bank.vault.state()["locked"] > 0                               # the in-memory vault still locks


# ── start-up ─────────────────────────────────────────────────
def test_build_trader_uses_the_store_and_run_refuses_in_memory(tmp_path, monkeypatch):
    store = Store(tmp_path / "paper.sqlite")
    t = runner.build_trader(PLAIN, PaperBroker(1000, EX), FakeMarket(), FakeSafety(), None, store, live=True)
    assert t.store is store and t.bank.vault.store is store and t.bank.persistent and t.bank.live
    runner.require_persistent(t)                                            # a stored vault may run
    with pytest.raises(SystemExit, match="in-memory"):
        runner.require_persistent(trader())
    built = []

    def in_memory(cfg, broker, market, safety, hype, store, live):
        built.append((store, live))
        return Trader(cfg, broker, market, safety, hype)                    # no bank given: the test-only vault

    async def no_ids(*args, **kwargs):
        return []

    async def too_far(*args, **kwargs):
        raise AssertionError("run went past the vault check")

    def offline(request):
        raise AssertionError(f"no network in tests: {request.url}")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runner, "httpx", types.SimpleNamespace(
        Limits=httpx.Limits, AsyncClient=lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(offline))))
    monkeypatch.setattr(runner, "Store", types.SimpleNamespace(for_mode=lambda mode: store))
    monkeypatch.setattr(runner, "resolve_ids", no_ids)
    monkeypatch.setattr(runner, "restore", too_far)                       # nothing may start after it
    monkeypatch.setattr(runner, "build_trader", in_memory)
    with pytest.raises(SystemExit, match="in-memory"):
        run(runner.run(config.load(ROOT / "config.yaml"), False, Console(file=io.StringIO())))
    assert built == [(store, False)]


def test_restart_restores_lane_vault_closed_pnl_and_day_start(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "utc_day", lambda: "2030-01-01")
    store = Store(tmp_path / "paper.sqlite")
    t = runner.build_trader(PLAIN, PaperBroker(1000, EX), QuoteMarket(0.02), FakeSafety(), None, store, live=False)
    t.bank.vault.ensure(store.closed_pnl())
    run(t.on_tweet(elon_tweet()))
    run(t.try_buy(MINT2, "panic flush exhausted", signal="dip:@elonmusk"))
    t._check_daily_limit()                                                  # the day starts here
    take_profit(t, MINT)
    vault = t.bank.vault.state()
    assert vault["locked"] > 0 and t.closed_pnl > 150

    again = Store(tmp_path / "paper.sqlite")
    broker = PaperBroker(again.get("cash"), EX)
    t2 = runner.build_trader(PLAIN, broker, FakeMarket(), FakeSafety(), None, again, live=False)
    run(runner.restore(t2, again, broker, False))
    t2.bank.vault.ensure(again.closed_pnl())
    p = t2.positions[MINT2]
    assert set(t2.positions) == {MINT2} and p.lane == "dip" and p.quoted_trip_pct == pytest.approx(2.0)
    assert t2.closed_pnl == pytest.approx(t.closed_pnl) and t2.bank.vault.state() == vault
    assert t2.day_start_equity == pytest.approx(t.day_start_equity) and t2.equity() - t2.day_start_equity > 150


def test_day_start_resets_at_utc_roll(tmp_path, monkeypatch):
    day = {"now": "2030-01-01"}
    monkeypatch.setattr(engine, "utc_day", lambda: day["now"])
    store = Store(tmp_path / "paper.sqlite")
    t = trader(store=store)
    t._check_daily_limit()
    assert t.day_start_equity == 1000 and store.get("day_start") == {"day": "2030-01-01", "equity": 1000}
    t.broker.cash = 900
    t._check_daily_limit()
    assert t.day_start_equity == 1000 and not t.halted                    # same day: the start stays
    day["now"] = "2030-01-02"
    t._check_daily_limit()
    assert t.day_start_equity == 900 and store.get("day_start") == {"day": "2030-01-02", "equity": 900}
    t.broker.cash = 800                                                    # -11% today (-20% since yesterday)
    t._check_daily_limit()
    assert not t.halted
    t2 = trader(store=store, cash=800)                                     # restart on the same day
    t2._check_daily_limit()
    assert t2.day_start_equity == 900
    t2.broker.cash = 760                                                   # -15.6% today: no new buys
    t2._check_daily_limit()
    assert t2.halted and "daily loss limit hit" in t2.events[-1].detail
    day["now"] = "2030-01-03"
    t2._check_daily_limit()
    assert t2.day_start_equity == 760 and store.get("day_start")["day"] == "2030-01-03"


def test_backed_pruned_after_dip_window():
    t = trader()
    now = time.time()
    t.backed = {"MintOLD": (now - 73 * 3600, "@a"), "MintNEW": (now - 3600, "@b")}
    run(t.on_tweet(elon_tweet()))
    assert set(t.backed) == {"MintNEW", MINT}
    t.backed["MintOLD2"] = (now - 72 * 3600 - 5, "@c")
    t._back("MintCCC", "@d")
    assert set(t.backed) == {"MintNEW", MINT, "MintCCC"}


# ── the real parsers ─────────────────────────────────────────
def load(name):
    return json.loads((ROOT / "tests" / "fixtures" / name).read_text(encoding="utf-8"))


def test_real_parsers_end_to_end():
    quotes = []

    def handler(req):
        host, path, params = req.url.host, req.url.path, req.url.params
        if "rugcheck" in host:
            return httpx.Response(200, json=load("rugcheck_report_mature_WIF.trimmed.json"))
        if "/token-pairs/v1/" in path:
            return httpx.Response(200, json=load("dexs_token_pairs_v1.4rows.json"))
        if path.endswith("/swap/v2/order"):                          # a synthetic quote: 3% lost on the way round
            quotes.append(int(params["amount"]))
            if params["inputMint"] == constants.USDC:
                return httpx.Response(200, json={**dict(req.url.params), "inAmount": req.url.params["amount"], "swapMode":"ExactIn", "outAmount": "1000000"})
            return httpx.Response(200, json={**dict(req.url.params), "inAmount": req.url.params["amount"], "swapMode":"ExactIn", "outAmount": str(int(quotes[-2] * 0.97))})
        raise AssertionError(f"unexpected request {req.url}")

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    m = Market(http=http)
    m.jupiter.interval = 0
    m.birdeye_key = ""
    cfg = dict(PLAIN, universe=dict(CFG["universe"], min_volume_1h_usd=0, max_mcap_to_liquidity=1e9))  # quiet saved hour
    t = Trader(cfg, PaperBroker(500, EX), m, SafetyChecker(CFG["safety"], http=http))
    v, s, _, _ = run(t.vet("COIN"))
    assert s.symbol == "USELESS" and not v and "safety.top10" in v.codes
    assert FACT_KEYS <= set(v.facts) and v.facts["holders"] > 0
    assert v.trip == pytest.approx(0.03) and v.trip_usd == 50 and quotes[0] == 50_000_000
    loose = SafetyChecker(dict(CFG["safety"], max_single_holder_pct=20, max_top10_holders_pct=50), http=http)
    t = Trader(cfg, PaperBroker(500, EX), m, loose)
    v = run(t.vet("COIN"))[0]
    assert v and FACT_KEYS <= set(v.facts) and v.trip == pytest.approx(0.03)  # a pass carries them too
    quotes.clear()
    run(t.try_buy("COIN", "test", signal="@elonmusk"))
    p = t.positions["COIN"]
    assert quotes[0] == 50_000_000 and len(quotes) == 2                     # one quote, at the order size
    assert p.cost_usd == pytest.approx(50) and p.quoted_trip_pct == pytest.approx(3.0) and p.lane == "celebrity"
