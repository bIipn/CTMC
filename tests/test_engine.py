"""Scenario tests — no network. Everything external is faked."""
import asyncio
import time
from pathlib import Path

import pytest

from ctmc import config
from ctmc.data.market import aggregate_pairs
from ctmc.execution.broker import PaperBroker, max_size_for_impact
from ctmc.feeds.twitter import CelebrityFilter, Tweet, extract_coins
from ctmc.models import PairSnapshot, Position, Verdict
from ctmc.safety.checker import SafetyChecker
from ctmc.safety.clusters import ClusterAnalyzer
from ctmc.signals.hype import HypeChecker
from ctmc.strategy.engine import Trader
from ctmc.strategy.ladder import ladder_sells

from uuid import uuid4

CFG = config.load(Path(__file__).parents[1] / "config.yaml")
ELON = "44196397"
MINT = "7GCihgDB8fe6KNjn2MYtkzZcRjQy3t9GHdC8uHYmW2hr"
OLD = 1_600_000_000_000
SOL = CFG["leaders"]["SOL"]


def run(coro):
    return asyncio.run(coro)


def snap(price=1.0, *, liq=2_000_000, vol_h1=600_000, vol_m5=50_000, buys=50, sells=50, h1=0.0, m5=0.0, token=MINT):
    return PairSnapshot(token, "MEME", "pair", "raydium", price, liq, 5_000_000, vol_h1, vol_m5,
                        m5, h1, buys, sells, 600, 600, OLD, pools={"raydium": liq * 0.7, "meteora": liq * 0.3})


class FakeMarket:
    def __init__(self, s=None, tickers=None):
        self.s = s or snap()
        self.tickers = tickers or {}

    async def snapshot(self, mint):
        return self.s

    async def search_ticker(self, ticker, min_liq):
        return self.tickers.get(ticker)


class FakeSafety:
    def __init__(self, ok=True, delay=0.0):
        self.ok, self.delay = ok, delay
        self.last_report = {}

    async def report(self, mint):
        await asyncio.sleep(self.delay)
        return {"creator": None}

    def evaluate_solana(self, rep, overrides=None):
        self.overrides = overrides
        return Verdict(self.ok, [] if self.ok else ["mint authority NOT revoked"])

    async def clusters_check(self, rep):
        return Verdict(True, [])


def trader(market=None, safety=None, cash=1000, fees=False):
    """fees=False keeps the ladder math exact; fee behaviour has its own tests."""
    ex = dict(CFG["execution"], paper_fee_pct=0, network_fee_usd=CFG["execution"]["network_fee_usd"] if fees else 0)
    cfg = CFG if fees else dict(CFG, exits=dict(CFG["exits"], est_sell_fee_usd=0))
    return Trader(cfg, PaperBroker(cash, ex), market or FakeMarket(), safety or FakeSafety())


def elon_tweet(text=f"this is going to be huge pump.fun/coin/{MINT}", **kw):
    return Tweet(id=uuid4().hex, author_id=ELON, text=text, created_at=time.time(), **kw)


# ── tweet parsing & who counts ────────────────────────────────
def test_extracts_addresses_from_links_and_text_and_tickers():
    c = extract_coins(f"gm $DOGE and $SOL https://dexscreener.com/solana/{MINT} also {MINT}")
    assert c.mints == [MINT]
    assert c.tickers == ["DOGE"]                       # SOL is never a target
    assert not extract_coins("just a normal tweet about rockets")


def test_only_real_celebrity_ids_fresh_original_posts():
    f = CelebrityFilter(CFG["celebrities"], CFG["twitter"])
    assert f.accept(elon_tweet())[0]
    impostor = Tweet(id="1", author_id="999", text="x", created_at=time.time())
    assert not f.accept(impostor)[0]                   # a fake @elonmusk has a different ID
    assert not f.accept(elon_tweet(is_reply=True))[0]
    stale = Tweet(id="2", author_id=ELON, text="x", created_at=time.time() - 300)
    assert not f.accept(stale)[0]


# ── entries ──────────────────────────────────────────────────
def test_celebrity_tweet_buys_instantly():
    t = trader()
    run(t.on_tweet(elon_tweet()))
    assert MINT in t.positions
    buy = [e for e in t.events if e.kind == "BUY"][0]
    assert "@elonmusk tweeted it" in buy.detail and "after the tweet" in buy.detail
    assert t.positions[MINT].cost_usd == pytest.approx(100)


def test_unknown_author_never_buys():
    t = trader()
    run(t.on_tweet(Tweet(id="1", author_id="123", text=MINT, created_at=time.time())))
    assert not t.positions and not t.events


def test_same_tweet_is_only_traded_once():
    t = trader()
    tw = elon_tweet()
    run(t.on_tweet(tw))
    run(t.on_tweet(tw))
    assert len([e for e in t.events if e.kind == "BUY"]) == 1


def test_failed_safety_blocks_buy():
    t = trader(safety=FakeSafety(ok=False))
    run(t.on_tweet(elon_tweet()))
    assert not t.positions
    assert "mint authority" in t.events[-1].detail


def test_slow_checks_mean_no_trade():
    t = trader(safety=FakeSafety(delay=CFG["checks"]["timeout_seconds"] + 1))
    t.cfg = dict(CFG, checks={"timeout_seconds": 0.05})
    run(t.on_tweet(elon_tweet()))
    assert not t.positions and "took over" in t.events[-1].detail


def test_ticker_without_address_needs_one_dominant_coin():
    t = trader(market=FakeMarket(tickers={}))
    run(t.on_tweet(elon_tweet("buy $FROG")))
    assert not t.positions and "ambiguous" in t.events[-1].detail
    t2 = trader(market=FakeMarket(tickers={"FROG": snap()}))
    run(t2.on_tweet(elon_tweet("buy $FROG")))
    assert MINT in t2.positions


def test_buy_shrinks_to_fit_price_impact_cap():
    t = trader(market=FakeMarket(snap(liq=4000)), cash=100_000)
    t.cfg = dict(CFG, universe=dict(CFG["universe"], min_liquidity_usd=0, min_volume_1h_usd=0))
    run(t.on_tweet(elon_tweet()))
    cap = max_size_for_impact(4000, CFG["execution"]["max_price_impact_pct"])
    assert t.positions[MINT].cost_usd == pytest.approx(cap)
    assert "impact 3.00%" in [e for e in t.events if e.kind == "BUY"][0].detail


# ── exit ladder ──────────────────────────────────────────────
def walk(prices):
    t = trader(market=FakeMarket(snap(liq=1e12)))   # bottomless pool: no price impact, exact math
    run(t.on_tweet(elon_tweet()))
    for px in prices:
        run(t.on_price(MINT, px))
    return t


def test_ladder_2x_then_halves_at_10_30_50_100_and_beyond():
    t = walk([2.001])
    p = t.positions[MINT]
    assert p.initial_taken and p.qty == pytest.approx(50, rel=1e-3)    # stake back, 50 free tokens left
    assert t.broker.cash == pytest.approx(1000, rel=1e-6)
    for px, left in [(10.01, 25), (30.01, 12.5), (50.01, 6.25), (100.01, 3.125), (200.01, 1.5625)]:
        run(t.on_price(MINT, px))
        assert t.positions[MINT].qty == pytest.approx(left, rel=1e-3), px
    assert t.positions[MINT].ladder_hits == [10, 30, 50, 100, 200]


