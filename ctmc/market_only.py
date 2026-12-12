"""Optional paper session with no social inputs or tracked traders."""
import copy
import time
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from ctmc.constants import USDC


def configure(cfg):
    if cfg.get("mode") != "paper":
        raise SystemExit("Market-only runs require paper mode")
    cfg = copy.deepcopy(cfg)
    cfg["market_only"] = True
    cfg["bankroll"]["starting_usd"] = 2000
    cfg["kol"].update(enabled=False, callers_from_registry=False)
    cfg["twitter"].update(source="off", exchange_handles=[])
    cfg["celebrities"] = []
    cfg["narrative"]["enabled"] = False
    cfg["postbuy"].update(grok_review=False, engagement_check=False, deletion_watch=False)
    cfg["hype"]["confirm_with_grok"] = False
    cfg["leader_feed"]["binance"] = False
    cfg["established"] = {name: cfg["leaders"].pop(name) for name in ("WIF", "FARTCOIN")
                           if name in cfg["leaders"]}
    cfg["checks"]["timeout_seconds"] = 16
    cfg["leader_guard"].update(enabled=True, required=list(cfg["leaders"]))
    cfg["monitor"].update(price_refresh_seconds=4, equity_snapshot_seconds=30)
    lanes = cfg["lanes"]
    for name in ("celebrity", "caller", "wallet", "dip", "narrative", "cluster", "other"):
        lanes[name]["mode"] = "off"
    # In this codebase live denotes the active lane in the current broker.
    # The discovery guard independently disables it under a real broker.
    lanes["trend"].update(mode="live", force_live=True, max_mcap_usd=99_999_999)
    lanes["established"] = dict(mode="live", discovery=True, force_live=True, risk_per_trade_pct=2,
                                max_position_pct=2, max_buys_per_day=2)
    lanes["migration"]["mode"] = "shadow"
    lanes.update(shadow_vet_spacing_s=20, shadow_max_wait_s=900, reserved_for_celebrity=0)
    cfg["journal"]["enabled"] = True
    return cfg


@contextmanager
def single_runner(path):
    """Hold a separate OS-backed SQLite lock while a runner owns this store."""
    Path(path).parent.mkdir(exist_ok=True, parents=True)
    db = sqlite3.connect(path, timeout=0)
    try:
        try:
            db.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError:
            raise SystemExit("Paper runner lock unavailable. Check for another running instance.") from None
        yield
    finally:
        db.close()


async def refresh_leaders(trader, market, now=None):
    """For stale or absent V3 ticks use a fresh 10-USDC indicative quote, never a wallet."""
    now = time.time() if now is None else now
    for mint, name in trader.leader_mints.items():
        history = trader.leaders.history.get(name)
        if history and now-history[-1][0] < 30:
            continue
        try:
            decimals = market.jupiter.decimals.get(mint)
            if decimals is None:
                token = await market.jupiter.token(mint)
                decimals = token.get("decimals")
                if type(decimals) is not int or not 0 <= decimals <= 18:
                    continue
                market.jupiter.decimals[mint] = decimals
            amount = await market.jupiter.quote(USDC, mint, 10_000_000)
            price = 10 * 10**decimals / amount
        except Exception as exc:
            trader._note_once("quote."+name, "Leader quote unavailable: "+type(exc).__name__)
            continue
        await trader.on_price(mint, price)


def health(trader):
    now = time.time()
    lanes = trader.leaders.history
    ages = {name: int(now-lanes[name][-1][0]) if lanes.get(name) else None
            for name in trader.leader_mints.values()}
    return {"ts": now, "paper": True, "x": False, "smart_wallets": False,
            "leaders_age_s": ages, "queue": trader.gate.pending if trader.gate else 0,
            "guard": trader.leaders.entries_blocked(), "open": len(trader.positions),
            "cash": trader.broker.cash, "halt": bool(trader.halted or trader.protect.halted())}
