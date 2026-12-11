"""The trading brain — event-driven, no timers deciding when to look.

  on_tweet       a watched celebrity posts -> (a) a coin in the tweet: verify, check, buy;
                 (b) any post: the celebrity is "hot", their words feed the narrative radar.
  on_kol_trade   a tracked KOL / celebrity wallet buys or sells -> size, enter radar
                 coins on a smart-money cluster, decode their sells into exit actions.
  on_new_token   a new pump.fun coin launches -> does its name fit a hot narrative?
  on_price       every price tick (about 1s) -> exit ladder, crash backstop, leader guard.
  on_metrics     every few seconds per held coin -> rug watch, volume death, sell pressure.

Rule profiles switch on market cap: EARLY (small caps, catching it before the millions:
smaller bets, early-coin thresholds) vs ESTABLISHED (the main rules).
"""
from __future__ import annotations

import asyncio
import math
import sqlite3
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone

import httpx

from ctmc.bankroll import REASONS, Bankroll, VaultError, lane_of
from ctmc.execution.broker import TradeError
from ctmc.feeds.twitter import CelebrityFilter, Tweet, extract_coins
from ctmc.models import PairSnapshot, Position, Verdict
from ctmc.signals.flow import FlowReader
from ctmc.signals.leader import LeaderGuard
from ctmc.strategy.ladder import ladder_sells

DIP_WINDOW_S = 72 * 3600          # a celebrity-backed coin may be re-entered on a dip this long