def test_gap_straight_to_35x_hits_every_rung_passed():
    p = Position(MINT, "MEME", 1.0, 100, 100)
    sells = ladder_sells(p, 35.0, CFG["exits"])
    assert [s.initial for s in sells] == [True, False, False]
    assert [s.rung for s in sells] == [None, 10, 30]


def test_halving_ends_with_nothing_left():
    t = walk([2.001])
    px = 10
    while MINT in t.positions:
        run(t.on_price(MINT, px))
        px *= 2
    assert px / 2 < 2000                              # closed at the first tick past 1000x
    assert "final exit" in [e for e in t.events if e.kind == "SELL"][-2].detail


# ── exits on flow / risk ─────────────────────────────────────
def test_volume_death_sells_everything():
    t = walk([2.001, 3.0])
    dead = snap(3.0, vol_m5=1_000)
    for _ in range(CFG["exits"]["volume_death_checks"]):
        run(t.on_metrics(dead))
    assert MINT not in t.positions and "volume died" in t.events[-1].detail


def test_buys_dry_up_and_heavy_sells_exit():
    t = walk([1.4])
    run(t.on_metrics(snap(1.4, buys=10, sells=60, vol_m5=120_000)))
    assert MINT not in t.positions and "heavy sells" in t.events[-1].detail


def test_leader_crash_front_runs_exit():
    t = trader()
    run(t.on_price(SOL, 200))
    run(t.on_tweet(elon_tweet()))
    run(t.on_price(SOL, 190))           # SOL -5% inside the window
    assert MINT not in t.positions and "leader SOL" in t.events[-1].detail


def test_hard_stop_before_2x():
    t = walk([0.69])
    assert MINT not in t.positions and "hard stop" in t.events[-1].detail


def test_crash_backstop_on_runner_only():
    t = walk([2.001, 4.0, 2.5])           # -37.5% from peak: runner keeps riding
    assert MINT in t.positions
    run(t.on_price(MINT, 1.9))          # -52.5%: backstop
    assert MINT not in t.positions


# ── data & safety pieces ─────────────────────────────────────
def test_pools_summed_across_every_dex():
    def pair(dex, liq, vol):
        return {"chainId": "solana", "dexId": dex, "priceUsd": "1", "liquidity": {"usd": liq},
                "volume": {"h1": vol, "m5": vol / 12, "h24": vol * 24},
                "txns": {"m5": {"buys": 5, "sells": 3}}, "baseToken": {"address": MINT, "symbol": "MEME"}}
    s = aggregate_pairs([pair("raydium", 300_000, 60_000), pair("meteora", 100_000, 40_000),
                         pair("orca", 50_000, 10_000)])
    assert s.liquidity_usd == 450_000 and s.volume_h1 == 110_000
    assert s.buys_m5 == 15 and set(s.pools) == {"raydium", "meteora", "orca"}
    assert s.dex == "raydium"


class FakeRpc:
    """wallet -> funder, via one fake signature + transaction each."""

    def __init__(self, funders):
        self.f = funders

    async def call(self, method, params):
        w = params[0]
        if method == "getSignaturesForAddress":
            return [{"signature": f"sig-{w}"}]
        w = params[0][4:]
        return {"transaction": {"message": {"instructions": [
            {"parsed": {"type": "transfer", "info": {"source": self.f.get(w, "lonely"), "destination": w}}}]}}}


def test_bubble_map_catches_same_funder_and_dev_links():
    holders = [{"owner": f"w{i}", "pct": 5} for i in range(4)] + [{"owner": "solo", "pct": 3}]
    rpc = FakeRpc({"w0": "BOSS", "w1": "BOSS", "w2": "BOSS", "w3": "DEV"})
    v = run(ClusterAnalyzer(CFG["clusters"], rpc).analyze(holders, creator="DEV", pools=set()))
    assert not v.ok
    text = " ".join(v.reasons)
    assert "bubble holds 15.0%" in text and "dev-linked wallets hold 5.0%" not in text  # 5% == limit
    exchange_funded = {f"w{i}": "5tzFkiKscXHK5ZXCGbXZxdw7gTjjD1mBwuoFbhUvuAi9" for i in range(4)}
    assert run(ClusterAnalyzer(CFG["clusters"], FakeRpc(exchange_funded)).analyze(holders, None, set())).ok


def test_rugcheck_rules():
    sc = SafetyChecker(CFG["safety"])
    bad = {"mintAuthority": "Dev111", "freezeAuthority": None, "score_normalised": 10,
           "markets": [{"pubkey": "POOL", "lp": {"lpLockedPct": 40}}],
           "topHolders": [{"owner": "POOL", "pct": 40}, {"owner": "w1", "pct": 9, "insider": True},
                          {"owner": "w2", "pct": 9, "insider": True}]}
    text = " ".join(sc.evaluate_solana(bad).reasons)
    for needle in ("mint authority", "LP locked", "single wallet", "bundled"):
        assert needle in text
    good = {"mintAuthority": None, "freezeAuthority": None, "score_normalised": 5, "totalHolders": 5000,
            "markets": [{"pubkey": "POOL", "lp": {"lpLockedPct": 100}}],     # (no holder count = fail closed)
            "topHolders": [{"owner": "POOL", "pct": 40}] + [{"owner": f"w{i}", "pct": 2} for i in range(10)]}
    assert sc.evaluate_solana(good).ok


def test_hype_rules():
    h = HypeChecker(CFG["hype"])
    assert not h.evaluate({"hype_score": 90, "organic": False, "credible_accounts": ["@a", "@b"]})
    assert h.evaluate({"hype_score": 80, "organic": True, "credible_accounts": ["@a", "@b"]})


# ── deeper Solana safety ─────────────────────────────────────
def _clean_report(**over):
    rep = {"mintAuthority": None, "freezeAuthority": None, "score_normalised": 5, "totalHolders": 5000,
           "markets": [{"pubkey": "POOL", "lp": {"lpLockedPct": 100}}],
           "topHolders": [{"owner": "POOL", "pct": 40}] + [{"owner": f"w{i}", "pct": 2} for i in range(10)]}
    rep.update(over)
    return rep


@pytest.mark.parametrize("over, needle", [
    ({"transferFee": {"pct": 5}}, "transfer fee"),
    ({"token_extensions": {"permanentDelegate": {"delegate": "X"}}}, "permanent delegate"),
    ({"token_extensions": {"transferHook": {"programId": "Y"}}}, "transfer hook"),
    ({"creator": "DEV", "topHolders": [{"owner": "DEV", "pct": 7}]}, "dev wallet still holds 7.0%"),
    ({"creatorTokens": [{"mint": str(i)} for i in range(25)]}, "serial launcher"),
    ({"totalHolders": 40}, "only 40 holders"),
])
def test_solana_traps_are_rejected(over, needle):
    v = SafetyChecker(CFG["safety"]).evaluate_solana(_clean_report(**over))
    assert not v.ok and needle in " ".join(v.reasons)


def test_clean_token_passes_and_mutable_metadata_is_only_a_note():
    v = SafetyChecker(CFG["safety"]).evaluate_solana(_clean_report(tokenMeta={"mutable": True}))
    assert v.ok and "mutable" in v.reasons[0]


