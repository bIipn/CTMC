"""Money, daily-limit, hack-guard and notification fixes - no network.

Each test fails on the code before its fix and passes after it."""
import asyncio
import math
import time
import types
from pathlib import Path

import httpx
import pytest
import test_engine_money as M
import test_engine_shadow as S

import ctmc.__main__ as cli
from ctmc import config, lanes, runner
from ctmc.__main__ import main
from ctmc.bankroll import Bankroll, Vault
from ctmc.execution.broker import PaperBroker
from ctmc.models import Verdict
from ctmc.notify import Notifier
from ctmc.storage import Store
from ctmc.strategy import engine
from ctmc.strategy.engine import Event

ROOT = Path(__file__).parents[1]
CFG = config.load(ROOT / "config.yaml")
WALLET = "TestWa11etAddress99999999999999999999999999"       # made up (tests/fixtures/public_addresses.txt)


def run(coro):
    return asyncio.run(coro)


class LiveLike(PaperBroker):
    """restore() asks a live broker for each coin's balance."""

    async def token_balance(self, mint):
        return 0.0


# ── money ────────────────────────────────────────────────────
def live_bot(store, cash, market=None):
    """A live trader as the runner builds it: wallet read, then the moved-out total noted at once."""
    t = runner.build_trader(M.PLAIN, LiveLike(cash, M.EX), market or M.QuoteMarket(0.01), M.FakeSafety(), None,
                            store, live=True)
    t._sync_moved()
    run(runner.restore(t, store, t.broker, True))
    t.bank.vault.ensure(store.closed_pnl())
    t.smart = M.FakeSmart(2.0)
    return t


def test_vault_moved_while_the_bot_runs_stops_buys_until_a_restart(tmp_path):
    store = Store(tmp_path / "live.sqlite")
    t = live_bot(store, 5500.0)
    t.closed_pnl = 5000.0
    t._after_sell()                                             # $2,500 locked; the VAULT note says how to take it out
    assert t.bank.vault.state()["locked"] == pytest.approx(2500)
    assert "stop the bot, move $2,500.00" in [e for e in t.events if e.kind == "VAULT"][-1].detail
    Vault(Store(tmp_path / "live.sqlite"), M.PLAIN).moved(2500.0)   # slipped past the command-line check
    run(t.try_buy(M.MINT, "@elonmusk tweeted it", tweet=M.elon_tweet(), signal="@elonmusk"))
    assert not t.positions and t.market.quotes == []            # not sized on $5,500 that may be $3,000 now
    assert t.moved_while_running and t.halted_now()
    assert "no new buys until you restart the bot" in [e for e in t.events if e.kind == "VAULT"][-1].detail
    assert sum("while the bot runs" in e.detail for e in t.events if e.kind == "VAULT") == 1
    assert t.broker.cash == 5500.0                              # nothing guessed
    t._check_daily_limit()
    assert sum("while the bot runs" in e.detail for e in t.events if e.kind == "VAULT") == 1   # said once
    t2 = live_bot(Store(tmp_path / "live.sqlite"), 3000.0)      # restarted: the wallet read lacks the $2,500
    assert not t2.moved_while_running
    run(t2.try_buy(M.MINT, "@elonmusk tweeted it", tweet=M.elon_tweet(), signal="@elonmusk"))
    assert t2.market.quotes == [(M.MINT, 300.0)]                # 10% of the $3,000 really left
    assert t2.positions[M.MINT].cost_usd <= 0.15 * 3000 + 1e-9


def test_money_moved_before_a_restart_is_never_taken_off_twice(tmp_path, monkeypatch):
    day = ["2030-01-01"]
    monkeypatch.setattr(engine, "utc_day", lambda: day[0])
    t = live_bot(Store(tmp_path / "live.sqlite"), 4000.0)
    t.bank.vault.sweep(5000.0, 4000.0)                          # $2,500 locked
    day[0] = "2030-01-02"                                       # $2,500 moved out, the bot restarted, no report yet
    t2 = live_bot(Store(tmp_path / "live.sqlite"), 1500.0)
    assert not t2.bank.allow(lane="celebrity", mint=M.MINT, want_usd=100.0, cash=1500.0, banked=t2.banked(),
                             open_positions={}).ok              # cash under the locked amount: buys stop
    runner.beat(Store(tmp_path / "live.sqlite"), M.PLAIN, stop=True)   # the owner stops the bot ...
    Vault(Store(tmp_path / "live.sqlite"), M.PLAIN).moved(2500.0)       # ... reports the move ...
    t3 = live_bot(Store(tmp_path / "live.sqlite"), 1500.0)      # ... and starts it again
    assert t3.broker.cash == 1500.0 and t3.day_start_equity == pytest.approx(1500) and not t3.halted
    run(t3.try_buy(M.MINT, "@elonmusk tweeted it", tweet=M.elon_tweet(), signal="@elonmusk"))
    assert t3.market.quotes == [(M.MINT, 150.0)]                # 10% of the true $1,500, nothing locked


def test_vault_moved_during_a_buy_stops_that_buy(tmp_path):
    class ReportDuringVet(M.QuoteMarket):
        async def round_trip(self, mint, usd):                  # the vet is out when the report lands
            Vault(Store(tmp_path / "live.sqlite"), M.PLAIN).moved(1000.0)
            return await super().round_trip(mint, usd)

    t = live_bot(Store(tmp_path / "live.sqlite"), 5500.0, ReportDuringVet(0.01))
    t.bank.vault.sweep(5000.0, 5500.0)
    run(t.try_buy(M.MINT, "@elonmusk tweeted it", tweet=M.elon_tweet(), signal="@elonmusk"))
    assert not t.positions and t.moved_while_running
    assert "restart it before it buys again" in [e for e in t.events if e.kind == "SKIP"][-1].detail


