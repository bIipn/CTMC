"""Wires feeds -> trader -> broker and keeps everything running at once."""
from __future__ import annotations

import asyncio
import contextlib
import os
import sqlite3

import httpx
from rich.console import Console
from rich.live import Live

from ctmc import report
from ctmc.bankroll import Bankroll, VaultError, beat
from ctmc.candidates import CandidateJournal
from ctmc.dashboard import render
from ctmc.notify import Notifier, TelegramControl
from ctmc.outcomes import OutcomeTracker
from ctmc.pacing import Budget, ShadowGate, limits
from ctmc.protections import Protections
from ctmc.signals.hackguard import HackGuard
from ctmc.signals.postbuy import PostBuyReview
from ctmc.storage import Store
from ctmc.data.market import Market, PriceFeed
from ctmc.feeds.cex import BinanceLeaders
from ctmc.feeds.pumpportal import PumpPortalStream
from ctmc.feeds.twitter import WebhookSource, make_source, resolve_ids
from ctmc.kol.registry import Registry
from ctmc.kol.signals import SmartMoney
from ctmc.kol.tracker import KolTracker
from ctmc.safety.checker import SafetyChecker
from ctmc.safety.rugwatch import RugWatch
from ctmc.signals.hype import HypeChecker
from ctmc.signals.narrative import Narrative
from ctmc.strategy.engine import Trader


def build_trader(cfg, broker, market, safety, hype, store, live: bool) -> Trader:
    """The one production constructor: the trader with its store and a vault kept in that store."""
    return Trader(cfg, broker, market, safety, hype, store=store, bank=Bankroll(cfg, store, live=live))


def require_persistent(trader: Trader) -> None:
    """Refuse to trade with the in-memory vault (tests only): locked profit would be forgotten."""
    if trader.bank is None or not trader.bank.persistent:
        raise SystemExit("ctmc: the vault has no database behind it (in-memory, for tests only), so locked "
                         "profit would be forgotten on restart. Not starting.")


async def run(cfg, live: bool, console: Console) -> None:
    store = Store.for_mode("live" if live else "paper")            # data/paper.sqlite or data/live.sqlite
    if not live:
        return await _run(cfg, live, console, store)
    try:
        return await _run(cfg, live, console, store)
    finally:                                                       # however it ends, start-up failures included,
        beat(store, cfg, stop=True)                                # the live bot is gone: `vault moved` may run