def test_labelled_pools_excluded_but_random_addresses_still_counted():
    # an ordinary wallet whose address happens to contain "lp" / "pump" must still be counted
    holders = [{"owner": "Ab3lpQ9pumpZ", "pct": 12}, {"owner": "LOCKERADDR", "pct": 50}]
    rep = _clean_report(topHolders=holders, knownAccounts={"LOCKERADDR": {"name": "Streamflow", "type": "LOCKER"}})
    v = SafetyChecker(CFG["safety"]).evaluate_solana(rep)
    assert not v.ok and "single wallet holds 12.0%" in " ".join(v.reasons)
    assert "50.0%" not in " ".join(v.reasons)


def test_market_cap_far_above_liquidity_is_rejected():
    s = snap(liq=100_000)
    s.market_cap = 10_000_000          # 100x its liquidity
    v = trader().passes_universe(s)
    assert not v.ok and "100x its liquidity" in " ".join(v.reasons)


# ── post-buy rug watch ───────────────────────────────────────
from ctmc.safety.rugwatch import RugWatch, liquidity_removed  # noqa: E402


def test_liquidity_math_separates_price_moves_from_lp_pulls():
    # price quarters, liquidity halves -> exactly what a constant-product pool does: nothing removed
    assert liquidity_removed((1_000_000, 1.0), (500_000, 0.25)) == pytest.approx(0)
    # price flat, liquidity -70% -> 70% removed
    assert liquidity_removed((1_000_000, 1.0), (300_000, 1.0)) == pytest.approx(0.7)


def _watch(alerts):
    async def on_alert(mint, why):
        alerts.append(why)
    return RugWatch(CFG["rugwatch"], on_alert)


def test_lp_pull_fires_but_a_plain_crash_does_not():
    alerts = []
    w = _watch(alerts)

    async def go():
        await w.start(MINT, None)
        await w.on_metrics(snap(1.0, liq=1_000_000))
        await w.on_metrics(snap(0.25, liq=500_000))      # crash, LP intact
        assert not alerts
        await w.on_metrics(snap(0.25, liq=100_000))      # LP yanked
    run(go())
    assert alerts and "liquidity pulled" in alerts[0]


def _report():
    return {"creator": "DEV", "token": {"supply": 1_000_000_000 * 10**6, "decimals": 6},
            "topHolders": [{"owner": f"whale{i}", "address": f"acct{i}", "pct": 3, "uiAmount": 30_000_000}
                           for i in range(3)]}


def test_dev_selling_fires_instantly():
    alerts = []
    w = _watch(alerts)

    async def fake_accounts(owner, mint):
        return {"devacct": 50_000_000.0}                  # dev holds 5% of supply
    w._token_accounts = fake_accounts

    async def go():
        await w.start(MINT, _report())
        await w.on_balance("devacct", 49_000_000)         # 2% of the bag: below trigger
        assert not alerts
        await w.on_balance("devacct", 40_000_000)         # 20% of the bag
    run(go())
    assert alerts and "DEV IS SELLING" in alerts[0]


def test_whales_dumping_fires():
    alerts = []
    w = _watch(alerts)

    async def no_dev(owner, mint):
        return {}
    w._token_accounts = no_dev

    async def go():
        await w.start(MINT, _report())
        for i in range(3):                                # each sells 60% of 3% of supply = 5.4% total
            await w.on_balance(f"acct{i}", 12_000_000)
    run(go())
    assert alerts and "3 top holders sold 5.4% of supply" in alerts[0]


def test_websocket_messages_drive_balance_updates():
    alerts = []
    w = _watch(alerts)

    async def fake_accounts(owner, mint):
        return {"devacct": 50_000_000.0}
    w._token_accounts = fake_accounts

    async def go():
        await w.start(MINT, _report())
        w._req[7] = "devacct"
        await w.handle_message({"jsonrpc": "2.0", "id": 7, "result": 4242})          # subscribed
        await w.handle_message({"method": "accountNotification", "params": {
            "subscription": 4242, "result": {"value": {"lamports": 0, "data": ["", "base64"]}}}})  # account closed
    run(go())
    assert alerts and "DEV IS SELLING" in alerts[0] and "100%" in alerts[0]


def test_rug_alert_dumps_the_position():
    t = trader()
    run(t.on_tweet(elon_tweet()))
    run(t.on_rug_alert(MINT, "liquidity pulled: 80% removed in 3s"))
    assert MINT not in t.positions and "RUG ALERT" in t.events[-1].detail


# ── smart money: KOL registry, scoring, tracking, decoding ───
from ctmc.feeds.pumpportal import NewToken, parse_message  # noqa: E402
from ctmc.kol.importer import parse_kol_page, parse_kol_slugs  # noqa: E402
from ctmc.kol.registry import Kol, KolStats, Registry, parse_duration, parse_money  # noqa: E402
from ctmc.kol.scorer import score_history  # noqa: E402
from ctmc.kol.signals import SmartMoney  # noqa: E402
from ctmc.kol.tracker import KolTrade, KolTracker, parse_wallet_trades  # noqa: E402
from ctmc.signals.narrative import Narrative  # noqa: E402

KR = CFG["kol"]
FIXTURES = Path(__file__).parent / "fixtures"


def kol(name, wr=65, pnl=80_000, hold=1800, trades=300, role="kol", wallet=None):
    return Kol(name, [wallet or f"W{name}"], role=role,
               stats=KolStats(win_rate=wr, pnl_30d_usd=pnl, median_hold_s=hold, trades_7d=trades, closed_trades=120))


def test_parsers_for_money_and_durations():
    assert parse_money("+$72.3K") == 72_300 and parse_money("$-4,587") == -4587 and parse_money("$1.4M") == 1_400_000
    assert parse_duration("16 s") == 16 and parse_duration("12 min") == 720 and parse_duration("4.2 h") == 15_120


def test_kol_tiers_reward_results_and_followability_not_fame():
    swing = kol("Swing", wr=68, pnl=150_000, hold=2 * 3600)
    scalper = kol("Scalper", wr=72, pnl=380_000, hold=16, trades=21_000)      # great trader, 16 s holds
    famous_loser = kol("Famous", wr=39, pnl=-57_000, hold=4 * 3600)           # big name, losing money
    celeb = kol("Celeb", wr=0, pnl=0, hold=0, role="celebrity")
    assert swing.tier(KR) == "A" and swing.weight(KR) > 0.5
    assert scalper.tier(KR) == "unfollowable" and scalper.weight(KR) == 0
    assert famous_loser.tier(KR) == "no edge" and famous_loser.weight(KR) == 0
    assert celeb.tier(KR) == "CELEB" and celeb.weight(KR) == 1.0


def test_importer_reads_wallet_and_stats_from_kol_page():
    k = parse_kol_page((FIXTURES / "kolexplorer_kol.html").read_text(), "testkol")
    assert k.wallets == ["TestWa11etAddress99999999999999999999999999"] and k.x_handle == "testkol"
    assert k.stats.win_rate == 67.0 and k.stats.median_hold_s == 16 and k.stats.trades_7d == 21630
    assert k.stats.pnl_30d_usd == 381_176 and k.stats.median_entry_mcap_usd == 8_500
    assert k.tier(KR) == "unfollowable"
    assert parse_kol_slugs('<a href="https://kolexplorer.com/kol/abc">x</a> kolexplorer.com/kol/d-e') == ["abc", "d-e"]