def utc_day() -> str:
    """Today's date in UTC: the daily loss limit restarts when it changes."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


@dataclass
class Event:
    ts: float
    kind: str        # BUY | SELL | SKIP | HALT | TWEET | KOL | RADAR | VAULT
    symbol: str
    detail: str
    pnl_usd: float = 0.0


@dataclass
class Trader:
    cfg: dict
    broker: object
    market: object
    safety: object
    hype: object = None
    rugwatch: object = None
    smart: object = None          # ctmc.kol.signals.SmartMoney
    narrative: object = None      # ctmc.signals.narrative.Narrative
    store: object = None          # ctmc.storage.Store — crash-safe state + journal
    protect: object = None        # ctmc.protections.Protections
    notifier: object = None       # ctmc.notify.Notifier
    postbuy: object = None        # ctmc.signals.postbuy.PostBuyReview
    hackguard: object = None      # ctmc.signals.hackguard.HackGuard
    ready: bool = True            # False until startup reconciliation finishes
    positions: dict[str, Position] = field(default_factory=dict)
    events: list[Event] = field(default_factory=list)
    halted: bool = False
    bank: Bankroll | None = None  # cap, reserve, vault, lanes; None -> in-memory vault (tests only)
    closed_pnl: float = 0.0       # result of every closed position (the store's total at start-up)

    def __post_init__(self) -> None:
        self.leaders = LeaderGuard(self.cfg["leader_guard"])
        self.leader_mints = {v: k for k, v in self.cfg["leaders"].items()}
        self.flow = FlowReader(self.cfg["flow"])
        self.celebs = CelebrityFilter(self.cfg["celebrities"], self.cfg["twitter"])
        self.day_start_equity = self.broker.cash
        self._day = ""                                    # UTC day the daily loss limit counts from
        if self.bank is None:
            self.bank = Bankroll(self.cfg, None)
        self.last_px: dict[str, float] = {}
        self.last_snap: dict[str, PairSnapshot] = {}
        self.backed: dict[str, tuple[float, str]] = {}   # mint -> (when, who) celebrity-backed coins
        self.seen: set[tuple[str, str]] = set()          # (tweet id, mint) already handled
        self.lock = asyncio.Lock()
        self._buying: set[str] = set()                    # mints with a buy in flight
        self._last_tick: dict[str, float] = {}            # mint -> last recorded price-path point
        self.blacklist: dict[str, tuple[float, str]] = {}  # mint -> (until, why): watchdog-flagged coins
        self.on_watch = lambda mint: None                 # wired to the price feed by the runner
        self.on_unwatch = lambda mint: None

    # ── bookkeeping ──────────────────────────────────────────
    def log(self, kind: str, symbol: str, detail: str, pnl: float = 0.0) -> None:
        ev = Event(time.time(), kind, symbol, detail, pnl)
        self.events.append(ev)
        del self.events[:-500]
        if self.store:
            self.store.event(ev.ts, kind, symbol, detail, pnl)
        if self.notifier:
            self.notifier.publish(ev)                     # queued; never blocks trading

    def equity(self) -> float:
        return self.broker.cash + sum(p.value(self.last_px.get(t, p.entry_price)) for t, p in self.positions.items())

    def _held_value(self, p: Position) -> float:
        """An open position at the lower of its cost or its market value (no price yet -> cost)."""
        return p.qty * min(self.last_px.get(p.token, p.entry_price), p.entry_price)

    def banked(self) -> float:
        """Cash plus every open position at the lower of cost or market: an unrealised gain never counts."""
        return self.broker.cash + sum(self._held_value(p) for p in self.positions.values())

    def pnl(self) -> float:
        """Banked profit of the bot's own trades. Deposits and withdrawals never enter it."""
        return self.closed_pnl + sum(p.realized_usd - p.fees_usd - p.cost_usd + self._held_value(p)
                                     for p in self.positions.values())

    def _after_sell(self) -> None:
        """After a sell: lock part of a new profit high in the vault. Needs a price for every open
        position; without one it waits for the next sell. Never raises."""
        if any(m not in self.last_px for m in self.positions):
            return
        vault = self.bank.vault
        try:
            free = max(0.0, self.broker.cash - vault.state()["locked"])
        except VaultError:
            return                                        # buys are already stopped; a sell never fails on it
        lock = vault.sweep(self.pnl(), free)
        if lock <= 0:
            return
        try:
            locked = vault.state()["locked"]
        except VaultError:
            return
        te = max(0.0, self.banked() - locked)
        hint = (f" · move ${lock:,.2f} out of the trading wallet, then run: python -m ctmc vault moved {lock:.2f} --live"
                if self.bank.live else "")
        self.log("VAULT", "-", f"locked ${lock:,.2f} of new profit · vault ${locked:,.2f} · tradable ${te:,.2f}{hint}")

    def _roll_day(self) -> None:
        """The daily loss limit counts from the equity at the first check of each UTC day. The
        figure is saved, so a restart on the same day keeps it."""
        today = utc_day()
        if today == self._day:
            return
        first, self._day = not self._day, today
        if first and self.store:
            try:
                saved = self.store.get("day_start", None)
                equity = float(saved["equity"]) if isinstance(saved, dict) and saved.get("day") == today else 0.0
            except (KeyError, TypeError, ValueError, sqlite3.Error):
                equity = 0.0                              # unreadable: the day starts afresh, as before
            if math.isfinite(equity) and equity > 0:
                self.day_start_equity = equity
                return
        self.day_start_equity = self.equity()
        if self.store:
            self.store.put("day_start", {"day": today, "equity": self.day_start_equity})

    def _back(self, mint: str, who: str) -> None:
        """Remember a celebrity-backed coin for dip re-entry; forget those past the dip window."""
        now = time.time()
        for m in [m for m, (when, _) in self.backed.items() if now - when >= DIP_WINDOW_S]:
            del self.backed[m]
        self.backed[mint] = (now, who)

    def _check_daily_limit(self) -> None:
        self._roll_day()
        dd = (self.equity() / self.day_start_equity - 1) * 100 if self.day_start_equity else 0
        if not self.halted and dd <= -self.cfg["bankroll"]["daily_loss_limit_pct"]:
            self.halted = True
            self.log("HALT", "-", f"daily loss limit hit ({dd:.1f}%) — no new buys today")

    # ── profiles ─────────────────────────────────────────────
    def profile_for(self, s: PairSnapshot) -> tuple[str, dict]:
        early = (self.cfg.get("profiles") or {}).get("early")
        if early and s.market_cap and early.get("min_mcap_usd", 0) <= s.market_cap <= early.get("max_mcap_usd", 0):
            return "early", early
        return "established", {}

    # ── 1. tweets ────────────────────────────────────────────
    async def on_tweet(self, t: Tweet) -> None:
        ok, why = self.celebs.accept(t)
        if not ok:
            return
        who = f"@{t.handle}"
        tier = self.celebs.tier_of(t.handle)
        if self.hackguard and tier != "watchdog" and self.hackguard.admission(t.handle, t.text):
            await self.account_compromised(t.handle, "the account itself said it was hacked / the coin is fake")
            return
        coins = extract_coins(t.text)
        if tier == "watchdog":
            await self.on_watchdog(t, coins)
            return
        if self.narrative and tier == "celebrity":           # narratives come from celebrities, not callers
            words = self.narrative.on_tweet(t.handle, t.text)
            if words and self.cfg.get("narrative", {}).get("search_on_tweet", True):
                asyncio.create_task(self.scan_narrative(words, t.handle))
        if not coins:
            if self.narrative:
                self.log("TWEET", who, f"no coin in post — watching for coins named: {', '.join(self.narrative.hot.get(t.handle, (0, set()))[1]) or '-'}")
            return
        self.log("TWEET", who, (t.text[:90] + "…") if len(t.text) > 90 else t.text)

        targets = list(coins.mints)
        for ticker in coins.tickers:
            if targets:
                break  # an explicit address always beats a ticker
            snap = await self.market.search_ticker(ticker, self.cfg["twitter"]["ticker_min_liquidity_usd"])
            if snap:
                targets.append(snap.token)
            else:
                self.log("SKIP", f"${ticker}", "ticker is ambiguous or too small to trust — needs a contract address")
        for mint in targets[:2]:
            if (t.id, mint) in self.seen:
                continue
            self.seen.add((t.id, mint))
            if self.store:
                self.store.put("seen", [list(x) for x in list(self.seen)[-1000:]])
            self._back(mint, who)
            verb = "tweeted it" if tier == "celebrity" else "called it"
            await self.try_buy(mint, reason=f"{who} {verb}", tweet=t, signal=who, tier=tier)
            if self.hackguard:
                self.hackguard.record_coin_post(t.handle, mint)      # after the check: bursts need history

    async def account_compromised(self, handle: str, why: str) -> None:
        """Hacked account: block it and dump everything that came from its posts."""
        who = f"@{handle}"
        if self.hackguard:
            self.hackguard.mark_compromised(handle, why)
        self.log("HALT", who, f"looks hacked ({why}) — blocking it and selling everything it triggered")
        for p in [p for p in self.positions.values() if p.signal == who]:
            await self.close(p, f"RUG ALERT — {who} was hacked ({why})", urgent=True)

    async def on_watchdog(self, t: Tweet, coins) -> None:
        """Scam hunters (ZachXBT, Bubblemaps, ...): a coin they flag is sold and banned."""
        import re as _re
        who, now = f"@{t.handle}", time.time()
        if "hack" in t.text.lower():
            watched = {h.lower() for h in self.celebs.tiers}
            for m in _re.findall(r"@([A-Za-z0-9_]{1,15})", t.text):
                if m.lower() in watched and self.celebs.tier_of(m) != "watchdog":
                    await self.account_compromised(m, f"{who} reported it hacked")
        held = {p.symbol.upper(): p.token for p in self.positions.values()}
        hits = set(coins.mints) | {held[tk] for tk in coins.tickers if tk in held}
        if not hits:
            return
        self.log("TWEET", who, "watchdog: " + ((t.text[:90] + "…") if len(t.text) > 90 else t.text))
        days = self.cfg.get("hackguard", {}).get("watchdog_ban_days", 7)
        for mint in hits:
            self.blacklist[mint] = (now + days * 86400, f"flagged by {who}")
            if self.store:
                self.store.lock(f"mint:{mint}", now + days * 86400, f"flagged by watchdog {who}")
            if self.narrative:
                self.narrative.radar.pop(mint, None)
            pos = self.positions.get(mint)
            if pos:
                await self.close(pos, f"RUG ALERT — watchdog {who} flagged this coin", urgent=True)

    # ── narrative radar ──────────────────────────────────────
    async def scan_narrative(self, words: list[str], handle: str) -> None:
        """Search DEXes for coins named after what a celebrity just said."""
        search = getattr(self.market, "search_name", None)
        if not search:
            return
        for w in words[:3]:
            try:
                found = await search(w)
            except Exception:
                continue
            for s in found:
                self._radar_add(s.token, s.name or s.symbol, s.symbol,
                                s.created_at_ms / 1000 if s.created_at_ms else None, "dex search")

    async def on_new_token(self, tok) -> None:
        """PumpPortal: a coin just launched on pump.fun."""
        if self.narrative:
            self._radar_add(tok.mint, tok.name, tok.symbol, tok.ts, "new launch")

    def _radar_add(self, mint: str, name: str, symbol: str, created: float | None, source: str) -> None:
        if not self.narrative or mint in self.narrative.radar:
            return
        coin = self.narrative.consider(mint, name, symbol, created, source)
        if coin:
            self.log("RADAR", symbol or mint[:6],
                     f"fits @{coin.handle}'s '{coin.keyword}' narrative ({source}) — waiting for smart money")

    async def check_radar(self) -> None:
        """Buy a radar coin once proven wallets cluster into it."""
        if not (self.narrative and self.smart):
            return
        for mint, coin in list(self.narrative.radar.items()):
            if mint in self.positions or mint in self._buying:
                continue
            c = self.smart.cluster(mint)
            if self.smart.is_cluster(c):
                self.narrative.radar.pop(mint, None)
                await self.try_buy(mint, reason=f"@{coin.handle} '{coin.keyword}' narrative + {c.describe()}",
                                   signal=f"narrative:@{coin.handle}")

    # ── 2. smart-money wallets ───────────────────────────────
    async def on_kol_trade(self, t) -> None:
        kol, sym = t.kol, (self.last_snap[t.mint].symbol if t.mint in self.last_snap else t.mint[:6])
        if t.side == "buy":
            if t.mint in self.positions and self.smart:
                self.smart.joined(t.mint, t.wallet, kol)
                if kol.weight(self.smart.r) > 0:                 # flippers are recorded, not announced
                    self.log("KOL", sym, f"{kol.name} [{kol.tier(self.smart.r)}] bought in — smart money adding")
                return
            if kol.role == "celebrity":
                self._back(t.mint, kol.name)
                await self.try_buy(t.mint, reason=f"{kol.name}'s own wallet bought it", signal=f"wallet:{kol.name}")
                return
            if self.narrative and t.mint in self.narrative.radar:
                await self.check_radar()
            elif self.smart and self.cfg.get("kol", {}).get("allow_cluster_entries_without_celebrity"):
                c = self.smart.cluster(t.mint)
                if self.smart.is_cluster(c):
                    await self.try_buy(t.mint, reason=f"smart-money cluster: {c.describe()}", signal="kol-cluster")
            return

        pos = self.positions.get(t.mint)
        if not pos or not self.smart:
            return
        call = self.smart.decode_sell(t)
        if call.action != "ignore" or kol.weight(self.smart.r) > 0:
            self.log("KOL", pos.symbol, f"{call.action.upper()}: {call.reason}")
        if call.action == "urgent":
            await self.close(pos, f"smart money: {call.reason}", urgent=True)
        elif call.action == "exit":
            await self.close(pos, f"smart money: {call.reason}", urgent=True)
        elif call.action == "trim":
            await self.trim(pos, 0.5, f"smart money: {call.reason}")

    # ── 3. checks & buying ───────────────────────────────────
    async def _round_trip(self, mint: str, usd: float):
        """Quote buy -> sell at `usd`: catches honeypots and hidden taxes before buying."""
        fn = getattr(self.market, "round_trip", None)
        if not fn or not self.cfg["checks"].get("round_trip", True):
            return None
        return await fn(mint, usd)

    async def _confluence(self, mint: str):
        if not self.smart:
            return None
        try:
            return await asyncio.wait_for(self.smart.confluence(mint),
                                          self.cfg["checks"]["timeout_seconds"] * 0.75)
        except Exception:
            return None

    async def vet(self, mint: str, lane: str = "celebrity",
                  want_usd: float | None = None) -> tuple[Verdict, PairSnapshot | None, object, str]:
        """Market, safety, smart money and bubble map — in parallel, under one time budget.
        The buy-then-sell quote is taken once, at `want_usd` (the lane's base order) when given,
        else at `checks.round_trip_usd`; its cost and size ride on the verdict (`trip`, `trip_usd`)."""
        budget = self.cfg["checks"]["timeout_seconds"]
        quote_usd = want_usd if want_usd is not None else self.cfg["checks"].get("round_trip_usd", 50)
        started = time.monotonic()
        try:
            snap, rep, conf, trip = await asyncio.wait_for(asyncio.gather(
                self.market.snapshot(mint), self.safety.report(mint), self._confluence(mint),
                self._round_trip(mint, quote_usd), return_exceptions=True), budget)
        except asyncio.TimeoutError:
            return Verdict(False, [f"checks took over {budget}s — skipped"]), None, None, ""
        conf = None if isinstance(conf, Exception) else conf
        if isinstance(snap, Exception) or snap is None:
            return Verdict(False, ["no tradable pool found"]), None, conf, ""
        if isinstance(rep, Exception):
            return Verdict(False, [f"rugcheck unavailable ({rep.__class__.__name__}) — fail closed"]), snap, conf, ""
        if hasattr(self.safety, "last_report"):
            self.safety.last_report[mint] = rep

        name, prof = self.profile_for(snap)
        quoted = isinstance(trip, (int, float)) and not isinstance(trip, bool)

        def out(v: Verdict) -> tuple[Verdict, PairSnapshot, object, str]:
            if quoted:                                    # the quote travels with every answer
                v = replace(v, trip=float(trip), trip_usd=float(quote_usd))
            return v, snap, conf, name

        u = self.passes_universe(snap, prof.get("universe"))
        if not u:
            return out(u)
        max_trip = self.cfg["checks"].get("max_round_trip_cost_pct", 15)
        if isinstance(trip, httpx.HTTPStatusError) and trip.response.status_code == 429:
            return out(Verdict(False, ["quote rate-limited — skipped"], codes=["trip.rate_limited"]))
        if isinstance(trip, Exception):
            return out(Verdict(False, [f"no sell route on Jupiter — possible honeypot ({trip.__class__.__name__})"],
                               codes=["trip.no_route"]))
        if quoted and trip * 100 > max_trip:
            return out(Verdict(False, [f"buy-then-sell round trip loses {trip * 100:.1f}% (tax, fees or impact) > {max_trip}%"],
                               codes=["trip.cost"]))
        overrides = {**(prof.get("safety") or {}), **({"lp_exempt_market_types": prof["lp_exempt_market_types"]}
                                                        if prof.get("lp_exempt_market_types") else {})}
        parser_error = Verdict(False, ["safety parser error — fail closed"], codes=["safety.parser"])
        try:
            v = self.safety.evaluate_solana(rep, overrides)
        except Exception:
            return out(parser_error)
        if not v:
            return out(v)
        try:
            remaining = max(0.5, budget - (time.monotonic() - started))
            cv = await asyncio.wait_for(self.safety.clusters_check(rep), remaining)
        except asyncio.TimeoutError:
            return out(Verdict(False, ["bubble-map check ran out of time — skipped"]))
        except Exception:
            return out(parser_error)
        if not cv:
            return out(cv)
        if self.hype is not None and self.cfg["hype"].get("confirm_with_grok"):
            h = await self.hype.check(snap.symbol, mint)
            if not h:
                return out(h)
        return out(Verdict(True, v.reasons + cv.reasons, facts=dict(v.facts)))

    def passes_universe(self, s: PairSnapshot, overrides: dict | None = None) -> Verdict:
        u, why = {**self.cfg["universe"], **(overrides or {})}, []
        if s.liquidity_usd < u["min_liquidity_usd"]:
            why.append(f"liquidity ${s.liquidity_usd:,.0f} (all pools) too thin")
        if s.volume_h1 < u["min_volume_1h_usd"]:
            why.append(f"1h volume ${s.volume_h1:,.0f} too low")
        if s.age_minutes < u.get("min_pair_age_minutes", 0):
            why.append(f"pool only {s.age_minutes:.0f} min old")
        ratio = s.market_cap / s.liquidity_usd if s.liquidity_usd else float("inf")
        if s.market_cap and ratio > u.get("max_mcap_to_liquidity", float("inf")):
            why.append(f"market cap is {ratio:.0f}x its liquidity — too thin to exit")
        return Verdict(not why, why)

    def cost_viable_size(self, size: float, trip: float | None, equity: float,
                         ceiling: float | None = None) -> tuple[float, str]:
        """Fees + slippage must not eat the trade. Fixed network fees hurt small positions most:
        cost% = (fee per tx x expected txs) / size + round-trip slippage%. Too high -> raise the size
        (up to `ceiling`; without one, the max position cap and free cash) or skip."""
        c, ex, b = self.cfg["checks"], self.cfg["execution"], self.cfg["bankroll"]
        fixed = ex.get("network_fee_usd", 0.20) * c.get("expected_transactions", 4)
        rt = trip if trip is not None else c.get("assumed_round_trip_pct", 3) / 100
        cap = c.get("max_total_cost_pct", 8) / 100
        if rt >= cap:
            return 0.0, f"slippage alone costs {rt:.1%} round trip — over the {cap:.0%} cost cap"
        if fixed / size + rt <= cap:
            return size, ""
        need = fixed / (cap - rt)
        room = ceiling if ceiling is not None else min(equity * b.get("max_position_pct", 15) / 100,
                                                       self.broker.cash - equity * b["reserve_pct"] / 100)
        if need <= room:
            return need, f"raised to ${need:,.0f} so fees + slippage stay under {cap:.0%}"
        return 0.0, f"fees + slippage would eat {fixed / size + rt:.0%} of a ${size:,.0f} position — skipped"

    def lateness_scale(self, s: PairSnapshot) -> tuple[float, str]:
        """Already pumped hard before we saw it? Bet smaller — the easy money may be gone."""
        c = self.cfg["checks"]
        if s.change_h1 >= c.get("very_late_pump_pct_1h", 1000):
            return 0.25, f"already +{s.change_h1:.0f}% this hour → quarter size"
        if s.change_h1 >= c.get("late_pump_pct_1h", 300):
            return 0.5, f"already +{s.change_h1:.0f}% this hour → half size"
        return 1.0, ""

    async def try_buy(self, mint: str, reason: str, tweet: Tweet | None = None, signal: str = "",
                      tier: str = "celebrity") -> None:
        if self.halted or mint in self.positions or mint in self.leader_mints or mint in self._buying:
            return
        if not self.ready:
            self.log("SKIP", mint[:6], "still starting up (reconciling saved positions) — not buying yet")
            return
        banned = self.blacklist.get(mint)
        if banned and banned[0] > time.time():
            self.log("SKIP", mint[:6], f"banned: {banned[1]}")
            return
        lane = lane_of(signal, tier)
        if self.bank.mode(lane) != "live":
            return                                        # off: ignored; shadow: recorded only, never bought here
        gate_scale, gate_note = 1.0, ""
        if self.protect:
            gate = self.protect.check_entry(mint, signal)
            if not gate.ok:
                self.log("SKIP", mint[:6], gate.reason)
                return
            gate_scale, gate_note = gate.scale, gate.reason
        if self.cfg["leader_guard"].get("enabled", True) and self.leaders.entries_blocked():
            lead, chg = self.leaders.worst()
            why = "leader prices stale — guard is blind" if self.leaders.stale() else f"leaders falling ({lead} {chg:+.1f}%)"
            self.log("SKIP", mint[:6], f"{why} — not buying into that")
            return
        self._buying.add(mint)
        try:
            want_usd = self.bank.quote_size(lane, self.broker.cash, self.banked())   # the quote bounds the order
            verdict, snap, conf, profile = await self.vet(mint, lane, want_usd)
            sym = snap.symbol if snap else mint[:6]
            if not verdict:
                self.log("SKIP", sym, "; ".join(verdict.reasons[:3]))
                return
            if self.smart:
                objection = self.smart.entry_warning(mint, snap.change_m5)
                if objection:
                    self.log("SKIP", sym, objection)
                    return
            hack_scale, hack_note, caution = 1.0, "", False
            if self.hackguard and tweet is not None:
                hv = self.hackguard.assess(tweet.handle, tweet.text, mint, self.celebs.posts_coins(tweet.handle),
                                           snap.age_minutes if snap.created_at_ms else None)
                if hv.level == "block":
                    self.log("SKIP", sym, "possible hacked account: " + "; ".join(hv.reasons))
                    return
                if hv.level == "caution":
                    hack_scale, hack_note = hv.scale, "hack caution, quarter size: " + "; ".join(hv.reasons)
                    caution = True
            caller_scale, caller_note = 1.0, ""
            if tier == "caller":
                if not self.smart:
                    self.log("SKIP", sym, "caller posts need the smart-money layer to confirm them")
                    return
                ok, caller_scale, caller_note = await self.smart.caller_check(tweet.handle if tweet else "", mint)
                if not ok:
                    self.log("SKIP", sym, caller_note)
                    return
            prof = (self.cfg.get("profiles") or {}).get(profile) or {}
            mult = self.smart.size_multiplier(conf) if (self.smart and conf) else 1.0
            late, late_note = self.lateness_scale(snap)
            mult *= late * gate_scale * hack_scale * caller_scale
            async with self.lock:
                if mint in self.positions:
                    return
                cash, banked = self.broker.cash, self.banked()
                te = self.bank.te(cash, banked)
                risk = self.bank.risk_pct(lane, prof.get("risk_per_trade_pct"))
                a = self.bank.allow(lane=lane, mint=mint, want_usd=te * risk / 100 * mult, cash=cash, banked=banked,
                                    open_positions={m: (p.cost_usd, p.lane) for m, p in self.positions.items()},
                                    caution=caution)
                if not a.ok:
                    self.log("SKIP", sym, REASONS.get(a.reason, a.reason))
                    return
                quote = verdict.trip_usd if verdict.trip is not None and verdict.trip_usd > 0 else math.inf
                size, cost_note = self.cost_viable_size(a.size, verdict.trip, te, ceiling=min(a.ceiling, quote))
                if size > quote:                          # never more than the size the cost was quoted at
                    size, cost_note = self.cost_viable_size(quote, verdict.trip, te, ceiling=quote)
                if size <= 0:
                    self.log("SKIP", sym, cost_note)
                    return
                try:
                    fill = await self.broker.buy(mint, size, snap.price_usd, snap.liquidity_usd)
                except TradeError as exc:
                    self.log("SKIP", sym, f"buy failed: {exc}")
                    return
                pos = Position(mint, sym, fill.price, fill.qty, fill.usd, source=reason)
                pos.profile, pos.signal, pos.lane = profile, signal, lane
                pos.quoted_trip_pct = verdict.trip * 100 if verdict.trip is not None else None
                pos.fees_usd = getattr(fill, "fee_usd", 0.0)
                pos.entry_latency_s = round(time.time() - tweet.created_at, 2) if tweet else None
                self.positions[mint] = pos
                self.last_px[mint] = snap.price_usd
                self.last_snap[mint] = snap
                if self.store:
                    self.store.fill(mint, sym, "buy", fill.qty, fill.usd, fill.price, fill.impact_pct,
                                    getattr(fill, "signature", ""), reason)
                    self.store.save_position(pos)
                self.bank.note_buy(lane)
        finally:
            self._buying.discard(mint)
        lag = f" · {time.time() - tweet.created_at:.1f}s after the tweet" if tweet else ""
        mcap = f" · mcap ${snap.market_cap:,.0f} ({profile})" if snap.market_cap else ""
        smart = f" · {conf.describe()}" if conf is not None else ""
        if self.smart:
            smart += f" · {self.smart.consensus(mint).describe()}"
        notes = "".join(f" · {n}" for n in (late_note, gate_note, cost_note, hack_note, caller_note) if n)
        self.log("BUY", sym, f"{reason} — ${fill.usd:,.0f} @ {fill.price:.6g}, impact {fill.impact_pct:.2f}%"
                             f"{lag}{mcap}{smart}{notes} · size x{mult:.2g}")
        self.on_watch(mint)
        if self.store:
            self.store.put("cash", self.broker.cash)
        if self.postbuy:
            asyncio.create_task(self.postbuy.run(self, pos, tweet))
        if self.smart:
            self.smart.opened(mint, conf)
        if self.rugwatch:
            report = getattr(self.safety, "last_report", {}).get(mint)
            asyncio.create_task(self.rugwatch.start(mint, report))

    # ── 4. prices ────────────────────────────────────────────
    async def on_price(self, mint: str, px: float) -> None:
        if mint in self.leader_mints:
            self.leaders.update(self.leader_mints[mint], px)
            if self.leader_mints[mint] == "SOL" and hasattr(self.broker, "sol_usd"):
                self.broker.sol_usd = px                      # live fee accounting in USD
            if self.cfg["leader_guard"].get("enabled", True) and self.leaders.risk_off() and self.positions:
                lead, chg = self.leaders.worst()
                for p in list(self.positions.values()):
                    await self.close(p, f"leader {lead} {chg:+.1f}% — out before the followers dump", urgent=True)
            return
        self.last_px[mint] = px
        pos = self.positions.get(mint)
        if not pos:
            return
        pos.peak_price = max(pos.peak_price, px)
        ex = self.cfg["exits"]
        liq = self.last_snap[mint].liquidity_usd if mint in self.last_snap else 0
        if self.store and time.time() - self._last_tick.get(mint, 0) >= 10:     # price path for the time machine
            self._last_tick[mint] = time.time()
            self.store.tick(mint, px)

        async with self.lock:
            if mint not in self.positions:
                return
            for s in ladder_sells(pos, px, ex):
                if s.skip:                                    # rung reached, sale not worth the fee
                    pos.ladder_hits.append(s.rung)
                    self.log("KOL", pos.symbol, s.reason)
                    continue
                qty = min(s.qty, pos.qty)
                if qty <= 0:
                    break
                try:
                    fill = await self.broker.sell(mint, qty, px, liq)
                except TradeError as exc:
                    self.log("HALT", pos.symbol, f"ladder sell failed: {exc}")
                    break
                pos.qty -= qty
                pos.realized_usd += -fill.usd
                pos.fees_usd += getattr(fill, "fee_usd", 0.0)
                pos.initial_taken |= s.initial
                if s.rung:
                    pos.ladder_hits.append(s.rung)
                if self.store:
                    self.store.fill(mint, pos.symbol, "sell", qty, -fill.usd, fill.price, fill.impact_pct,
                                    getattr(fill, "signature", ""), s.reason)
                    self.store.save_position(pos)
                if not (s.closes or pos.qty <= 0):
                    self._after_sell()                    # a closing sale sweeps in _finish
                self.log("SELL", pos.symbol, f"{s.reason} (+${-fill.usd:,.0f})")
                if s.closes or pos.qty <= 0:
                    self._finish(pos, "fully laddered out")
                    return

        drop = (px / pos.peak_price - 1) * 100
        loss = (pos.multiple(px) - 1) * 100
        floor = self.profit_floor(pos)
        if floor and pos.multiple(px) < floor:
            await self.close(pos, f"profit floor: peaked at {pos.peak_price / pos.entry_price:.0f}x, "
                                  f"now {pos.multiple(px):.1f}x < {floor:g}x floor", urgent=True)
        elif pos.initial_taken and drop <= -ex["crash_trailing_stop_pct"]:
            await self.close(pos, f"crash backstop: {drop:.0f}% off the peak", urgent=True)
        elif not pos.initial_taken and loss <= -ex["hard_stop_loss_pct"]:
            await self.close(pos, f"hard stop ({loss:.0f}%)", urgent=True)
        elif ex.get("max_hold_hours") and time.time() - pos.opened_at > ex["max_hold_hours"] * 3600:
            await self.close(pos, "max hold time")
        elif (ex.get("no_2x_exit_hours") and not pos.initial_taken
              and time.time() - pos.opened_at > ex["no_2x_exit_hours"] * 3600):
            await self.close(pos, f"max hold: no 2x within {ex['no_2x_exit_hours']}h")
        self._check_daily_limit()

    def profit_floor(self, pos: Position) -> float:
        """Highest floor earned so far: e.g. peaked at 10x -> never give back below 4x."""
        peak = pos.peak_price / pos.entry_price if pos.entry_price else 0
        floors = [f for trig, f in self.cfg["exits"].get("profit_floors", []) if peak >= trig]
        return max(floors, default=0.0)

    # ── 5. flow metrics ──────────────────────────────────────
    def volume_dead(self, pos: Position, s: PairSnapshot) -> bool:
        ex = self.cfg["exits"]
        normal_5m = s.volume_h1 / 12
        if normal_5m > 0 and s.volume_m5 < normal_5m * ex["volume_death_ratio"]:
            pos.low_volume_streak += 1
        else:
            pos.low_volume_streak = 0
        return pos.low_volume_streak >= ex["volume_death_checks"]

    async def on_metrics(self, s: PairSnapshot) -> None:
        self.last_snap[s.token] = s
        self.flow.observe(s)
        pos = self.positions.get(s.token)
        if pos:
            if self.rugwatch:
                await self.rugwatch.on_metrics(s)          # may fire on_rug_alert -> urgent exit
                if s.token not in self.positions:
                    return
            if self.volume_dead(pos, s):
                await self.close(pos, "volume died — the party's over")
            elif self.flow.distribution(s) and pos.multiple(s.price_usd) > 1.0:
                await self.close(pos, "buys dried up + heavy sells hitting", urgent=True)
            return
        # dip re-entry: only coins a celebrity backed in the last 72h
        backed = self.backed.get(s.token)
        if backed and time.time() - backed[0] < DIP_WINDOW_S and self.flow.capitulation_exhausted(s):
            self.flow.consume(s.token)
            await self.try_buy(s.token, reason=f"panic flush exhausted (backed by {backed[1]})", signal=f"dip:{backed[1]}")

    # ── exits ────────────────────────────────────────────────
    async def on_rug_alert(self, mint: str, reason: str) -> None:
        pos = self.positions.get(mint)
        if pos:
            await self.close(pos, f"RUG ALERT — {reason}", urgent=True)

    async def trim(self, pos: Position, fraction: float, why: str) -> None:
        """Sell a fraction of what's left (keeps the position open)."""
        async with self.lock:
            if pos.token not in self.positions or pos.qty <= 0:
                return
            qty = pos.qty * fraction
            px = self.last_px.get(pos.token, pos.entry_price)
            liq = self.last_snap[pos.token].liquidity_usd if pos.token in self.last_snap else 0
            try:
                fill = await self.broker.sell(pos.token, qty, px, liq, urgent=True)
            except TradeError as exc:
                self.log("HALT", pos.symbol, f"trim failed — {exc}")
                return
            pos.qty -= qty
            pos.realized_usd += -fill.usd
            pos.fees_usd += getattr(fill, "fee_usd", 0.0)
            if self.store:
                self.store.fill(pos.token, pos.symbol, "sell", qty, -fill.usd, fill.price, fill.impact_pct,
                                getattr(fill, "signature", ""), why)
                self.store.save_position(pos)
            self._after_sell()
            self.log("SELL", pos.symbol, f"{why} (sold {fraction:.0%}, +${-fill.usd:,.0f})")

    async def close(self, pos: Position, why: str, urgent: bool = False) -> None:
        async with self.lock:
            if pos.token not in self.positions or pos.qty <= 0:
                return
            px = self.last_px.get(pos.token, pos.entry_price)
            liq = self.last_snap[pos.token].liquidity_usd if pos.token in self.last_snap else 0
            try:
                fill = await self.broker.sell(pos.token, pos.qty, px, liq, urgent=urgent)
            except TradeError as exc:
                self.log("HALT", pos.symbol, f"EXIT FAILED — {exc}. Will retry on next tick.")
                return
            if self.store:
                self.store.fill(pos.token, pos.symbol, "sell", pos.qty, -fill.usd, fill.price, fill.impact_pct,
                                getattr(fill, "signature", ""), why)
            pos.realized_usd += -fill.usd
            pos.fees_usd += getattr(fill, "fee_usd", 0.0)
            pos.qty = 0
            self._finish(pos, why)

    def _finish(self, pos: Position, why: str) -> None:
        self.positions.pop(pos.token, None)
        if self.store:
            self.store.tick(pos.token, self.last_px.get(pos.token, pos.entry_price))
            self.store.put("cash", self.broker.cash)
        pnl = pos.realized_usd - pos.cost_usd - pos.fees_usd           # net of every fee paid
        self.closed_pnl += pnl
        self._after_sell()                                # the vault line comes just before its sale's line
        self.log("SELL", pos.symbol, why + (f" · fees ${pos.fees_usd:,.2f}" if pos.fees_usd else ""), pnl)
        if self.store:
            from ctmc.storage import exit_code
            self.store.close_position(pos, why)
            if self.protect:
                for note in self.protect.after_close(pos.token, exit_code(why), pnl):
                    self.log("HALT", "-", note)
        self.on_unwatch(pos.token)
        if self.rugwatch:
            self.rugwatch.stop(pos.token)
        if self.smart:
            self.smart.closed(pos.token)