async def _run(cfg, live: bool, console: Console, store: Store) -> None:
    if live or cfg.get("mode") != "paper":
        raise SystemExit("Paper-only release. No wallet will be opened.")
    from ctmc.config import paper_config
    cfg = paper_config(cfg)
    market_only = cfg.get("market_only", False)
    if market_only and not os.environ.get("JUPITER_API_KEY"):
        raise SystemExit("Market-only paper discovery requires JUPITER_API_KEY")
    http = httpx.AsyncClient(timeout=10, limits=httpx.Limits(max_connections=60, max_keepalive_connections=20))
    market = Market(cfg.chain, http)
    mode = "live" if live else "paper"
    if live:
        from ctmc.execution.broker import JupiterBroker
        broker = JupiterBroker(cfg["execution"], http, store=store)   # the wallet is read just before the trader is built
        beat(store, cfg)                                           # from now on `vault moved --live` refuses
    else:
        from ctmc.execution.broker import PaperBroker
        broker = PaperBroker(store.get("cash", cfg.bankroll["starting_usd"]), cfg["execution"])

    if cfg["kol"].get("callers_from_registry", True):              # proven KOLs with X accounts become callers
        listed = {c["handle"].lower() for c in cfg["celebrities"]}
        reg0 = Registry(cfg["kol"].get("registry", "data/kols.json")).load()
        extra = [{"handle": k.x_handle, "id": "", "tier": "caller", "posts_coins": True, "keywords": []}
                 for k in sorted(reg0.tracked(cfg["kol"]), key=lambda k: -k.weight(cfg["kol"]))
                 if k.x_handle and k.role != "celebrity" and k.x_handle.lower() not in listed]
        cfg["celebrities"].extend(extra[: cfg["kol"].get("max_callers_from_registry", 300)])
    id_notes: list[str] = []
    for handle in cfg["twitter"].get("exchange_handles", []):
        cfg["celebrities"] = [c for c in cfg["celebrities"] if c["handle"].lower() != handle.lower()]
        cfg["celebrities"].append({"handle": handle, "tier": "exchange"})
    unresolved = [] if market_only else await resolve_ids(cfg["celebrities"], http, id_notes.append)   # fill + verify X user IDs
    hype = HypeChecker(cfg["hype"], http)
    safety = SafetyChecker(cfg["safety"], cfg["clusters"], http)
    if live:
        await broker.start()                                       # read the wallet (USDC last), then with no await
    trader = build_trader(cfg, broker, market, safety, hype, store, live)   # in between note the vault's moved-out
    trader._sync_moved()                                           # total: that read already lacks it
    require_persistent(trader)
    from ctmc.research import Research
    trader.research = Research(store)
    market.cap_observer = trader.research.mark
    trader.ready = False                                           # no buys until saved state is reconciled
    trader.protect = Protections(cfg["protections"], store)
    trader.postbuy = PostBuyReview(cfg["postbuy"], store, hype, http)
    trader.hackguard = HackGuard(cfg["hackguard"], store)
    notifier = Notifier(cfg["notify"], http)
    trader.notifier = notifier
    for note in id_notes:
        trader.log("KOL", "-", note)
    if unresolved:
        trader.log("HALT", "-", f"{len(unresolved)} celebrities have no X user ID yet (set X_BEARER_TOKEN to look them up, "
                                f"or fill celebrities.yaml): {', '.join('@' + h for h in unresolved[:8])}"
                                + (" …" if len(unresolved) > 8 else ""))

    tasks_extra: list = []
    # pacing: every market and safety request is counted; a "too many requests" answer pauses discovery
    keyed = bool(os.environ.get("JUPITER_API_KEY"))
    # Four GETs (metadata, price, buy and reverse quote) share a paced client with the price feed.
    cfg["checks"]["timeout_seconds"] = max(cfg["checks"]["timeout_seconds"], 9 if keyed else 16)
    budget = Budget(limits(cfg, keyed))
    backoff = cfg["lanes"]["backoff_seconds"]
    for client in (market, safety):
        client.on_call = budget.debit
        client.on_limit = lambda host: budget.pause(backoff)
    cjournal = None
    if (cfg.get("journal") or {}).get("enabled", True):
        try:
            cjournal = CandidateJournal.for_mode(mode, cfg)     # data/paper-candidates.sqlite or live-...
        except (sqlite3.Error, OSError) as exc:
            trader.log("KOL", "-", f"candidate journal unavailable ({exc.__class__.__name__}: {exc}) — "
                                   "nothing is recorded and shadow lanes check nothing")
    if cjournal is not None:
        trader.cjournal = cjournal
        trader.gate = ShadowGate(budget, cfg, keyed)
        tasks_extra.append(("outcomes", OutcomeTracker(cjournal, market.marks, cfg, budget).run))
        tasks_extra.append(("shadow checks", trader.shadow_worker))
    # lanes (WP8)
    from ctmc.lanes import banner, registry_count, start
    for line in banner(cfg, trader.bank, cjournal, 0 if market_only else registry_count(cfg), live, keyed):
        console.print(line, markup=False, emoji=False, highlight=False, soft_wrap=True)
    tasks_extra += start(trader, cjournal, http, budget, cfg, keyed, send=notifier.send_owner)   # Telegram only

    if cfg["rugwatch"].get("enabled", True):
        trader.rugwatch = RugWatch(cfg["rugwatch"], on_alert=lambda m, why: trader.on_rug_alert(m, why), http=http)
        tasks_extra.append(("rugwatch", trader.rugwatch.run))

    tracker = None
    if cfg["kol"].get("enabled", True):
        registry = Registry(cfg["kol"].get("registry", "data/kols.json")).load()
        tracker = KolTracker(registry, cfg["kol"], on_trade=lambda t: trader.on_kol_trade(t), http=http, store=store)
        trader.smart = SmartMoney(registry, tracker, cfg["kol"])
        tasks_extra.append(("kol wallets", tracker.run))
        n, watched = len(registry.tracked(cfg["kol"])), len(registry.wallets(cfg["kol"]))
        trader.log("KOL", "-", f"streaming {watched} wallets: {n} proven confirmers + fast-flippers as bait radar "
                               f"(registry: {len(registry.kols)})"
                   + ("" if watched else " — run `python -m ctmc kols import` and `kols discover` to fill it"))

    if market_only or cfg["narrative"].get("enabled", True):
        if not market_only:
            trader.narrative = Narrative(cfg["celebrities"], cfg["narrative"])
        if cfg["narrative"].get("new_token_stream", True):
            async def migrated(mint):
                await trader.consider(mint, "migration", "PumpPortal migration", signal="migration")
            stream = PumpPortalStream(on_new=trader.on_new_token, on_migration=migrated)
            tasks_extra.append(("pump.fun launches", stream.run))

    feed = PriceFeed(market, cfg.monitor["price_refresh_seconds"])
    cex = dict(cfg["leader_feed"].get("symbols") or {}) if cfg["leader_feed"].get("binance") else {}
    feed.watch.update(mint for name, mint in cfg.leaders.items() if name not in cex)   # Jupiter covers the rest
    if cex:
        async def leader_tick(name: str, px: float) -> None:
            await trader.on_price(cfg.leaders[name], px)
        tasks_extra.append(("binance leaders", BinanceLeaders(cex, leader_tick).run))
    trader.on_watch = feed.watch.add
    trader.on_unwatch = feed.watch.discard
    await restore(trader, store, broker, live)
    if live:
        beat(store, cfg)                                           # restoring can take a while: still here
    try:
        trader.bank.vault.ensure(store.closed_pnl())               # first run: nothing locked, high = profit so far
    except VaultError as exc:
        trader.log("HALT", "-", f"{exc} — no buys until it is fixed (python -m ctmc vault status"
                                f"{' --live' if live else ''})")
    for warning in trader.bank.viability():
        console.print(f"[yellow]warning:[/] {warning}")
        trader.log("HALT", "-", warning)
    source = None if market_only else make_source(cfg)
    feeds = (f"tweets: {'webhook :' + str(cfg.twitter['webhook_port']) if isinstance(source, WebhookSource) else 'X stream'}"
             f" · prices every {cfg.monitor['price_refresh_seconds']}s · flow every {cfg.monitor['metrics_refresh_seconds']}s"
             + (f" · {len(tracker.registry.wallets(cfg['kol']))} smart wallets live" if tracker else ""))

    if market_only:
        from ctmc.market_only import refresh_leaders, health
        feeds = "PAPER | Jupiter trends + migration research | X and wallet signals off"
        if not trader.gate:
            raise SystemExit("Market-only requires a writable candidate journal")

        async def heartbeat():
            while True:
                store.put("paper_health", health(trader))
                await asyncio.sleep(10)

        async def leader_fallback():
            await asyncio.sleep(4)
            while True:
                await refresh_leaders(trader, market)
                await asyncio.sleep(10)

        async def watch_established():
            while True:
                for symbol, mint in cfg["established"].items():
                    await trader.consider(mint, "established", f"{symbol} market activity check",
                                          signal="established", features={"watch": symbol})
                await asyncio.sleep(3600)

        tasks_extra.insert(0, ("established", watch_established))
        tasks_extra.extend([("health", heartbeat), ("leader quotes", leader_fallback)])
    else:
        tasks_extra.append(("tweets", lambda: source.run(trader.on_tweet)))

    async def metrics_loop() -> None:
        while True:
            held = list(trader.positions)
            backed = [m for m in trader.backed if m not in trader.positions][:10]
            if held or backed:
                for snap in (await market.snapshots(held + backed)).values():
                    await trader.on_metrics(snap)
            await trader.check_radar()
            await asyncio.sleep(cfg.monitor["metrics_refresh_seconds"])

    async def equity_loop() -> None:
        while True:
            trader._check_daily_limit()                            # the UTC day roll even with nothing held, and a
                                                                   # `vault moved` that slipped in (stops buys)
            if live:
                beat(store, cfg)                                   # a live bot is running: `vault moved --live` waits
            store.snapshot_equity(trader.equity(), broker.cash)
            await asyncio.sleep(cfg.monitor.get("equity_snapshot_seconds", 60))

    async def guarded(name: str, coro_fn) -> None:
        """A crashed feed restarts instead of killing the bot — with backoff, and the same
        error is logged once (not every few seconds, which would also spam your phone)."""
        delay, last = 3.0, ""
        while True:
            started = asyncio.get_running_loop().time()
            try:
                await coro_fn()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                msg = exc.__class__.__name__  # secrets may occur in HTTP exception URLs
                if asyncio.get_running_loop().time() - started > 60:
                    delay, last = 3.0, ""                     # it ran fine for a while: fresh start
                if msg != last:
                    trader.log("HALT", name, f"{msg} — retrying with backoff")
                    last = msg
                await asyncio.sleep(delay)
                delay = min(delay * 2, 300)

    async def ui_loop(live_ui: Live) -> None:
        while True:
            live_ui.update(render(trader, mode, feeds))
            await asyncio.sleep(0.5)

    with Live(render(trader, mode, feeds), console=console, refresh_per_second=4) as live_ui:
        tasks = [
            asyncio.create_task(guarded("prices", lambda: feed.run(trader.on_price))),
            asyncio.create_task(guarded("flow", metrics_loop)),
            *[asyncio.create_task(guarded(name, fn)) for name, fn in tasks_extra],
            asyncio.create_task(guarded("equity", equity_loop)),
            asyncio.create_task(guarded("alerts", notifier.run)),
            asyncio.create_task(guarded("telegram", TelegramControl(
                trader, trader.protect, lambda: report.text_summary(store), http).run)),
            asyncio.create_task(ui_loop(live_ui)),
        ]
        try:
            await asyncio.gather(*tasks)
        finally:
            for t in tasks:
                t.cancel()
            with contextlib.suppress(Exception):
                await http.aclose()
            if cjournal is not None:
                with contextlib.suppress(Exception):
                    cjournal.close()