def test_registry_roundtrip_and_merge(tmp_path):
    reg = Registry(tmp_path / "kols.json")
    reg.add(kol("Swing", wallet="W1"))
    reg.add(Kol("swing", ["W2"], x_handle="swingx"))         # same KOL, second wallet
    reg.save()
    again = Registry(tmp_path / "kols.json").load()
    k = again.kols["swing"]
    assert k.wallets == ["W1", "W2"] and k.x_handle == "swingx" and again.by_wallet["W2"] is k


def _helius_swap(ts, wallet, mint, tokens, sol):
    """tokens > 0 = bought with `sol` SOL; tokens < 0 = sold for `sol` SOL."""
    pool = "POOLACCOUNT"
    if tokens > 0:
        return {"timestamp": ts, "tokenTransfers": [{"mint": mint, "tokenAmount": tokens, "fromUserAccount": pool, "toUserAccount": wallet}],
                "nativeTransfers": [{"amount": sol * 1e9, "fromUserAccount": wallet, "toUserAccount": pool}]}
    return {"timestamp": ts, "tokenTransfers": [{"mint": mint, "tokenAmount": -tokens, "fromUserAccount": wallet, "toUserAccount": pool}],
            "nativeTransfers": [{"amount": sol * 1e9, "fromUserAccount": pool, "toUserAccount": wallet}]}


def test_onchain_scoring_win_rate_hold_and_flips():
    W, now = "ME", 1_800_000_000
    txs = [
        _helius_swap(now, W, "A", 1000, 1.0), _helius_swap(now + 3600, W, "A", -1000, 3.0),      # +2 SOL, 1h hold
        _helius_swap(now, W, "B", 500, 2.0), _helius_swap(now + 30, W, "B", -500, 1.0),          # -1 SOL, 30s flip
        _helius_swap(now, W, "C", 800, 1.0), _helius_swap(now + 7200, W, "C", -800, 0.05),       # -95%: rug
        _helius_swap(now, W, "D", 100, 1.0),                                                     # still open
    ]
    rep = score_history(txs, W, sol_price_usd=150)
    s = rep.stats
    assert s.closed_trades == 3 and s.win_rate == pytest.approx(33.3, abs=0.1)
    assert s.pnl_30d_usd == pytest.approx((2 - 1 - 0.95) * 150)
    assert s.profit_factor == pytest.approx(2 / 1.95, abs=0.01)
    assert s.median_hold_s == 3600 and s.flip_rate == pytest.approx(1 / 3, abs=0.01)
    assert s.rug_rate == pytest.approx(1 / 3, abs=0.01) and rep.open_positions == 1


def _rpc_tx(wallet, mint, pre_tok, post_tok, pre_lamports, post_lamports, fee=5000):
    return {"meta": {"err": None, "fee": fee, "preBalances": [pre_lamports], "postBalances": [post_lamports],
                     "preTokenBalances": [{"owner": wallet, "mint": mint, "uiTokenAmount": {"uiAmount": pre_tok}}],
                     "postTokenBalances": [{"owner": wallet, "mint": mint, "uiTokenAmount": {"uiAmount": post_tok}}]},
            "transaction": {"message": {"accountKeys": [{"pubkey": wallet}]}}}


def test_live_trade_parser_buys_sells_and_ignores_transfers():
    buy = parse_wallet_trades(_rpc_tx("K", MINT, 0, 5000, 3e9, 2e9), "K")
    assert buy == [{"mint": MINT, "side": "buy", "tokens": 5000, "sol": pytest.approx(0.999995), "before": 0, "after": 5000}]
    sell = parse_wallet_trades(_rpc_tx("K", MINT, 5000, 1000, 2e9, 4e9), "K")
    assert sell[0]["side"] == "sell" and sell[0]["tokens"] == 4000 and sell[0]["before"] == 5000
    airdrop = parse_wallet_trades(_rpc_tx("K", MINT, 0, 5000, 3e9, 3e9 - 5000), "K")   # tokens in, no SOL out
    assert airdrop == []


def _smart(*kols, holds=None):
    reg = Registry("/nonexistent/kols.json")
    for k in kols:
        reg.add(k)

    async def on_trade(t):
        pass
    tr = KolTracker(reg, KR, on_trade)

    async def fake_balances(mint, wallets):
        for w in wallets:
            if (holds or {}).get(w):
                tr.holdings[mint][w] = holds[w]
        return {}
    tr.balances_of = fake_balances
    return SmartMoney(reg, tr, KR)


def _sell(sm, k, frac, held_s=600):
    w = k.wallets[0]
    sm.tracker.first_buy[(w, MINT)] = time.time() - held_s
    before = 1000.0
    return KolTrade(w, k, MINT, "sell", before * frac, 1.0, before, before * (1 - frac), "sig")


def test_decoding_kol_sells():
    a, b, scalper = kol("Alpha", hold=3600), kol("Beta", hold=3600), kol("Flip", hold=10, trades=20_000)
    celeb = kol("Celeb", role="celebrity", wr=0, pnl=0, hold=0)
    sm = _smart(a, b, scalper, celeb)
    sm.opened(MINT, run(sm.confluence(MINT, live_check=False)))
    sm.watch[MINT].holders.update({a.wallets[0]: a.weight(KR), b.wallets[0]: b.weight(KR)})

    assert sm.decode_sell(_sell(sm, scalper, 1.0)).action == "ignore"                 # bots' exits mean nothing
    assert sm.decode_sell(_sell(sm, a, 0.2, held_s=2400)).action == "ignore"          # small trim = profit taking
    call = sm.decode_sell(_sell(sm, a, 1.0, held_s=300))                              # all out in 5 min vs usual 60
    assert call.action == "trim" and "early" in call.reason
    assert sm.decode_sell(_sell(sm, b, 1.0, held_s=4000)).action == "exit"            # both proven wallets gone
    assert sm.decode_sell(_sell(sm, celeb, 0.3)).action == "urgent"


def test_confluence_sizes_up_celebrity_entries():
    a, b = kol("Alpha", hold=3600, wallet="WA"), kol("Beta", hold=3600, wallet="WB")
    sm = _smart(a, b, holds={"WA": 10_000, "WB": 5_000})
    t = trader()
    t.smart = sm
    run(t.on_tweet(elon_tweet()))
    buy = [e for e in t.events if e.kind == "BUY"][0]
    mult = sm.size_multiplier(run(sm.confluence(MINT)))
    assert mult > 1.5 and "2 smart wallets in" in buy.detail
    assert t.positions[MINT].cost_usd == pytest.approx(min(100 * mult, 150))


def test_kol_sell_signals_trim_then_exit_a_held_position():
    a, b = kol("Alpha", hold=3600, wallet="WA"), kol("Beta", hold=3600, wallet="WB")
    sm = _smart(a, b, holds={"WA": 1000, "WB": 1000})
    t = trader(market=FakeMarket(snap(liq=1e12)))
    t.smart = sm
    run(t.on_tweet(elon_tweet()))
    qty0 = t.positions[MINT].qty
    run(t.on_kol_trade(_sell(sm, a, 1.0, held_s=120)))          # strong wallet bails very early
    assert t.positions[MINT].qty == pytest.approx(qty0 / 2)
    run(t.on_kol_trade(_sell(sm, b, 1.0, held_s=4000)))         # the rest of the smart money leaves
    assert MINT not in t.positions and "smart money" in t.events[-1].detail


def test_celebrity_wallet_buy_triggers_entry():
    celeb = kol("Tate", role="celebrity", wr=0, pnl=0, hold=0, wallet="WTATE")
    sm = _smart(celeb)
    t = trader()
    t.smart = sm
    run(t.on_kol_trade(KolTrade("WTATE", celeb, MINT, "buy", 1e6, 50, 0, 1e6, "sig")))
    assert MINT in t.positions and "Tate's own wallet bought it" in t.positions[MINT].source