def test_a_report_made_before_the_money_left_is_never_credited_later(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "utc_day", lambda: "2030-01-01")
    path = tmp_path / "live.sqlite"
    t = live_bot(Store(path), 1500.0)                           # the day starts at $1,500
    t.bank.vault.sweep(1000.0, 1500.0)                          # $500 locked
    Vault(Store(path), M.PLAIN).moved(500.0)                    # reported before the money left (wrong order)
    t2 = live_bot(Store(path), 1500.0)                          # restarted: the wallet still holds it
    assert t2.day_start_equity == pytest.approx(1500) and not t2.halted   # nothing fell yet: no credit
    t3 = live_bot(Store(path), 1000.0)                          # a later fall is not matched to that old report:
    assert t3.day_start_equity == pytest.approx(1500) and t3.halted       # it could be a trading loss (strict side)
    t4 = live_bot(Store(path), 1000.0)
    assert t4.day_start_equity == pytest.approx(1500) and t4.halted


def test_an_uncredited_report_never_hides_a_later_trading_loss(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "utc_day", lambda: "2030-01-01")
    path = tmp_path / "live.sqlite"
    t = live_bot(Store(path), 2000.0)
    t.bank.vault.sweep(1000.0, 2000.0)                          # $500 locked
    Vault(Store(path), M.PLAIN).moved(500.0)                    # reported, never actually moved
    live_bot(Store(path), 2000.0)                               # restart: cash did not fall, nothing credited
    t3 = live_bot(Store(path), 1600.0)                          # $400 lost trading, then a restart
    assert t3.day_start_equity == pytest.approx(2000) and t3.halted       # 20% down: the limit holds


def test_vault_moved_counts_unlocked_money_too(tmp_path):
    v = Vault(Store(tmp_path / "live.sqlite"), M.PLAIN)
    v.ensure(0.0)
    assert v.moved(75.0) == 0.0                                 # nothing was locked
    assert v.moved_total() == pytest.approx(75)                 # but it left: a restart credits it


def test_a_live_start_up_failure_clears_the_heartbeat(tmp_path, monkeypatch):
    from ctmc.bankroll import live_bot_seen
    store = Store(tmp_path / "live.sqlite")
    monkeypatch.setattr(runner.Store, "for_mode", staticmethod(lambda mode: store))

    async def boom(cfg, live, console, st):
        runner.beat(st, cfg)                                    # checked in, then start-up failed
        raise RuntimeError("rpc down")

    monkeypatch.setattr(runner, "_run", boom)
    with pytest.raises(RuntimeError):
        asyncio.run(runner.run(CFG, True, None))
    assert live_bot_seen(store) is None                         # `vault moved --live` is not blocked


def test_money_gone_before_a_same_day_restart_and_reported_after_stays_strict(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "utc_day", lambda: "2030-01-01")
    path = tmp_path / "live.sqlite"
    t = live_bot(Store(path), 4000.0)
    t.bank.vault.sweep(5000.0, 4000.0)                          # $2,500 locked
    t2 = live_bot(Store(path), 1500.0)                          # moved out, restarted, not reported: a loss today
    assert t2.halted and t2.day_start_equity == pytest.approx(4000)
    Vault(Store(path), M.PLAIN).moved(2500.0)
    t3 = live_bot(Store(path), 1500.0)                          # reported, restarted: cash did not fall since t2
    assert t3.broker.cash == 1500.0 and t3.day_start_equity == pytest.approx(4000)   # stricter, never looser
    assert t3.halted                                            # documented: no new buys until the next UTC day