async def restore(trader: Trader, store: Store, broker, live: bool) -> None:
    """Bring back open positions after a restart. Live: the chain wins over the database."""
    for p in store.open_positions():
        if live:
            try:
                held = await broker.token_balance(p.token)
            except Exception as exc:                               # can't verify -> keep, but say so
                trader.log("HALT", p.symbol, f"could not verify wallet balance on restart ({exc}) — keeping it")
                held = p.qty
            if held <= 0:
                store.close_position(p, "reconcile: no tokens left in the wallet (sold outside the bot?)")
                trader.log("HALT", p.symbol, "restart: position gone from the wallet — marked closed")
                continue
            if abs(held - p.qty) > 0.02 * max(p.qty, 1e-12):
                trader.log("HALT", p.symbol, f"restart: wallet holds {held:,.4f}, records said {p.qty:,.4f} — using the wallet")
                p.qty = held
                store.save_position(p)
        trader.positions[p.token] = p
        trader.on_watch(p.token)
        if trader.rugwatch:
            await trader.rugwatch.start(p.token, None)
    trader.seen = {tuple(x) for x in store.get("seen", [])}
    trader.closed_pnl = store.closed_pnl()
    trader._check_daily_limit()                                    # day start: kept from earlier today, else now
    if trader.positions:
        trader.log("KOL", "-", f"restored {len(trader.positions)} open position(s) from {store.path}")
    trader.ready = True