# ── early profile & narrative radar ──────────────────────────
def test_small_caps_use_early_rules_and_smaller_bets():
    s = snap(liq=200_000)
    s.market_cap = 400_000                                     # under $1.5M: early profile
    safety = FakeSafety()
    t = trader(market=FakeMarket(s), safety=safety)
    run(t.on_tweet(elon_tweet()))
    pos = t.positions[MINT]
    assert pos.profile == "early" and pos.cost_usd == pytest.approx(40)       # 4% instead of 10%
    assert safety.overrides["min_holders"] == 40 and "pump_fun" in safety.overrides["lp_exempt_market_types"]


def test_bonding_curve_is_exempt_from_lp_lock_check():
    rep = _clean_report(markets=[{"marketType": "pump_fun", "pubkey": "POOL", "lp": {"lpLockedPct": 0}}])
    early = CFG["profiles"]["early"]
    v = SafetyChecker(CFG["safety"]).evaluate_solana(rep, {"lp_exempt_market_types": early["lp_exempt_market_types"]})
    assert v.ok and "bonding curve" in " ".join(v.reasons)
    assert not SafetyChecker(CFG["safety"]).evaluate_solana(rep).ok                # main rules: still rejected


def test_narrative_coin_needs_smart_money_before_buying():
    a, b, c = (kol(n, hold=3600, wallet=f"W{n}") for n in ("A1", "B1", "C1"))
    sm = _smart(a, b, c)
    t = trader()
    t.smart, t.narrative = sm, Narrative(CFG["celebrities"], CFG["narrative"])
    t.cfg = dict(CFG, celebrities=CFG["celebrities"])
    tate = next(x for x in CFG["celebrities"] if x["handle"] == "Cobratate")
    t.narrative.on_tweet(tate["handle"], "Escape the Matrix. Top G.")
    run(t.on_new_token(NewToken(MINT, "Top G", "TOPG", "dev", 30, time.time())))
    assert MINT in t.narrative.radar and t.events[-1].kind == "RADAR"
    for k in (a, b):
        run(sm.tracker.record(KolTrade(k.wallets[0], k, MINT, "buy", 1000, 1, 0, 1000, "s")))
        run(t.on_kol_trade(sm.tracker.recent[-1]))
    assert MINT not in t.positions                              # 2 wallets: not a cluster yet
    run(sm.tracker.record(KolTrade(c.wallets[0], c, MINT, "buy", 1000, 1, 0, 1000, "s")))
    run(t.on_kol_trade(sm.tracker.recent[-1]))
    assert MINT in t.positions and "'topg' narrative + 3 smart wallets" in t.positions[MINT].source


def test_pumpportal_messages():
    kind, tok = parse_message({"txType": "create", "mint": MINT, "name": "Top G", "symbol": "TOPG",
                               "traderPublicKey": "dev", "marketCapSol": 28.5})
    assert kind == "new" and tok.symbol == "TOPG" and tok.market_cap_sol == 28.5
    assert parse_message({"txType": "buy", "mint": MINT}) is None


# ── research-driven upgrades: storage, protections, exits, checks, reports, time machine ──
from ctmc.execution.broker import balance_delta, slippage_error  # noqa: E402
from ctmc.feeds.twitter import tweet_time_from_id  # noqa: E402
from ctmc.notify import Notifier, TelegramControl  # noqa: E402
from ctmc.protections import Protections  # noqa: E402
from ctmc.report import summarize  # noqa: E402
from ctmc.signals.leader import LeaderGuard  # noqa: E402
from ctmc.signals.postbuy import PostBuyReview, engagement_score  # noqa: E402
from ctmc.simulate import monte_carlo, replay  # noqa: E402
from ctmc.storage import Store, exit_code  # noqa: E402


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "t.sqlite")


def stored_trader(store, tmp_path, market=None, **kw):
    t = trader(market=market or FakeMarket(snap(liq=1e12)), **kw)
    t.store = store
    t.protect = Protections(dict(CFG["protections"], halt_file=str(tmp_path / "HALT")), store)
    return t


def test_positions_survive_a_restart(store, tmp_path):
    t = stored_trader(store, tmp_path)
    run(t.on_tweet(elon_tweet()))
    run(t.on_price(MINT, 2.01))                                  # 2x: cost basis pulled
    again = {p.token: p for p in Store(store.path).open_positions()}
    p = again[MINT]
    assert p.initial_taken and p.signal == "@elonmusk" and p.qty == pytest.approx(t.positions[MINT].qty)
    run(t.close(t.positions[MINT], "volume died — the party's over"))
    row = store.closed()[0]
    assert row["exit_code"] == "volume_death" and row["hit_2x"] == 1 and row["peak_multiple"] >= 2


def test_kill_switch_and_coin_cooldown(store, tmp_path):
    t = stored_trader(store, tmp_path)
    t.protect.halt("test")
    run(t.on_tweet(elon_tweet()))
    assert not t.positions and "kill switch" in t.events[-1].detail
    t.protect.resume()
    run(t.on_tweet(elon_tweet()))
    run(t.close(t.positions[MINT], "hard stop (-31%)"))
    run(t.on_tweet(elon_tweet()))                                # same coin tweeted again right away
    assert MINT not in t.positions and "cooling down" in t.events[-1].detail


def _close_row(store, token, code_reason, pnl, held_s=3600, signal="@x", hit=False):
    p = Position(token, token, 1.0, 0, 100, opened_at=time.time() - held_s, source="", ladder_hits=[])
    p.signal, p.initial_taken = signal, hit
    p.realized_usd = 100 + pnl
    store.save_position(p)
    store.close_position(p, code_reason)


def test_only_anomalies_trip_the_pause(store, tmp_path):
    pr = Protections(dict(CFG["protections"], halt_file=str(tmp_path / "HALT")), store)
    for i in range(5):                                           # five ordinary -30% stops after an hour: normal
        _close_row(store, f"T{i}", "hard stop (-30%)", -30)
        pr.after_close(f"T{i}", "hard_stop", -30)
    assert store.active_lock("*") is None
    for i in range(3):                                           # three rugs: something is wrong
        _close_row(store, f"R{i}", "RUG ALERT — liquidity pulled", -90)
        notes = pr.after_close(f"R{i}", "rug", -90)
    assert store.active_lock("*") and "pausing" in notes[0]


def test_quick_stop_counts_as_anomaly(store, tmp_path):
    pr = Protections(dict(CFG["protections"], halt_file=str(tmp_path / "HALT")), store)
    for i in range(3):
        _close_row(store, f"Q{i}", "hard stop (-30%)", -30, held_s=40)
        pr.after_close(f"Q{i}", "hard_stop", -30)
    assert store.active_lock("*") is not None


def test_signal_scorecard_halves_then_benches(store, tmp_path):
    rules = dict(CFG["protections"], halt_file=str(tmp_path / "HALT"), max_buys_per_signal_per_day=99, max_buys_per_day=99)
    pr = Protections(rules, store)
    for i in range(16):                                          # 1 of 16 reached 2x = 6%: weak
        _close_row(store, f"S{i}", "hard stop (-30%)", -30, signal="@weak", hit=i < 1)
    g = pr.check_entry("NEW", "@weak")
    assert g.ok and g.scale == 0.5 and "weak record" in g.reason
    for i in range(16, 40):                                      # now 1 of 40 = 2.5%: benched
        _close_row(store, f"S{i}", "hard stop (-30%)", -30, signal="@weak", hit=False)
    g = pr.check_entry("NEW2", "@weak")
    assert not g.ok and "benched" in g.reason