def test_vault_moved_live_refuses_while_a_live_bot_runs(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "100")
    (tmp_path / "config.yaml").write_text((ROOT / "config.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "celebrities.yaml").write_text((ROOT / "celebrities.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "data").mkdir()
    store = Store.for_mode("live")
    bot = Vault(store, CFG)
    bot.ensure(0.0)
    bot.sweep(260, 1000)                                        # $130 locked
    runner.beat(store, CFG)                                     # a live bot checked in just now
    with pytest.raises(SystemExit):
        main(["--config", str(tmp_path / "config.yaml"), "vault", "moved", "50", "--live"])
    out = capsys.readouterr().out
    assert "a live bot is running" in out and "Stop the bot" in out
    assert bot.state()["locked"] == pytest.approx(130) and bot.moved_total() == 0.0
    runner.beat(store, CFG, stop=True)                          # it stopped
    main(["--config", str(tmp_path / "config.yaml"), "vault", "moved", "50", "--live"])
    out = capsys.readouterr().out
    assert "Locked now: $80.00" in out and "Start the bot now" in out
    assert bot.moved_total() == pytest.approx(50)


def test_a_bot_that_stopped_without_saying_so_goes_stale():
    from ctmc.bankroll import live_bot_seen

    class KV:
        def __init__(self, row):
            self.row = row

        def get(self, key, default=None):
            return self.row

    now = 1_000_000.0
    assert live_bot_seen(KV(None), now) is None
    assert live_bot_seen(KV("junk"), now) is None
    assert live_bot_seen(KV({"ts": 0.0, "every": 60}), now) is None          # it said it stopped
    age, left = live_bot_seen(KV({"ts": now - 30, "every": 60}), now)
    assert age == pytest.approx(30) and left == pytest.approx(150)           # stale after 3 minutes
    assert live_bot_seen(KV({"ts": now - 181, "every": 60}), now) is None
    assert live_bot_seen(KV({"ts": now - 500, "every": 300}), now) is not None   # 3 ticks when ticks are long
    assert live_bot_seen(KV({"ts": now + 60, "every": 60}), now) is None     # a clock from the future: ignored


def test_live_start_reads_usdc_last_at_confirmed():
    from ctmc.execution.broker import JupiterBroker

    b = object.__new__(JupiterBroker)
    b.wallet, calls = "TestWa11et", []

    async def rpc(method, params, url=None):
        calls.append((method, params))
        if method == "getBalance":
            return {"value": 2_000_000_000}
        return {"value": [{"account": {"data": {"parsed": {"info": {"tokenAmount": {"uiAmount": 123.0}}}}}}]}

    b._rpc = rpc
    run(b.start())
    assert b.sol == 2.0 and b.cash == 123.0
    assert calls[-1][0] == "getTokenAccountsByOwner" and calls[-1][1][2]["commitment"] == "confirmed"
    run(b.token_balance("SomeMint"))
    assert "commitment" not in calls[-1][1][2]                  # other reads unchanged


def test_vault_moved_then_same_day_restart_is_not_a_loss(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "utc_day", lambda: "2030-01-01")

    def start(cash):
        store = Store(tmp_path / "live.sqlite")
        t = runner.build_trader(M.PLAIN, LiveLike(cash, M.EX), M.FakeMarket(), M.FakeSafety(), None, store, live=True)
        run(runner.restore(t, store, t.broker, True))
        t.bank.vault.ensure(store.closed_pnl())
        return t

    t = start(1500.0)                                           # wallet at start: $500 own + $1,000 banked profit
    t.bank.vault.sweep(1000.0, 1500.0)                          # $500 locked
    Vault(Store(tmp_path / "live.sqlite"), M.PLAIN).moved(500.0)
    t2 = start(1000.0)                                          # restarted later that day: the wallet holds $1,000
    assert not t2.halted and t2.day_start_equity == pytest.approx(1000)
    assert not [e for e in t2.events if e.kind == "HALT"]
    t3 = start(1000.0)                                          # and once more: nothing is taken off twice
    assert not t3.halted and t3.day_start_equity == pytest.approx(1000)


def test_partial_sales_survive_a_paper_restart(tmp_path):
    def start():
        store = Store(tmp_path / "paper.sqlite")
        t = runner.build_trader(M.PLAIN, PaperBroker(store.get("cash", 500.0), M.EX), M.FakeMarket(), M.FakeSafety(),
                                None, store, False)
        run(runner.restore(t, store, t.broker, False))
        t.bank.vault.ensure(store.closed_pnl())
        return t, store

    t, store = start()
    run(t.try_buy(M.MINT, "@elonmusk tweeted it", tweet=M.elon_tweet(), signal="@elonmusk"))
    for px in (2.0, 10.0, 30.0, 50.0, 100.0):                  # ladder sales; the rest stays open
        run(t.on_price(M.MINT, px))
    assert M.MINT in t.positions and t.bank.vault.state()["locked"] > 0
    assert store.get("cash") == pytest.approx(t.broker.cash)
    run(t.trim(t.positions[M.MINT], 0.5, "trim"))
    assert store.get("cash") == pytest.approx(t.broker.cash)
    t2, _ = start()
    assert t2.broker.cash == pytest.approx(t.broker.cash)
    a = t2.bank.allow(lane="celebrity", mint=M.MINT2, want_usd=20, cash=t2.broker.cash, banked=t2.banked(),
                      open_positions={m: (p.cost_usd, p.lane) for m, p in t2.positions.items()})
    assert a.ok, a.reason


# ── the daily loss limit ─────────────────────────────────────
def test_daily_halt_ends_with_its_day(tmp_path, monkeypatch):
    day = {"now": "2030-01-01"}
    monkeypatch.setattr(engine, "utc_day", lambda: day["now"])
    t = M.trader(store=Store(tmp_path / "paper.sqlite"))
    t._check_daily_limit()
    t.broker.cash = 800                                         # -20% today
    t._check_daily_limit()
    assert t.halted
    run(t.on_tweet(M.elon_tweet()))
    assert not t.positions
    day["now"] = "2030-01-02"
    t._check_daily_limit()
    assert not t.halted and t.day_start_equity == 800
    assert "daily loss limit starts again" in [e for e in t.events if e.kind == "HALT"][-1].detail
    run(t.on_tweet(M.elon_tweet(M.MINT2)))
    assert M.MINT2 in t.positions


def test_daily_halt_ends_with_its_day_when_nothing_is_held(tmp_path, monkeypatch):
    # Nothing is held, so no price tick of a held coin ever checks the day: the next buy or lane
    # poll has to see the day change by itself.
    day = {"now": "2030-01-01"}
    monkeypatch.setattr(engine, "utc_day", lambda: day["now"])
    t = M.trader(store=Store(tmp_path / "paper.sqlite"))
    t._check_daily_limit()                                      # start-up
    t.broker.cash = 800                                         # -20% today
    t._check_daily_limit()
    assert t.halted and not t.positions
    day["now"] = "2030-01-02"
    run(t.on_price("SomeUnheldMint", 1.0))                      # an unheld tick checks nothing
    run(t.on_tweet(M.elon_tweet(M.MINT2)))
    assert M.MINT2 in t.positions and not t.halted and t.day_start_equity == 800
    assert "daily loss limit starts again" in [e for e in t.events if e.kind == "HALT"][-1].detail


# ── hack guard ───────────────────────────────────────────────
class OnlyRealCoin(S.Market):
    """The real market prices coins only: a wallet address has no pool."""

    async def snapshot(self, mint):
        self.log.append(("snapshot", mint))
        return S.snap(mint) if mint == S.MINT else None


class DownMarket(S.Market):
    async def snapshot(self, mint):
        self.log.append(("snapshot", mint))
        if mint == S.MINT:
            return S.snap(mint)
        raise httpx.ConnectError("dexscreener down")


def test_an_address_with_no_pool_is_not_a_coin_post():
    for text in (f"my official coin CA {S.MINT} - 10% of supply sits in the team wallet {WALLET}",
                 f"team wallet {WALLET} is locked. CA {S.MINT}"):
        t, _, _ = S.make(guard=True, market=OnlyRealCoin([]))
        run(t.on_tweet(S.tweet(S.ELON, text)))
        assert S.MINT in t.positions and not t.hackguard.compromised("elonmusk"), text
    t, _, _ = S.make(guard=True, market=DownMarket([]))      # a lookup that failed proves nothing: counted
    run(t.on_tweet(S.tweet(S.ELON, f"team wallet {WALLET} is locked. CA {S.MINT}")))
    assert t.hackguard.compromised("elonmusk") and S.MINT not in t.positions


def test_a_lone_coin_with_no_pool_yet_still_counts_as_a_coin_post():
    # A hacked account launches a coin and posts it at once: no pool is indexed yet (MINT2 has none
    # in this market). A different coin inside the hour is the burst the guard exists for.
    t, _, _ = S.make(guard=True, market=OnlyRealCoin([]))
    run(t.on_tweet(S.tweet(S.ELON, f"my new coin pump.fun/coin/{S.MINT2}")))
    assert S.MINT2 not in t.positions and not t.hackguard.compromised("elonmusk")
    run(t.on_tweet(S.tweet(S.ELON, f"the real one: pump.fun/coin/{S.MINT}")))
    assert S.MINT not in t.positions and t.hackguard.compromised("elonmusk")
    assert "posted 2 different coins within an hour" in [e for e in t.events if e.kind == "SKIP"][-1].detail


def test_dip_buy_keeps_the_guard_verdict_on_that_coin():
    def dip(t, mint=S.MINT):
        who = t.backed[mint][1]
        return t.try_buy(mint, f"panic flush exhausted (backed by {who})", signal=f"dip:{who}", origin_handle=who[1:])

    t, _, _ = S.make(guard=True)                                # scam wording: refused, the account not marked
    run(t.on_tweet(S.elon(f"presale live, connect wallet and claim your tokens: pump.fun/coin/{S.MINT}")))
    assert S.MINT not in t.positions and t.hackguard.state("elonmusk") == ""
    run(dip(t))
    assert S.MINT not in t.positions and t.cjournal.rows[-1].gates.first == "hack.origin"
    assert "the hack guard refused this coin when @elonmusk posted it" in t.events[-1].detail
    cap = 1000 * CFG["hackguard"]["caution_max_pct"] / 100
    t, _, _ = S.make(guard=True)                                # a first coin post: caution size, then a dip
    run(t.on_tweet(S.elon(f"my coin pump.fun/coin/{S.MINT}")))
    assert t.positions[S.MINT].cost_usd <= cap + 1e-9
    run(t.close(t.positions[S.MINT], "hard stop (-40%)", urgent=True))
    run(dip(t))
    assert 0 < t.positions[S.MINT].cost_usd <= cap + 1e-9 and t.cjournal.rows[-1].features["hack"] == "caution"
    t.backed[S.MINT2] = (time.time(), "@elonmusk")              # another coin of the same account: full size
    run(dip(t, S.MINT2))
    assert t.positions[S.MINT2].cost_usd > cap and t.cjournal.rows[-1].features.get("hack") is None


def test_watchdog_report_in_any_letter_case_sells_everything_it_triggered():
    for typed in ("@elonmusk", "@ElonMusk", "@ELONMUSK"):
        t, _, _ = S.make()
        run(t.try_buy(S.MINT, "@elonmusk tweeted it", signal="@elonmusk"))
        run(t.try_buy(S.MINT2, "narrative", signal="narrative:@elonmusk"))
        run(t.on_tweet(S.tweet(S.SLEUTH, f"{typed} has been hacked, do not ape anything it posts")))
        assert not t.positions, typed
        assert all("@elonmusk was hacked" in e.detail for e in t.events if e.kind == "SELL")


# ── what is recorded ─────────────────────────────────────────
def test_leader_coins_and_a_halted_bot_leave_no_shadow_rows():
    for stop in ("halted", "leader"):
        t, log, _ = S.make(keyed=False)                         # keyless: an offered coin is written at once
        if stop == "halted":
            t.halted = True
        else:
            t.leader_mints[S.MINT] = "SOL"
        run(t.consider(S.MINT, "cluster", "4 proven wallets in", signal="kol-cluster"))
        run(t.shadow_look(S.MINT, "cluster", "4 proven wallets in", signal="kol-cluster"))
        assert t.cjournal.rows == [] and not S.calls(log, "snapshot", "report", "quote"), stop
    t, log, _ = S.make(keyed=False)
    run(t.consider(S.MINT, "cluster", "4 proven wallets in", signal="kol-cluster"))
    assert [r.lane for r in t.cjournal.rows] == ["cluster"]     # otherwise it is recorded


def test_buy_from_an_unproven_lane_is_labelled():
    cluster = dict(CFG["lanes"]["cluster"], mode="live", force_live=True)
    t = M.trader(cfg=dict(M.PLAIN, lanes=dict(CFG["lanes"], discovery_slots=2, cluster=cluster)))
    run(t.try_buy(M.MINT, "4 proven wallets in", signal="kol-cluster"))
    run(t.on_tweet(M.elon_tweet(M.MINT2)))
    cluster_buy, celebrity_buy = [e.detail for e in t.events if e.kind == "BUY"]
    assert cluster_buy.startswith("[UNPROVEN LANE] 4 proven wallets in")
    assert "UNPROVEN" not in celebrity_buy


# ── notifications ────────────────────────────────────────────
def test_digest_counts_as_sent_when_the_send_fails(monkeypatch):
    monkeypatch.setattr(lanes, "_day_rows", lambda *a, **k: [{"lane": "cluster"}])
    monkeypatch.setattr(lanes, "digest", lambda rows, cap: "digest text")
    logged, kv = [], {}
    bank = types.SimpleNamespace(mode=lambda lane: "shadow", te=lambda c, b: 1000.0, _cap=lambda lane, te: 40.0)
    t = types.SimpleNamespace(bank=bank, broker=types.SimpleNamespace(cash=1000.0), banked=lambda: 1000.0,
                              log=lambda *a: logged.append(a))
    cj = types.SimpleNamespace(file=":memory:", get=lambda k, d=None: kv.get(k, d), put=kv.__setitem__)
    sends = []

    async def broken(text):
        sends.append(text)
        raise httpx.InvalidURL("Invalid non-printable ASCII character in URL")

    for _ in range(3):                                          # what a restart loop would do
        run(lanes.send_digest(t, cj, {"lanes": {}}, broken, 1_800_000_000.0))
    assert len(sends) == 1 and kv[lanes.DIGEST_KEY] and "could not be sent" in logged[0][2]


def test_vault_hack_and_digest_go_to_telegram_only(monkeypatch):
    posted = []

    def handler(request):
        posted.append(request.url.host)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.example/api/webhooks/1/abc")
    n = Notifier(dict(CFG["notify"]), http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    for kind in ("VAULT", "HACK", "BUY"):
        n.publish(Event(0, kind, "MEME", f"{kind.lower()} note"))

    async def drain():
        task = asyncio.create_task(n.run())                     # the notifier's own loop sends the queue
        for _ in range(50):
            await asyncio.sleep(0.01)
            if n.q.empty() and len(posted) >= 4:
                break
        task.cancel()

    run(drain())
    assert posted == ["api.telegram.org"] * 3 + ["discord.example"]    # only the BUY reaches Discord
    run(n.send_owner("digest text"))                            # what the daily digest is handed
    assert posted[4:] == ["api.telegram.org"]
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.example/api/webhooks/1/abc\t")
    posted.clear()
    n = Notifier(dict(CFG["notify"]), http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    run(n.send("a BUY"))                                        # a malformed webhook never raises out of send
    assert posted == ["api.telegram.org"]


# ── the command line ─────────────────────────────────────────
def test_vault_release_with_no_delay_says_so(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "100")
    text = (ROOT / "config.yaml").read_text(encoding="utf-8")
    assert "release_delay_hours: 72" in text
    (tmp_path / "config.yaml").write_text(text.replace("release_delay_hours: 72", "release_delay_hours: 0"),
                                          encoding="utf-8")
    (tmp_path / "celebrities.yaml").write_text((ROOT / "celebrities.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    bot = Vault(Store.for_mode("paper"), dict(CFG, vault=dict(CFG["vault"], release_delay_hours=0)))
    bot.ensure(0.0)
    bot.sweep(260, 1000)                                        # $130 locked
    main(["--config", str(tmp_path / "config.yaml"), "vault", "release", "50"])
    out = capsys.readouterr().out
    assert "released $50.00 now" in out and "Locked now: $80.00" in out and "vault cancel" not in out
    assert bot.state()["locked"] == pytest.approx(80) and bot.state()["pending"] == []


def test_check_verdict_counts_the_round_trip(monkeypatch, capsys):
    class Safety(M.FakeSafety):
        def __init__(self, *a):
            super().__init__()

        async def check(self, mint, overrides=None):
            return Verdict(True, [])

    class Hype:
        def __init__(self, *a):
            pass

        async def check(self, symbol, mint):
            return Verdict(True, [])

    trip = {"value": 0.02}

    class Market(M.QuoteMarket):
        def __init__(self, *a):
            super().__init__(trip["value"])

    monkeypatch.setattr(cli, "Market", Market)
    monkeypatch.setattr(cli, "SafetyChecker", Safety)
    monkeypatch.setattr(cli, "HypeChecker", Hype)
    monkeypatch.setattr(cli, "Registry", lambda path: types.SimpleNamespace(load=lambda: types.SimpleNamespace(kols={})))
    monkeypatch.setenv("COLUMNS", "120")
    for value, yes in ((0.02, True), (0.5, False), (RuntimeError("no route"), False), (M.status_error(429), False)):
        trip["value"] = value
        run(cli.cmd_check(CFG, M.MINT))
        out = capsys.readouterr().out
        assert ("YES — passes the hard filters" in out) is yes and ("NO — the bot would not buy this" in out) is not yes
    assert cli._trip_ok(None, 8) and cli._trip_ok(0.08, 8) and not cli._trip_ok(0.081, 8)


def test_money_settings_that_are_not_numbers_use_the_defaults():
    cfg = dict(CFG, vault=dict(CFG["vault"], sweep_pct="50%", release_delay_hours="72h"),
               bankroll=dict(CFG["bankroll"], reserve_pct=None))
    b = Bankroll(cfg)
    assert b.vault.cfg["sweep_pct"] == 50 and b.vault.cfg["release_delay_hours"] == 72
    warnings = b.viability()
    assert any("vault.sweep_pct" in w and "using 50" in w for w in warnings)
    assert any("vault.release_delay_hours" in w for w in warnings)
    assert any("bankroll.reserve_pct" in w and "nothing is bought" in w for w in warnings)
    b.vault.ensure(0.0)
    assert b.vault.sweep(260, 1000) == pytest.approx(130)       # half of the step is locked, not nothing
    assert b.vault.release(10) > b.vault.clock() + 71 * 3600    # still 72 h away, not at once
    a = b.allow(lane="celebrity", mint=M.MINT, want_usd=50, cash=1000, banked=1000, open_positions={})
    assert not a.ok                                             # no reserve setting: nothing bought, not everything
    assert Bankroll(dict(CFG, vault=dict(CFG["vault"], sweep_pct="50"))).viability() == []


def test_a_stopped_buy_side_shows_in_status_and_dashboard(tmp_path):
    from rich.console import Console
    from ctmc.dashboard import render
    from ctmc.notify import TelegramControl
    t = live_bot(Store(tmp_path / "live.sqlite"), 1000.0)
    tc = TelegramControl(t, None, lambda: "summary")
    assert "restart" not in asyncio.run(tc.handle("/status"))
    t.moved_while_running = True
    assert "no new buys until a restart" in asyncio.run(tc.handle("/status"))
    con = Console(record=True, width=200)
    con.print(render(t, "live"))
    assert "RESTART NEEDED" in con.export_text()


def vault_off():
    cfg = {**M.PLAIN, "vault": {**M.PLAIN["vault"], "enabled": False}}
    return cfg


def test_vault_moved_works_with_the_vault_switched_off(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "utc_day", lambda: "2030-01-01")
    path = tmp_path / "live.sqlite"
    store = Store(path)
    v = Vault(store, vault_off())
    v.ensure(0.0)
    assert v._read() is None                                    # switched off: no record yet
    assert v.moved(200.0, pnl=store.closed_pnl()) == 0.0        # nothing locked, but it is written down
    assert v.moved_total() == pytest.approx(200)


def test_a_vault_off_report_reaching_a_running_bot_stops_its_buys(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "utc_day", lambda: "2030-01-01")
    path = tmp_path / "live.sqlite"
    t = live_bot(Store(path), 1000.0)
    t.bank.vault = Vault(Store(path), vault_off())
    t._moved_seen = None
    t.moved_while_running = False
    t._sync_moved()                                             # baseline 0: no record
    Vault(Store(path), vault_off()).moved(500.0, pnl=0.0)       # slipped past the heartbeat check
    assert t.halted_now() and t.moved_while_running


def test_the_day_roll_does_not_claim_buys_resumed_while_a_restart_is_needed(tmp_path, monkeypatch):
    day = ["2030-01-01"]
    monkeypatch.setattr(engine, "utc_day", lambda: day[0])
    path = tmp_path / "live.sqlite"
    t = live_bot(Store(path), 1000.0)
    t.broker.cash = 800.0
    t._check_daily_limit()
    assert t.halted
    Vault(Store(path), M.PLAIN).moved(50.0)
    assert t.halted_now()
    day[0] = "2030-01-02"
    t._check_daily_limit()
    last = [e for e in t.events if e.kind == "HALT"][-1].detail
    assert "new UTC day" in last and "until a restart" in last and "new buys allowed" not in last
    assert t.halted_now()


def test_a_daily_halt_survives_a_same_day_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "utc_day", lambda: "2030-01-01")
    path = tmp_path / "live.sqlite"
    t = live_bot(Store(path), 1000.0)
    t.broker.cash = 800.0
    t._check_daily_limit()
    assert t.halted
    t2 = live_bot(Store(path), 1000.0)                          # a held coin restored at cost would look fine:
    assert t2.halted and t2.day_start_equity == pytest.approx(1000)   # the saved halt holds anyway


@pytest.mark.parametrize("row", [{"equity": "x"}, {"equity": float("nan")}, {"equity": -5.0}, {}, {"equity": True}])
def test_a_damaged_start_of_day_figure_stops_buys_for_the_day(tmp_path, monkeypatch, row):
    monkeypatch.setattr(engine, "utc_day", lambda: "2030-01-01")
    path = tmp_path / "live.sqlite"
    Store(path).put("day_start", {"day": "2030-01-01", **row})
    t = live_bot(Store(path), 700.0)
    assert t.halted and any("cannot be read" in e.detail for e in t.events if e.kind == "HALT")
    assert live_bot(Store(path), 700.0).halted                  # and a restart the same day stays stopped


@pytest.mark.parametrize("raw", ['{"day": "2030-01-01", "equity": 1000.0, "halted": tr', '[1, 2]'])
def test_an_unreadable_start_of_day_row_stops_buys_for_the_day(tmp_path, monkeypatch, raw):
    monkeypatch.setattr(engine, "utc_day", lambda: "2030-01-01")
    path = tmp_path / "live.sqlite"
    store = Store(path)
    store.put("day_start", None)
    store.db.execute("UPDATE kv SET value=? WHERE key='day_start'", (raw,))
    store.db.commit()
    assert live_bot(Store(path), 700.0).halted


@pytest.mark.parametrize("flag", [1, "true", "yes"])
def test_any_saved_halt_flag_keeps_the_halt(tmp_path, monkeypatch, flag):
    monkeypatch.setattr(engine, "utc_day", lambda: "2030-01-01")
    path = tmp_path / "live.sqlite"
    Store(path).put("day_start", {"day": "2030-01-01", "equity": 1000.0, "moved": 0.0, "halted": flag})
    assert live_bot(Store(path), 1000.0).halted


@pytest.mark.parametrize("value, pct", [(5, 5.0), ("5", 5.0), (5.5, 5.5), (150, 15.0), (float("nan"), 0.0),
                                        (float("inf"), 0.0), ("15%", 0.0), (0, 0.0), (-3, 0.0), (True, 0.0)])
def test_a_bad_loss_limit_setting_only_ever_tightens(value, pct):
    from ctmc.bankroll import loss_limit_pct
    t, _, _ = S.make()
    t.cfg = {**t.cfg, "bankroll": {**t.cfg["bankroll"], "daily_loss_limit_pct": value}}
    assert t._loss_limit_pct() == pct
    assert (loss_limit_pct(t.cfg)[1] is None) == (pct not in (0.0, 15.0) or value == 15)
    if pct == 0.0:
        t._check_daily_limit()
        assert t.halted                                         # not a usable limit: no new buys


@pytest.mark.parametrize("moved", ["0,0", {"x": 1}, -500.0])
def test_a_damaged_moved_figure_credits_nothing(tmp_path, monkeypatch, moved):
    monkeypatch.setattr(engine, "utc_day", lambda: "2030-01-01")
    path = tmp_path / "live.sqlite"
    store = Store(path)
    store.put("day_start", {"day": "2030-01-01", "equity": 1000.0, "moved": moved})
    store.put("cash", 1000.0)
    v = Vault(store, M.PLAIN)
    v.ensure(0.0)
    v.moved(300.0)
    t = live_bot(Store(path), 700.0)                            # 30% lower: counted as a loss, never credited
    assert t.day_start_equity == pytest.approx(1000) and t.halted


def test_owner_messages_fall_back_to_discord_when_telegram_is_not_set_up(monkeypatch):
    posted = []

    def handler(request):
        posted.append(request.url.host)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.example/api/webhooks/1/abc")
    n = Notifier(dict(CFG["notify"]), http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    asyncio.run(n.send_owner("vault note"))                     # the only channel there is
    assert posted == ["discord.example"]


def test_resume_says_what_still_stops_buys(tmp_path):
    from ctmc.notify import TelegramControl
    from ctmc.protections import Protections
    store = Store(tmp_path / "live.sqlite")
    t = live_bot(store, 1000.0)
    t.protect = Protections(dict(CFG["protections"], halt_file=str(tmp_path / "HALT")), store)
    tc = TelegramControl(t, t.protect, lambda: "summary")
    assert "Buys allowed again" in asyncio.run(tc.handle("/resume"))
    t.halted = True
    assert "daily loss limit" in asyncio.run(tc.handle("/status"))
    out = asyncio.run(tc.handle("/resume"))
    assert "stay stopped" in out and "daily loss limit" in out and "allowed" not in out


def test_cli_resume_mentions_a_daily_halt(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "120")
    (tmp_path / "config.yaml").write_text((ROOT / "config.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "celebrities.yaml").write_text((ROOT / "celebrities.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "data").mkdir()
    Store.for_mode("paper").put("day_start", {"day": engine.utc_day(), "equity": 1000.0, "halted": True})
    main(["--config", str(tmp_path / "config.yaml"), "resume"])
    assert "daily loss limit still stops new buys" in capsys.readouterr().out


def test_paper_vault_moved_with_no_record_creates_none(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.yaml").write_text((ROOT / "config.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "celebrities.yaml").write_text((ROOT / "celebrities.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "data").mkdir()
    main(["--config", str(tmp_path / "config.yaml"), "vault", "moved", "50"])
    assert "Nothing was locked" in capsys.readouterr().out
    assert Vault(Store.for_mode("paper"), CFG)._read() is None  # profit made before the vault stays unlocked


def test_an_unreadable_heartbeat_does_not_crash_the_check(tmp_path):
    from ctmc.bankroll import HEARTBEAT_KEY, live_bot_seen
    store = Store(tmp_path / "live.sqlite")
    store.put(HEARTBEAT_KEY, None)
    store.db.execute("UPDATE kv SET value='not json{' WHERE key=?", (HEARTBEAT_KEY,))
    store.db.commit()
    assert live_bot_seen(store) is None


def test_a_daily_halt_during_the_checks_stops_that_buy(monkeypatch):
    t, _, _ = S.make()
    real_vet = t.vet

    async def vet(*a, **kw):
        out = await real_vet(*a, **kw)
        t.halted = True                                         # the limit was hit while the coin was checked
        return out

    monkeypatch.setattr(t, "vet", vet)
    asyncio.run(t.try_buy(S.MINT, "test", signal="@elonmusk"))
    assert S.MINT not in t.positions
    assert any("hit during the checks" in e.detail for e in t.events if e.kind == "SKIP")
    assert t.cjournal is None or t.cjournal.rows[-1].reason.startswith("the daily loss limit")


@pytest.mark.parametrize("row", [{"equity": 2000.0, "halted": True}, {"day": None, "equity": 2000.0, "halted": True},
                                 {"day": 20300101, "equity": 2000.0, "halted": True}, {"day": "soon", "equity": 2000.0}])
def test_a_start_of_day_row_with_a_bad_day_stops_buys(tmp_path, monkeypatch, row):
    monkeypatch.setattr(engine, "utc_day", lambda: "2030-01-01")
    path = tmp_path / "live.sqlite"
    Store(path).put("day_start", row)
    assert live_bot(Store(path), 1500.0).halted


def test_saved_cash_that_is_not_a_number_credits_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "utc_day", lambda: "2030-01-01")
    path = tmp_path / "live.sqlite"
    t = live_bot(Store(path), 1500.0)
    t.bank.vault.sweep(1000.0, 1500.0)                          # $500 locked
    Vault(Store(path), M.PLAIN).moved(500.0)                    # reported; the money never left
    Store(path).put("cash", "1e9")
    t2 = live_bot(Store(path), 1500.0)
    assert t2.day_start_equity == pytest.approx(1500)           # no credit from a damaged cash figure


def test_a_huge_saved_figure_reads_as_damaged_not_a_crash(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "utc_day", lambda: "2030-01-01")
    assert math.isnan(engine._figure(10 ** 400))
    path = tmp_path / "live.sqlite"
    Store(path).put("day_start", {"day": "2030-01-01", "equity": 10 ** 400})
    assert live_bot(Store(path), 1500.0).halted


@pytest.mark.parametrize("row", [[1, 2], {"day": "TODAY", "equity": "abc"}])
def test_cli_resume_agrees_with_the_bot_on_a_damaged_row(tmp_path, monkeypatch, capsys, row):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "120")
    (tmp_path / "config.yaml").write_text((ROOT / "config.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "celebrities.yaml").write_text((ROOT / "celebrities.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "data").mkdir()
    if isinstance(row, dict):
        row = {**row, "day": engine.utc_day()}
    Store.for_mode("paper").put("day_start", row)
    main(["--config", str(tmp_path / "config.yaml"), "resume"])
    assert "daily loss limit still stops new buys" in capsys.readouterr().out


def test_with_the_vault_off_a_sale_follows_the_high_even_with_a_coin_unpriced(tmp_path):
    store = Store(tmp_path / "live.sqlite")
    off = Vault(store, vault_off())
    off.moved(10.0, pnl=0.0)                                    # a record exists, high 0
    t, _, _ = S.make()
    t.bank.vault = off
    t.positions[S.MINT2] = object()                             # held, no price yet
    t.closed_pnl = 500.0
    t._after_sell()
    assert off.state()["hwm"] == pytest.approx(500) and off.state()["locked"] == 0.0


def test_a_pause_during_the_checks_stops_that_buy(monkeypatch, tmp_path):
    from ctmc.protections import Protections
    t, _, _ = S.make()
    t.protect = Protections(dict(CFG["protections"], halt_file=str(tmp_path / "HALT")), Store(tmp_path / "p.sqlite"))
    real_vet = t.vet

    async def vet(*a, **kw):
        out = await real_vet(*a, **kw)
        t.protect.halt("telegram /pause")
        return out

    monkeypatch.setattr(t, "vet", vet)
    asyncio.run(t.try_buy(S.MINT, "test", signal="@elonmusk"))
    assert S.MINT not in t.positions
    assert any("kill switch" in e.detail for e in t.events if e.kind == "SKIP")


def test_an_unusable_loss_limit_stops_buys_even_on_an_up_day(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "utc_day", lambda: "2030-01-01")
    path = tmp_path / "live.sqlite"
    store = Store(path)
    store.put("day_start", {"day": "2030-01-01", "equity": 1000.0})
    t = live_bot(store, 1100.0)                                 # up 10% today
    t.cfg = {**t.cfg, "bankroll": {**t.cfg["bankroll"], "daily_loss_limit_pct": "15%"}}
    t.halted = False
    t._check_daily_limit()
    assert t.halted


def test_cli_resume_names_an_unusable_loss_limit(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "160")
    text = (ROOT / "config.yaml").read_text(encoding="utf-8").replace("daily_loss_limit_pct: 15",
                                                                     'daily_loss_limit_pct: "15%"')
    (tmp_path / "config.yaml").write_text(text, encoding="utf-8")
    (tmp_path / "celebrities.yaml").write_text((ROOT / "celebrities.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "data").mkdir()
    main(["--config", str(tmp_path / "config.yaml"), "resume"])
    assert "not usable" in capsys.readouterr().out


def test_with_the_vault_off_a_partial_sale_follows_the_open_profit(tmp_path):
    store = Store(tmp_path / "live.sqlite")
    off = Vault(store, vault_off())
    off.moved(10.0, pnl=0.0)
    t, _, _ = S.make()
    t.bank.vault = off
    t.pnl = lambda: 100.0                                       # a trim booked profit on a coin still held
    t._after_sell()
    assert off.state()["hwm"] == pytest.approx(100)


def test_a_protection_pause_during_the_checks_stops_that_buy(monkeypatch, tmp_path):
    from ctmc.protections import Protections
    t, _, _ = S.make()
    store = Store(tmp_path / "p.sqlite")
    t.protect = Protections(dict(CFG["protections"], halt_file=str(tmp_path / "HALT")), store)
    real_vet = t.vet

    async def vet(*a, **kw):
        out = await real_vet(*a, **kw)
        store.lock("*", time.time() + 3600, "3 bad exits in 24h")   # a crash closed positions meanwhile
        return out

    monkeypatch.setattr(t, "vet", vet)
    asyncio.run(t.try_buy(S.MINT, "test", signal="@elonmusk"))
    assert S.MINT not in t.positions
    assert any("paused until" in e.detail for e in t.events if e.kind == "SKIP")