def test_profit_floor_locks_gains_on_a_big_run():
    t = walk([2.001, 12.0])                                      # peaked 12x -> floor 6x
    assert MINT in t.positions
    run(t.on_price(MINT, 5.9))
    assert MINT not in t.positions and "profit floor" in t.events[-1].detail


def test_no_2x_time_barrier():
    t = trader()
    run(t.on_tweet(elon_tweet()))
    t.positions[MINT].opened_at -= 25 * 3600
    run(t.on_price(MINT, 1.1))
    assert MINT not in t.positions and "no 2x within 24h" in t.events[-1].detail


class HoneypotMarket(FakeMarket):
    def __init__(self, trip):
        super().__init__()
        self.trip = trip

    async def round_trip(self, mint, usd):
        if isinstance(self.trip, Exception):
            raise self.trip
        return self.trip


def test_round_trip_quote_catches_honeypots_and_taxes():
    t = trader(market=HoneypotMarket(RuntimeError("no route")))
    run(t.on_tweet(elon_tweet()))
    assert not t.positions and "honeypot" in t.events[-1].detail
    t2 = trader(market=HoneypotMarket(0.22))
    run(t2.on_tweet(elon_tweet()))
    assert not t2.positions and "round trip loses 22.0%" in t2.events[-1].detail
    t3 = trader(market=HoneypotMarket(0.03))
    run(t3.on_tweet(elon_tweet()))
    assert MINT in t3.positions


def test_late_entries_are_smaller():
    t = trader(market=FakeMarket(snap(h1=450)))
    run(t.on_tweet(elon_tweet()))
    assert t.positions[MINT].cost_usd == pytest.approx(50) and "half size" in t.events[-1].detail


def test_leader_guard_hysteresis_and_staleness():
    g = LeaderGuard(dict(CFG["leader_guard"]))
    now = time.time()
    g.update("SOL", 100, now - 30)
    g.update("SOL", 97, now - 20)                                # -3%: block
    assert g.entries_blocked()
    g.update("SOL", 98.2, now - 10)                              # -1.8%: still blocked (needs > -1.25%)
    assert g.entries_blocked()
    g.update("SOL", 99.5, now)                                   # recovered
    assert not g.entries_blocked()
    g.last_update = now - 600                                    # feed died
    assert g.entries_blocked() and g.stale()


def test_report_metrics_for_fat_tails():
    rows = [{"pnl_usd": p, "cost_usd": 100, "peak_multiple": pk, "exit_multiple": ex, "hit_2x": int(pk >= 2),
             "closed_at": 3600, "opened_at": 0, "entry_latency_s": 1.5}
            for p, pk, ex in [(900, 20, 10), (-30, 1.1, 0.7), (-30, 1.2, 0.7), (-30, 1.0, 0.7), (40, 2.5, 1.4)]]
    s = summarize(rows)
    assert s["n"] == 5 and s["hit_2x_rate"] == 40.0
    assert s["best_trade_share_pct"] == pytest.approx(100 * 900 / 850, abs=0.1)
    assert s["pf_without_best"] < 1 < s["profit_factor"]                      # the one big win carries it all
    assert s["median_return_pct"] == -30.0 and s["capture_ratio"] == pytest.approx((10 / 20 + 1.4 / 2.5) / 2, abs=0.01)


def test_time_machine_replay_and_monte_carlo():
    ex = dict(CFG["exits"])
    moon = [(i * 60, m) for i, m in enumerate([1.3, 2.1, 6, 12, 25, 31, 24, 20, 16])]
    rug = [(i * 60, m) for i, m in enumerate([1.1, 0.9, 0.6])]
    assert replay(moon, ex) > 5 and replay(rug, ex) == pytest.approx(0.6 * 0.99, abs=0.01)
    assert replay(moon, ex) != replay(moon, {**ex, "profit_floors": []})     # floors change the outcome
    mc = monte_carlo([replay(moon, ex)] + [replay(rug, ex)] * 9, risk_pct=5, trades=50, runs=500)
    assert 0 <= mc.p_profit <= 1 and mc.final_p5 <= mc.final_median <= mc.final_p95


def test_execution_helpers():
    assert slippage_error({"InstructionError": [3, {"Custom": 6001}]})
    assert not slippage_error({"InstructionError": [3, {"Custom": 1}]})
    meta = {"preTokenBalances": [{"owner": "W", "mint": "M", "uiTokenAmount": {"uiAmount": 10}}],
            "postTokenBalances": [{"owner": "W", "mint": "M", "uiTokenAmount": {"uiAmount": 4}}]}
    assert balance_delta(meta, "W", "M") == -6
    posted_ms = 1_794_150_000_123                                  # snowflake encodes the post time to the ms
    assert tweet_time_from_id(str((posted_ms - 1288834974657) << 22 | 12345)) == pytest.approx(posted_ms / 1000)


def test_engagement_scoring_vs_own_baseline():
    assert engagement_score({"like_count": 0}) == 0
    assert engagement_score({"like_count": 50_000, "retweet_count": 8_000, "reply_count": 3_000}) > 60
    pb = PostBuyReview(dict(CFG["postbuy"]))
    assert pb.judge(10, [60, 70, 65]) == ""                       # not enough history yet
    assert "isn't catching on" in pb.judge(20, [60, 70, 65, 72, 68])
    assert pb.judge(55, [60, 70, 65, 72, 68]) == ""


def test_alerts_filter_and_dedup(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "x")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    from ctmc.strategy.engine import Event
    n = Notifier(dict(CFG["notify"]))
    n.publish(Event(0, "SKIP", "A", "boring"))
    n.publish(Event(0, "BUY", "A", "bought"))
    n.publish(Event(0, "BUY", "A", "bought"))                     # duplicate within a minute
    n.publish(Event(0, "SELL", "A", "RUG ALERT — dev is selling", -50))
    n.publish(Event(0, "SELL", "A", "RUG ALERT — dev is selling", -50))   # exact repeat seconds later: merged
    n.publish(Event(0, "SELL", "B", "RUG ALERT — liquidity pulled", -80)) # a different critical: always sent
    assert n.q.qsize() == 3


def test_telegram_commands(store, tmp_path):
    t = stored_trader(store, tmp_path)
    tc = TelegramControl(t, t.protect, lambda: "summary")
    run(t.on_tweet(elon_tweet()))
    assert "MEME" in run(tc.handle("/status"))
    assert "paused" in run(tc.handle("/pause")) and t.protect.halted()
    assert "resumed" in run(tc.handle("/resume")) and not t.protect.halted()
    assert "selling MEME" in run(tc.handle("/sell $meme")) and MINT not in t.positions
    assert run(tc.handle("/profit")) == "summary"


def test_binance_book_ticker_parsing():
    from ctmc.feeds.cex import BinanceLeaders, parse_book_ticker
    msg = {"stream": "solusdt@bookTicker", "data": {"s": "SOLUSDT", "b": "89.40", "a": "89.42"}}
    assert parse_book_ticker(msg) == ("SOLUSDT", pytest.approx(89.41))
    assert parse_book_ticker({"data": {"s": "X"}}) is None
    b = BinanceLeaders({"SOL": "spot:SOLUSDT", "FARTCOIN": "futures:FARTCOINUSDT"}, None)
    assert b.by_market == {"spot": {"SOLUSDT": "SOL"}, "futures": {"FARTCOINUSDT": "FARTCOIN"}}



# ── fees & slippage ──────────────────────────────────────────
def test_cost_out_recovers_stake_plus_fees_and_pnl_is_net():
    t = trader(market=FakeMarket(snap(liq=1e12)), fees=True)
    run(t.on_tweet(elon_tweet()))
    p = t.positions[MINT]
    assert p.fees_usd == pytest.approx(0.20)                                # the buy's network fee
    run(t.on_price(MINT, 2.001))
    assert p.realized_usd == pytest.approx(100 + 0.20 + 0.20, rel=1e-3)     # stake + buy fee + this sale's fee
    run(t.close(p, "volume died — the party's over"))
    sell = [e for e in t.events if e.kind == "SELL"][-1]
    assert "fees $0.60" in sell.detail
    assert sell.pnl_usd == pytest.approx(p.realized_usd - 100 - 0.60)


def test_fees_too_big_for_a_small_position_raise_or_skip():
    small = trader(cash=100, fees=True)                                       # $10 bet: fees ~8% + slippage
    run(small.on_tweet(elon_tweet()))
    assert not small.positions and "fees + slippage would eat" in small.events[-1].detail
    mid = trader(cash=150, fees=True)                                         # room to raise it to $16
    run(mid.on_tweet(elon_tweet()))
    assert mid.positions[MINT].cost_usd == pytest.approx(16) and "raised to $16" in mid.events[-1].detail


def test_round_trip_cap_is_tighter():
    t = trader(market=HoneypotMarket(0.09))
    run(t.on_tweet(elon_tweet()))
    assert not t.positions and "round trip loses 9.0%" in t.events[-1].detail


def test_tiny_ladder_sales_are_skipped_not_paid_for():
    p = Position(MINT, "MEME", 1.0, 1.0, 1.0)
    p.initial_taken = True
    sells = ladder_sells(p, 10.0, dict(CFG["exits"], min_sell_usd=6))       # half the bag = $5 < $6
    assert len(sells) == 1 and sells[0].skip and sells[0].rung == 10
    t = walk([2.001])
    t.cfg = dict(t.cfg, exits=dict(t.cfg["exits"], min_sell_usd=10_000))
    qty = t.positions[MINT].qty
    run(t.on_price(MINT, 10.5))
    assert t.positions[MINT].qty == qty and 10 in t.positions[MINT].ladder_hits   # rung marked, nothing sold
    assert "not worth the fee" in t.events[-1].detail


# ── the crowd: hundreds-thousands of wallets, copy-trade bait, consensus, discovery ──
from ctmc.kol.discover import parse_trending, pick_candidates, profits_on_token  # noqa: E402


def _crowd_trader(*kols, market=None):
    sm = _smart(*kols)
    t = trader(market=market or FakeMarket())
    t.smart = sm
    return t, sm


def _trade(k, side, sol=1.0, ago=0.0, mint=MINT):
    tr = KolTrade(k.wallets[0], k, mint, side, 1000, sol, 0 if side == "buy" else 1000, 1000 if side == "buy" else 0, "s")
    tr.ts = time.time() - ago
    return tr


def test_flippers_are_streamed_as_information_not_confirmation():
    reg = Registry("/nonexistent.json")
    swing, flip, loser = kol("Swing", hold=3600), kol("Flip", hold=12, trades=20_000), kol("Loser", wr=35)
    for k in (swing, flip, loser):
        reg.add(k)
    assert [k.name for k in reg.tracked(KR)] == ["Swing"]                     # only proven + followable confirm
    assert set(reg.wallets(KR)) == {"WSwing", "WFlip"}                        # flippers streamed for bait radar
    assert len(reg.watchlist(dict(KR, max_tracked_wallets=1))) == 1


def test_copy_trade_wave_is_skipped():
    flip = kol("Flip", hold=12, trades=20_000)
    t, sm = _crowd_trader(flip, market=FakeMarket(snap(m5=40)))
    run(sm.tracker.record(_trade(flip, "buy", ago=30)))
    run(t.on_tweet(elon_tweet()))
    assert MINT not in t.positions and "copy-trade wave" in t.events[-1].detail


def test_flipper_buy_without_a_pump_is_not_blocked():
    flip = kol("Flip", hold=12, trades=20_000)
    t, sm = _crowd_trader(flip, market=FakeMarket(snap(m5=3)))
    run(sm.tracker.record(_trade(flip, "buy", ago=30)))
    run(t.on_tweet(elon_tweet()))
    assert MINT in t.positions and "1 fast-flippers just in" in [e for e in t.events if e.kind == "BUY"][0].detail


def test_smart_money_selling_into_the_hype_is_skipped():
    ks = [kol(f"S{i}", hold=3600) for i in range(3)]
    t, sm = _crowd_trader(*ks)
    for k in ks:
        run(sm.tracker.record(_trade(k, "sell", sol=5, ago=600)))
    run(t.on_tweet(elon_tweet()))
    assert MINT not in t.positions and "selling into this hype" in t.events[-1].detail


def test_consensus_read():
    a, b, c, flip = kol("A2", hold=3600), kol("B2", hold=3600), kol("C2", hold=3600), kol("F2", hold=9, trades=9_000)
    _, sm = _crowd_trader(a, b, c, flip)
    for tr in (_trade(a, "buy", 2), _trade(b, "buy", 3), _trade(c, "sell", 1), _trade(flip, "buy", 9, ago=20)):
        run(sm.tracker.record(tr))
    cs = sm.consensus(MINT)
    assert (cs.holders, cs.buyers, cs.sellers, cs.flippers) == (2, 2, 1, 1) and cs.net_sol == 4.0
    assert "2 proven holders" in cs.describe()


def test_helius_enhanced_notification_becomes_trades():
    a = kol("A3", hold=3600, wallet="WA3")
    _, sm = _crowd_trader(a)
    note = {"method": "transactionNotification", "params": {"result": {"signature": "sig1", "transaction": {
        "transaction": {"message": {"accountKeys": [{"pubkey": "WA3"}, {"pubkey": "POOL"}]}},
        "meta": _rpc_tx("WA3", MINT, 0, 5000, 3e9, 2e9)["meta"]}}}}
    run(sm.tracker.handle_helius(note, {"WA3"}))
    run(sm.tracker.handle_helius(note, {"WA3"}))                               # duplicate delivery ignored
    assert len(sm.tracker.recent) == 1 and sm.tracker.recent[0].side == "buy"
    assert sm.tracker.holdings[MINT]["WA3"] == 5000


def test_holdings_index_survives_restart(store):
    a = kol("A4", hold=3600, wallet="WA4")
    reg = Registry("/nonexistent.json")
    reg.add(a)

    async def noop(t):
        pass
    tr = KolTracker(reg, KR, noop, store=store)
    run(tr.record(_trade(a, "buy")))
    again = KolTracker(reg, KR, noop, store=Store(store.path))
    assert again.holdings[MINT]["WA4"] == 1000


def test_discovery_finds_repeat_winners():
    payload = {"data": [{"attributes": {"address": "POOL1", "name": "TOPG / SOL", "price_change_percentage": {"h24": "340"},
                                        "volume_usd": {"h24": "2500000"}},
                         "relationships": {"base_token": {"data": {"id": f"solana_{MINT}"}}}}]}
    w = parse_trending(payload)[0]
    assert (w.pool, w.mint, w.change_24h) == ("POOL1", MINT, 340.0)
    txs = [dict(_helius_swap(1, "PRO", MINT, 1000, 2.0), feePayer="PRO"),
           dict(_helius_swap(2, "PRO", MINT, -1000, 7.0), feePayer="PRO"),
           dict(_helius_swap(1, "BAG", MINT, 1000, 2.0), feePayer="BAG"),
           dict(_helius_swap(2, "BAG", MINT, -1000, 0.5), feePayer="BAG")]
    profits = profits_on_token(txs, MINT)
    assert profits == {"PRO": 5.0, "BAG": -1.5}
    picks = pick_candidates({"T1": {"PRO": 5.0, "BAG": -1.5}, "T2": {"PRO": 2.0, "ONE": 9.0}}, min_tokens=2, min_profit_sol=1)
    assert [c.wallet for c in picks] == ["PRO"] and picks[0].profit_sol == 7.0


# ── hacked accounts, callers, watchdogs ──────────────────────
from ctmc.signals.hackguard import ADMISSIONS, HackGuard, scam_score  # noqa: E402
from ctmc.signals.postbuy import tweet_gone  # noqa: E402

CALLER_ID, WATCHDOG_ID = "777", "888"
TIERED = CFG["celebrities"] + [{"handle": "CallerX", "id": CALLER_ID, "tier": "caller"},
                               {"handle": "SleuthX", "id": WATCHDOG_ID, "tier": "watchdog"}]
MINT2 = "9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin"


def guarded_trader(market=None, smart=None):
    cfg = dict(CFG, celebrities=TIERED, exits=dict(CFG["exits"], est_sell_fee_usd=0))
    t = Trader(cfg, PaperBroker(1000, dict(CFG["execution"], paper_fee_pct=0, network_fee_usd=0)),
               market or FakeMarket(), FakeSafety())
    t.hackguard = HackGuard(dict(CFG["hackguard"]))
    t.smart = smart
    return t


def tweet_from(author, text):
    return Tweet(id=str(time.time_ns()), author_id=author, text=text, created_at=time.time())


def test_scam_wording_and_admissions():
    score, found = scam_score("Our official token presale is LIVE — connect wallet to claim your tokens t.me/x")
    assert score >= 10 and "presale" in found and "connect your wallet" in found
    assert ADMISSIONS.search("my account was hacked, don't buy anything") and not ADMISSIONS.search("gm, love doge")
    assert not ADMISSIONS.search("lol @someone got hacked again")                 # third-person: not an admission


def test_first_coin_post_from_a_celebrity_is_quarter_size():
    t = guarded_trader()
    run(t.on_tweet(elon_tweet()))
    p = t.positions[MINT]
    assert p.cost_usd == pytest.approx(25) and "first coin @elonmusk has ever posted" in t.events[-1].detail


def test_two_coins_in_an_hour_means_hacked():
    t = guarded_trader()
    run(t.on_tweet(elon_tweet()))
    run(t.on_tweet(elon_tweet(f"and this one pump.fun/coin/{MINT2}")))
    assert MINT2 not in t.positions and "classic hacked-account pattern" in t.events[-1].detail
    assert t.hackguard.compromised("elonmusk")


def test_scam_wording_blocks_the_buy():
    t = guarded_trader()
    run(t.on_tweet(elon_tweet(f"presale live, connect wallet and claim your tokens: pump.fun/coin/{MINT}")))
    assert not t.positions and "possible hacked account" in t.events[-1].detail


def test_hacked_admission_dumps_positions_from_that_account():
    t = guarded_trader()
    run(t.on_tweet(elon_tweet()))
    run(t.on_tweet(elon_tweet("My account was hacked — do not buy anything posted today")))
    assert MINT not in t.positions and "was hacked" in [e for e in t.events if e.kind == "SELL"][-1].detail
    run(t.on_tweet(elon_tweet(f"real one pump.fun/coin/{MINT2}")))
    assert MINT2 not in t.positions and "compromised" in t.events[-1].detail


def test_watchdog_flag_sells_and_bans_the_coin():
    t = guarded_trader()
    run(t.on_tweet(elon_tweet()))
    run(t.on_tweet(tweet_from(WATCHDOG_ID, f"Insiders hold 60% of {MINT}. Avoid.")))
    assert MINT not in t.positions and "watchdog @SleuthX flagged" in [e for e in t.events if e.kind == "SELL"][-1].detail
    t.positions.clear()
    run(t.try_buy(MINT, "test"))
    assert MINT not in t.positions and "banned" in t.events[-1].detail


def test_watchdog_hack_report_blocks_the_account():
    t = guarded_trader()
    run(t.on_tweet(elon_tweet()))
    run(t.on_tweet(tweet_from(WATCHDOG_ID, "PSA: @elonmusk appears hacked, the CA they posted is a scam")))
    assert MINT not in t.positions and t.hackguard.compromised("elonmusk")


def _caller_setup(holds=None, sold=False):
    caller = Kol("CallerX", ["WCALL"], x_handle="CallerX", stats=KolStats(win_rate=66, pnl_30d_usd=90_000,
                                                                            median_hold_s=5400, trades_7d=200))
    sm = _smart(caller, holds=holds)
    if sold:
        run(sm.tracker.record(_trade(caller, "sell", sol=3, ago=300)))
    return guarded_trader(smart=sm), sm


def test_caller_with_skin_in_the_game_buys_half_size():
    t, sm = _caller_setup(holds={"WCALL": 50_000})
    run(t.on_tweet(tweet_from(CALLER_ID, f"aping this pump.fun/coin/{MINT}")))
    p = t.positions[MINT]
    boost = sm.size_multiplier(run(sm.confluence(MINT)))              # their wallet is proven smart money too
    assert p.cost_usd == pytest.approx(100 * boost * 0.5) and "own wallet holds it" in t.events[-1].detail


def test_caller_dumping_on_followers_is_skipped():
    t, _ = _caller_setup(sold=True)
    run(t.on_tweet(tweet_from(CALLER_ID, f"next 100x pump.fun/coin/{MINT}")))
    assert MINT not in t.positions and "dumping on followers" in t.events[-1].detail


def test_caller_without_backing_is_skipped():
    t, _ = _caller_setup()
    run(t.on_tweet(tweet_from(CALLER_ID, f"look at this pump.fun/coin/{MINT}")))
    assert MINT not in t.positions and "no on-chain backing" in t.events[-1].detail


def test_callers_may_post_several_coins_but_not_a_flood():
    g = HackGuard(dict(CFG["hackguard"]))
    for i in range(3):
        g.record_coin_post("CallerX", f"M{i}")
    assert g.assess("CallerX", "gm", "M9", posts_coins=True).level != "block"
    g.record_coin_post("CallerX", "M3")
    assert g.assess("CallerX", "gm", "M9", posts_coins=True).level == "block"


def test_deleted_post_detection():
    assert tweet_gone(404, None)
    assert tweet_gone(200, {"errors": [{"title": "Not Found Error", "detail": "Could not find tweet"}]})
    assert not tweet_gone(200, {"data": {"id": "1"}})
    assert not tweet_gone(429, None)                     # rate limited is NOT deleted
