"""The trading brain — event-driven, no timers deciding when to look.

  on_tweet       a watched celebrity posts -> (a) a coin in the tweet: verify, check, buy;
                 (b) any post: the celebrity is "hot", their words feed the narrative radar.
  on_kol_trade   a tracked KOL / celebrity wallet buys or sells -> size, enter radar
                 coins on a smart-money cluster, decode their sells into exit actions.
  on_new_token   a new pump.fun coin launches -> does its name fit a hot narrative?
  on_price       every price tick (about 1s) -> exit ladder, crash backstop, leader guard.
  on_metrics     every few seconds per held coin -> rug watch, volume death, sell pressure.
  consider       a lane's candidate -> bought when its lane trades, else queued for a shadow check.
  shadow_worker  one record-only check at a time, when the pacing gate allows it.

Every look at a coin past the silent early returns becomes one row of the candidate journal:
bought, would have bought (shadow) or skipped, with the gate that stopped it.

Rule profiles switch on market cap: EARLY (small caps, catching it before the millions:
smaller bets, early-coin thresholds) vs ESTABLISHED (the main rules).
"""
from __future__ import annotations

import asyncio
import contextlib
import math
import re
import sqlite3
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone

import httpx

from ctmc.bankroll import REASONS, Bankroll, VaultError, lane_of, loss_limit_pct
from ctmc.candidates import GATES, Candidate, CandidateJournal, GateVector, protect_code
from ctmc.config import DEFAULTS
from ctmc.execution.broker import TradeError
from ctmc.feeds.twitter import CelebrityFilter, Tweet, extract_coins
from ctmc.models import PairSnapshot, Position, Verdict
from ctmc.pacing import ShadowGate
from ctmc.signals.flow import FlowReader
from ctmc.signals.hackguard import COMPROMISE, HackVerdict, hack_report
from ctmc.signals.leader import LeaderGuard
from ctmc.strategy.ladder import ladder_sells

DIP_WINDOW_S = 72 * 3600          # a celebrity-backed coin may be re-entered on a dip this long
REPORT_CAUTION_HOURS = 2          # "@x was hacked" from any other watched account: @x at caution size this long
FETCH_FAILS = ("vet.timeout", "vet.no_pool", "vet.rugcheck_unavailable")   # the static gates could not all run
ITEM_KEYS = ("mint", "lane", "reason", "signal", "tier", "origin_handle", "features")   # a shadow queue item


def utc_day() -> str:
    """Today's date in UTC: the daily loss limit restarts when it changes."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


@dataclass
class Event:
    ts: float
    kind: str        # BUY | SELL | SKIP | HALT | TWEET | KOL | RADAR | VAULT | HACK
    symbol: str
    detail: str
    pnl_usd: float = 0.0


def _figure(value) -> float:
    """A saved number, strictly: an int or float (never a bool or text), else NaN."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return math.nan
    try:
        return float(value)
    except OverflowError:
        return math.nan


_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
UNREADABLE = object()                                     # a saved row that could not be read at all


def day_row(saved, today: str) -> tuple[bool, bool, float, float, bool]:
    """The saved start-of-day row read strictly: (today's, damaged, equity, moved-out total, halted).
    No row: nothing. Not a dict, no proper day, or today's with an equity that is not a number
    of at least 0: damaged - the bot then stops new buys until the next UTC day, and `ctmc
    resume` says so. A moved-out figure that is not a number of at least 0 reads as NaN."""
    if saved is None:
        return False, False, 0.0, math.nan, False
    if not isinstance(saved, dict) or not isinstance(saved.get("day"), str) or not _DAY.fullmatch(saved["day"]):
        return False, True, 0.0, math.nan, False
    if saved["day"] != today:
        return False, False, 0.0, math.nan, False
    equity, before = _figure(saved.get("equity")), _figure(saved.get("moved"))
    if not math.isfinite(before) or before < 0:
        before = math.nan                                 # unknown: nothing is credited
    return True, not math.isfinite(equity) or equity < 0, equity, before, saved.get("halted") not in (None, False)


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
    cjournal: CandidateJournal | None = None   # every look at a coin, bought or not; None -> nothing recorded
    gate: ShadowGate | None = None             # the one door to a shadow check; None -> shadow lanes never check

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
        self.decisions = {}
        self.research = None
        self.exit_locks = {}
        self.urgent_exits = {}
        self._buying: set[str] = set()                    # mints with a buy in flight
        self._last_tick: dict[str, float] = {}            # mint -> last recorded price-path point
        self.blacklist: dict[str, tuple[float, str]] = {}  # mint -> (until, why): watchdog-flagged coins
        self.on_watch = lambda mint: None                 # wired to the price feed by the runner
        self.on_unwatch = lambda mint: None
        self._shadow_task: asyncio.Task | None = None     # the shadow check in flight (a tweet cancels it)
        self._said: dict[str, float] = {}                 # throttled notes -> when last logged
        self._watched = {h for h in (*self.celebs.ids.values(), *self.celebs.unresolved)
                         if self.celebs.tier_of(h) != "watchdog"}   # who a hack report may name
        self._spelled = {h.lower(): h for h in (*self.celebs.ids.values(), *self.celebs.unresolved)}
        self._moved_seen: float | None = None             # live: the vault's moved-out total cash already reflects
        self.moved_while_running = False                  # live: `vault moved` slipped in after the wallet read
        self._day_moved: float | None = None              # live: the moved-out total the day-start equity left out
        self._guard_said: dict[tuple[str, str], tuple[float, str]] = {}   # (handle, mint) -> (when, block|caution)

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
        vault = self.bank.vault
        if not vault.enabled:                             # switched off: it only follows the profit high
            priced = all(m in self.last_px for m in self.positions)
            vault.sweep(self.pnl() if priced else self.closed_pnl, 0.0)
            return
        if any(m not in self.last_px for m in self.positions):
            return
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
        hint = (f" · to take it out: stop the bot, move ${lock:,.2f} out of the trading wallet, run: "
                f"python -m ctmc vault moved {lock:.2f} --live, then start the bot again" if self.bank.live else "")
        self.log("VAULT", "-", f"locked ${lock:,.2f} of new profit · vault ${locked:,.2f} · tradable ${te:,.2f}{hint}")

    def _roll_day(self) -> None:
        """The daily loss limit counts from the equity at the first check of each UTC day. The
        figure is saved, so a restart on the same day keeps it. Live, a withdrawal reported with
        `vault moved` since then is taken off it (a withdrawal, not a loss) - but only as far as the
        bot's cash really fell while it was stopped (its last saved cash against the new wallet
        read), so money that had already left before the saved figure was taken is not taken off
        twice. Whatever is not credited then is never credited later (a report made before the money
        left counts as a loss once it leaves): an error may only make the limit stricter. A
        daily-loss halt is saved with the figure, so a restart the same day keeps it; it ends with
        its day. A damaged figure for today stops new buys until the next UTC day."""
        today = utc_day()
        if today == self._day:
            return
        first, self._day = not self._day, today
        if first and self.store:
            try:
                saved = self.store.get("day_start", None)
            except (TypeError, ValueError, sqlite3.Error):
                saved = UNREADABLE                        # it may be today's: the strict side
            _same, damaged, equity, before, was_halted = day_row(saved, today)
            if was_halted:
                self.halted = True                        # stopped earlier today: stays stopped
            try:
                last = _figure(self.store.get("cash", None)) if self.bank.live else math.nan
            except (TypeError, ValueError, sqlite3.Error):
                last = math.nan                           # the bot's cash when it last ran: unknown
            if not math.isfinite(last) or last < 0:
                last = math.nan
            if self.bank.live:
                with contextlib.suppress(sqlite3.Error):
                    self.store.put("cash", self.broker.cash)   # this run's cash, for the next restart
            if damaged:
                self.halted = True
                self.log("HALT", "-", "the saved start-of-day equity cannot be read, so the daily loss limit "
                                      "cannot be checked — no new buys until the next UTC day")
            elif equity > 0:
                credit = 0.0
                if self._moved_seen is not None and math.isfinite(before):
                    gone = max(0.0, self._moved_seen - before)
                    fell = max(0.0, last - self.broker.cash) if math.isfinite(last) else 0.0
                    credit = min(gone, fell)
                self._day_moved = self._moved_seen if self._moved_seen is not None else (
                    before if math.isfinite(before) else None)   # the rest is never credited later
                self.day_start_equity = max(0.0, equity - credit)
                if self._day_moved is not None and self._day_moved != before:
                    self._save_day_start()
                return
        if not first and self.halted:
            self.halted = False
            self.log("HALT", "-", "new UTC day — the daily loss limit starts again; " + (
                "new buys stay stopped until a restart (`vault moved` while running)" if self.moved_while_running
                else "new buys allowed"))
        self._day_moved = self._moved_seen                # measured now: the wallet read already lacks it
        self.day_start_equity = self.equity()
        self._save_day_start()

    def _save_day_start(self) -> None:
        if self.store:
            row = {"day": self._day, "equity": self.day_start_equity}
            if self._day_moved is not None:
                row["moved"] = self._day_moved            # live: the moved-out total the saved equity left out
            if self.halted:
                row["halted"] = True                      # a restart the same day stays stopped
            with contextlib.suppress(sqlite3.Error):
                self.store.put("day_start", row)

    def _sync_moved(self) -> bool:
        """Live: the bot reads the wallet once, at start-up, and the runner notes the vault's
        moved-out total right after that read: the read already lacks that money. `vault moved
        --live` refuses while a live bot runs, so the total should not rise afterwards. If it does
        anyway (a race with that check), the bot cannot know whether the money left before or after
        its read, so it guesses nothing: no new buys until a restart reads the wallet again.
        Returns True while that holds. Paper: nothing leaves; always False."""
        if not self.bank.live:
            return False
        try:
            total = self.bank.vault.moved_total()
        except VaultError:
            return self.moved_while_running               # buys are already stopped by the vault check
        if self._moved_seen is None:
            self._moved_seen = total
        elif total > self._moved_seen + 1e-9 and not self.moved_while_running:
            self.moved_while_running = True
            self.log("VAULT", "-", f"`vault moved` recorded ${total - self._moved_seen:,.2f} while the bot runs — "
                                   "its cash may still count that money: no new buys until you restart the bot")
        return self.moved_while_running

    def _back(self, mint: str, who: str) -> None:
        """Remember a celebrity-backed coin for dip re-entry; forget those past the dip window."""
        now = time.time()
        for m in [m for m, (when, _) in self.backed.items() if now - when >= DIP_WINDOW_S]:
            del self.backed[m]
        for k in [k for k, (when, _) in self._guard_said.items() if now - when >= DIP_WINDOW_S]:
            del self._guard_said[k]
        self.backed[mint] = (now, who)

    def _origin_verdict(self, handle: str, mint: str) -> HackVerdict:
        """assess_origin, plus what the hack guard said when this account posted this very coin:
        a coin it refused stays refused, one it held at caution size stays at caution size."""
        hv = self.hackguard.assess_origin(handle)
        said = self._guard_said.get((handle.lower().lstrip("@"), mint))
        if said and hv.level != "block" and said[1] in ("block", "caution") and said[1] != hv.level:
            what = "refused" if said[1] == "block" else "held at caution size"
            note = f"the hack guard {what} this coin when @{handle.lstrip('@')} posted it"
            hv = HackVerdict(said[1], reasons=[*hv.reasons, note])
        return hv

    def _check_daily_limit(self) -> None:
        self._sync_moved()                                # the moved-out baseline, and a `vault moved` that slipped in
        self._roll_day()
        dd = (self.equity() / self.day_start_equity - 1) * 100 if self.day_start_equity else 0
        lim = self._loss_limit_pct()                      # 0: the setting is unusable - no new buys
        if not self.halted and (lim <= 0 or dd <= -lim):
            self.halted = True
            self._save_day_start()                        # kept across a restart the same day
            self.log("HALT", "-", f"daily loss limit hit ({dd:.1f}%) — no new buys today")

    def _loss_limit_pct(self) -> float:
        """The daily loss limit in percent (`bankroll.daily_loss_limit_pct`; the start-up warnings name
        a bad value). Above 100: 15. Not a number above 0: 0, which stops new buys until it is fixed."""
        return loss_limit_pct(self.cfg)[0]

    def halted_now(self) -> bool:
        """The daily-loss halt, ended when its UTC day is over. Checked wherever a halt stops a buy
        or a lane, not only on the price tick of a held coin: a bot holding nothing would otherwise
        never see the day change."""
        if self.halted:
            self._check_daily_limit()
        if self._sync_moved():
            return True
        return self.halted

    # ── candidate journal ────────────────────────────────────
    def _note_once(self, key: str, text: str) -> None:
        """An info line that may repeat (journal or shadow-check trouble): at most once a minute."""
        now = time.monotonic()
        if now - self._said.get(key, -math.inf) >= 60:
            self._said[key] = now
            self.log("KOL", "-", text)

    def _candidate(self, mint: str, lane: str, reason: str, signal: str, features: dict | None,
                   origin_known: bool) -> Candidate:
        feats = dict(features or {})
        if not origin_known:
            feats["origin_unknown"] = True                # not a refusal: the source account is not known
        return Candidate(mint, lane, signal=signal, mode="live" if self.bank.live else "paper",
                         symbol=mint[:6], reason=reason, features=feats)

    def _vetted(self, cand: Candidate, verdict: Verdict, snap: PairSnapshot | None, profile: str) -> None:
        """What a vet measured, onto the candidate."""
        cand.gates = verdict.gates if isinstance(verdict.gates, GateVector) else GateVector(list(verdict.codes))
        cand.vetted = cand.gates.first not in FETCH_FAILS   # every static gate ran: a full gate vector
        cand.facts, cand.profile = dict(verdict.facts or {}), profile
        cand.trip, cand.trip_usd = verdict.trip, (verdict.trip_usd if verdict.trip is not None else None)
        if self.research:
            cand.features.update(self.research.pulse(cand.mint, time.time()))
            if snap is not None and all(math.isfinite(v) for v in (snap.market_cap, snap.liquidity_usd, snap.volume_m5, snap.volume_h1)):
                cand.features["attention_score"] = self.research.score(snap, cand.features)
        if snap is not None:
            cand.features.update(jupiter_verified=snap.jupiter_verified,
                                 jupiter_organic=snap.jupiter_organic, jupiter_warning=snap.jupiter_warning)
            cand.symbol, cand.price = snap.symbol or cand.symbol, snap.price_usd

    def _record(self, cand: Candidate | None) -> None:
        """Write one candidate row. Never raises and never waits: an error is swallowed and noted
        at most once a minute, and trading goes on."""
        if cand is not None:
            if self.research:
                try:
                    self.research.record(cand)
                except Exception as exc:
                    self._note_once("research", f"Evidence unavailable: {type(exc).__name__}")
            self.decisions[cand.mint] = f"{cand.symbol} {cand.decision} {cand.reason} | {cand.mint}"
            if len(self.decisions) > 1000:
                self.decisions.pop(next(iter(self.decisions)))
        if cand is None or self.cjournal is None:
            return
        before = getattr(self.cjournal, "errors", 0)
        try:
            self.cjournal.record(cand)
            why = getattr(self.cjournal, "last_error", "") if getattr(self.cjournal, "errors", 0) > before else ""
        except Exception as exc:                          # record() never raises; a stand-in might
            why = f"{exc.__class__.__name__}: {exc}"
        if why:
            self._note_once("journal", f"candidate journal could not write a row ({why}) — trading goes on")

    def _skip(self, cand: Candidate | None, sym: str, code: str, text: str) -> None:
        """A refusal: the SKIP line as always, plus one candidate row naming the gate."""
        self.log("SKIP", sym, text)
        if cand is not None:
            cand.gates.fail(code)
            cand.decision, cand.reason, cand.symbol = "skip", text, sym
            self._record(cand)

    def _unvetted(self, item: dict, code: str) -> None:
        """A queued candidate that will never be checked (no key, queue full, waited too long):
        one row with vetted = 0, carrying the item's price when it has one."""
        feats = item.get("features") or {}
        cand = self._candidate(item["mint"], item["lane"], GATES.get(code, code), item.get("signal", ""),
                               feats, bool(item.get("origin_handle")))
        price = feats.get("price")
        if isinstance(price, (int, float)) and not isinstance(price, bool) and price > 0:
            cand.price = float(price)
        cand.gates.fail(code)
        self._record(cand)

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
        if self.gate is not None:
            self.gate.note_tweet()                        # shadow checks keep quiet for a while
        if self._shadow_task is not None and not self._shadow_task.done():
            self._shadow_task.cancel()                    # the post comes first; the check goes back in the queue
        who = f"@{t.handle}"
        tier = self.celebs.tier_of(t.handle)
        kind = "mention"
        if self.research and tier != "watchdog":
            kind = self.research.social(t, extract_coins(t.text, t.links).mints,
                                        tier == "exchange" and self.cfg["twitter"]["source"] == "x_stream")
            if kind != "mention":
                self.log("KOL", who, f"{kind} | observation only | {t.text[:180]}")
                if tier == "exchange":
                    return
        if tier == "exchange":
            return
        if self.hackguard and tier != "watchdog":
            report = hack_report(t.text, t.handle, self._watched,
                                 (self.cfg.get("hackguard") or {}).get("report_window_chars"))
            if report.kind == "first_person":
                await self.account_compromised(t.handle, "the account itself said it was hacked / the coin is fake")
                return
            if report.kind == "third_party":
                self._third_party(t, report.handles, tier)
                return
        coins = extract_coins(t.text, t.links)            # the links: X puts a t.co short link in the text
        if tier == "watchdog":
            await self.on_watchdog(t, coins)
            return
        if kind != "mention":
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
        no_pool, coin_found = [], False
        for mint in targets[:2]:
            if (t.id, mint) in self.seen:
                continue
            self.seen.add((t.id, mint))
            if self.store:
                self.store.put("seen", [list(x) for x in list(self.seen)[-1000:]])
            self._back(mint, who)
            verb = "tweeted it" if tier == "celebrity" else "called it"
            coin = await self.try_buy(mint, reason=f"{who} {verb}", tweet=t, signal=who, tier=tier)
            if coin is False:                             # the market knows no pool for it (yet)
                no_pool.append(mint)
                continue
            coin_found = True
            if self.hackguard:
                self.hackguard.record_coin_post(t.handle, mint)      # after the check: bursts need history
        if self.hackguard and not coin_found:
            # An address with no pool next to a real coin is a wallet or a pool, not a second coin.
            # A post whose every address has no pool is most likely a coin launched seconds ago and
            # not indexed yet - the classic hacked-account launch - so it still counts as a coin post.
            for mint in no_pool:
                self.hackguard.record_coin_post(t.handle, mint)

    async def account_compromised(self, handle: str, why: str) -> None:
        """Hacked account: block it and dump everything that came from its posts."""
        handle = self._spelled.get(handle.lower(), handle)
        who = f"@{handle}"
        if self.hackguard:
            self.hackguard.mark_compromised(handle, why)
        self.log("HALT", who, f"looks hacked ({why}) — blocking it and selling everything it triggered")
        mine = who.lower()                                # X handles ignore letter case
        for p in [p for p in self.positions.values()
                  if (p.signal or "").lower() == mine or (p.signal or "").lower().endswith(":" + mine)]:
            await self.close(p, f"RUG ALERT — {who} was hacked ({why})", urgent=True)

    def _third_party(self, tweet: Tweet, handles: list[str], tier: str) -> None:
        """A watched account says other watched accounts were hacked. A celebrity or an alert
        source blocks entries from them for a while; anyone else only holds them at caution size.
        Never sells and never marks the speaker. The post is not a coin call: its coins get a row
        with gate hack.report and are not bought."""
        hg = {**DEFAULTS["hackguard"], **(self.cfg.get("hackguard") or {})}
        speaker, text = f"@{tweet.handle}", " ".join((tweet.text or "").split())[:140]
        sources = {str(s).strip().lstrip("@").lower() for s in hg.get("alert_sources") or []}
        strong = tier == "celebrity" or tweet.handle.lower() in sources
        hours = hg["third_party_block_hours"] if strong else REPORT_CAUTION_HOURS
        set_state = self.hackguard.block if strong else self.hackguard.caution
        for victim in handles:
            if set_state(victim, hours, f"{speaker} reported it hacked", by=tweet.handle):
                what = "no buys from it" if strong else "its coin posts at caution size at most"
                self.log("HACK", f"@{victim}", f"{speaker} reports it hacked — {what} for {hours:g} h · \"{text}\"")
        for mint in extract_coins(tweet.text, tweet.links).mints[:2]:
            cand = self._candidate(mint, lane_of(speaker, tier), "", speaker, None, True)
            self._skip(cand, mint[:6], "hack.report", f"{speaker}'s post reports a hacked account — not a coin call")

    async def on_watchdog(self, t: Tweet, coins) -> None:
        """Scam hunters (ZachXBT, Bubblemaps, ...): a coin they flag is sold and banned."""
        import re as _re
        who, now = f"@{t.handle}", time.time()
        if "hack" in t.text.lower() or COMPROMISE.search(t.text):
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
                                   signal=f"narrative:@{coin.handle}", origin_handle=coin.handle)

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
                await self.try_buy(t.mint, reason=f"{kol.name}'s own wallet bought it", signal=f"wallet:{kol.name}",
                                   origin_handle=getattr(kol, "x_handle", "") or "")
                return
            if self.narrative and t.mint in self.narrative.radar:
                await self.check_radar()
            elif self.smart:                                     # the cluster lane decides: shadow unless set to trade
                c = self.smart.cluster(t.mint)
                if self.smart.is_cluster(c):
                    await self.consider(t.mint, "cluster", f"smart-money cluster: {c.describe()}", signal="kol-cluster")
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
        else at `checks.round_trip_usd`; its cost and size ride on the verdict (`trip`, `trip_usd`).

        The static gates (universe, quote, safety) all run even after one fails - they need no
        further call - and every failing code lands in `Verdict.gates`. The verdict itself is still
        the first failure. The bubble map and the second opinion run only when those pass."""
        budget = self.cfg["checks"]["timeout_seconds"]
        quote_usd = want_usd if want_usd is not None else self.cfg["checks"].get("round_trip_usd", 50)
        started = time.monotonic()
        gates = GateVector()
        try:
            snapshot = self.market.snapshot
            if self.cfg["checks"].get("strict_orders"):
                snapshot = getattr(self.market, "entry_snapshot", snapshot)
            snap, rep, conf, trip = await asyncio.wait_for(asyncio.gather(
                snapshot(mint), self.safety.report(mint), self._confluence(mint),
                self._round_trip(mint, quote_usd), return_exceptions=True), budget)
        except asyncio.TimeoutError:
            gates.fail("vet.timeout")
            return Verdict(False, [f"checks took over {budget}s — skipped"], gates=gates), None, None, ""
        conf = None if isinstance(conf, Exception) else conf
        if isinstance(snap, Exception) or snap is None:
            gates.fail("vet.no_pool")
            if isinstance(snap, Exception):               # the lookup failed: unknown, not "no pool"
                gates.values["lookup_failed"] = True
            return Verdict(False, ["no tradable pool found"], gates=gates), None, conf, ""
        mcap, liq = snap.market_cap or None, snap.liquidity_usd
        gates.values.update(mcap=mcap, fdv=getattr(snap, "fdv", 0), liquidity=liq, volume_h1=snap.volume_h1,
                            age_min=snap.age_minutes if snap.created_at_ms else None,
                            ratio=mcap / liq if mcap and liq else None)
        name, prof = self.profile_for(snap)
        quoted = isinstance(trip, (int, float)) and not isinstance(trip, bool)
        first: Verdict | None = None                      # the first failure is the answer

        def failed(v: Verdict, fallback: str) -> None:
            nonlocal first
            for code in v.codes or [fallback]:
                gates.fail(code)
            if first is None:                             # (a failed Verdict is falsy: test for None)
                first = v

        def out(v: Verdict, profile: str = name) -> tuple[Verdict, PairSnapshot, object, str]:
            v = replace(v, gates=gates)
            if quoted:                                    # the quote travels with every answer
                v = replace(v, trip=float(trip), trip_usd=float(quote_usd))
            return v, snap, conf, profile

        if self.cfg["checks"].get("strict_orders"):
            if self.cfg.get("market_only") and lane == "trend" and snap.market_cap >= 100_000_000:
                failed(Verdict(False, ["circulating cap at or above $100M"]), "market.large")
            if lane == "established":
                if mint not in self.cfg.get("established", {}).values():
                    failed(Verdict(False, ["mint outside established watchlist"]), "market.invalid")
                if not (snap.change_m5 > 0 and snap.buys_m5 > snap.sells_m5 and snap.volume_m5 > snap.volume_h1/12):
                    failed(Verdict(False, ["waiting for rising price, more buys and above-average volume"]), "market.momentum")
            if snap.jupiter_warning:
                code = "market.price" if snap.jupiter_warning.startswith("missing fresh") else "jupiter.audit"
                failed(Verdict(False, [snap.jupiter_warning]), code)
            if not isinstance(trip, Exception) and (not quoted or not math.isfinite(trip) or trip < 0):
                failed(Verdict(False, ["missing or invalid round-trip quote"]), "trip.no_route")
            if snap.token != mint or not all(math.isfinite(x) and x > 0 for x in
                    (snap.price_usd, snap.market_cap, snap.liquidity_usd, snap.volume_h1)):
                failed(Verdict(False, ["invalid market data or missing circulating cap"]), "market.invalid")
            if isinstance(rep, dict) and rep.get("mint") != mint:
                failed(Verdict(False, ["safety report mint mismatch"]), "safety.incomplete")
        if isinstance(rep, Exception):
            failed(Verdict(False, [f"rugcheck unavailable ({rep.__class__.__name__}) — fail closed"]),
                   "vet.rugcheck_unavailable")
        elif hasattr(self.safety, "last_report"):
            self.safety.last_report[mint] = rep
        u = self.passes_universe(snap, prof.get("universe"))
        if not u:
            failed(u, "universe.liquidity")
        max_trip = self.cfg["checks"].get("max_round_trip_cost_pct", 15)
        if isinstance(trip, httpx.HTTPStatusError) and trip.response.status_code == 429:
            failed(Verdict(False, ["quote rate-limited — skipped"], codes=["trip.rate_limited"]), "")
        elif isinstance(trip, Exception):
            failed(Verdict(False, [f"no sell route on Jupiter — possible honeypot ({trip.__class__.__name__})"],
                           codes=["trip.no_route"]), "")
        elif quoted and trip * 100 > max_trip:
            failed(Verdict(False, [f"buy-then-sell round trip loses {trip * 100:.1f}% (tax, fees or impact) > {max_trip}%"],
                           codes=["trip.cost"]), "")
        if isinstance(rep, Exception):
            return out(first, "")
        overrides = {**(prof.get("safety") or {}), **({"lp_exempt_market_types": prof["lp_exempt_market_types"]}
                                                        if prof.get("lp_exempt_market_types") else {})}
        parser_error = Verdict(False, ["safety parser error — fail closed"], codes=["safety.parser"])
        try:
            v = self.safety.evaluate_solana(rep, overrides)
        except Exception:
            v = parser_error
        facts = dict(v.facts or {})
        if not v:
            failed(v, "safety.other")
        if first is not None:
            return out(first if first.facts else replace(first, facts=facts))
        try:
            remaining = max(0.5, budget - (time.monotonic() - started))
            cv = await asyncio.wait_for(self.safety.clusters_check(rep), remaining)
        except asyncio.TimeoutError:
            gates.fail("clusters.timeout")
            return out(Verdict(False, ["bubble-map check ran out of time — skipped"], facts=facts))
        except Exception:
            gates.fail("safety.parser")
            return out(replace(parser_error, facts=facts))
        if not cv:
            for code in cv.codes or ["clusters.linked"]:
                gates.fail(code)
            return out(cv if cv.facts else replace(cv, facts=facts))
        if self.hype is not None and self.cfg["hype"].get("confirm_with_grok"):
            h = await self.hype.check(snap.symbol, mint)
            if not h:
                gates.fail("hype.grok")
                return out(h if h.facts else replace(h, facts=facts))
        return out(Verdict(True, v.reasons + cv.reasons, facts=dict(v.facts)))

    def passes_universe(self, s: PairSnapshot, overrides: dict | None = None) -> Verdict:
        u, why, codes = {**self.cfg["universe"], **(overrides or {})}, [], []

        def fail(code: str, text: str) -> None:
            why.append(text)
            codes.append(code)

        if s.liquidity_usd < u["min_liquidity_usd"]:
            fail("universe.liquidity", f"liquidity ${s.liquidity_usd:,.0f} (all pools) too thin")
        if s.volume_h1 < u["min_volume_1h_usd"]:
            fail("universe.volume_h1", f"1h volume ${s.volume_h1:,.0f} too low")
        if s.age_minutes < u.get("min_pair_age_minutes", 0):
            fail("universe.pair_age", f"pool only {s.age_minutes:.0f} min old")
        ratio = s.market_cap / s.liquidity_usd if s.liquidity_usd else float("inf")
        if s.market_cap and ratio > u.get("max_mcap_to_liquidity", float("inf")):
            fail("universe.mcap_liq", f"market cap is {ratio:.0f}x its liquidity — too thin to exit")
        return Verdict(not why, why, codes=codes)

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
        if need <= room and not c.get("strict_orders"):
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
                      tier: str = "celebrity", origin_handle: str = "", features: dict | None = None) -> bool | None:
        """False when the market answered that it knows no pool for the address (not a coin, or a
        coin not indexed yet); None in every other case."""
        if self.halted_now() or mint in self.positions or mint in self.leader_mints or mint in self._buying:
            return
        lane = lane_of(signal, tier)
        cand = self._candidate(mint, lane, reason, signal, features, tweet is not None or bool(origin_handle))
        if not self.ready:
            self._skip(cand, mint[:6], "pre.not_ready",
                       "still starting up (reconciling saved positions) — not buying yet")
            return
        banned = self.blacklist.get(mint)
        if banned and banned[0] > time.time():
            self._skip(cand, mint[:6], "pre.banned", f"banned: {banned[1]}")
            return
        mode = self.bank.mode(lane)
        if mode != "live":                                # off: ignored; shadow: queued for a record-only look
            if mode == "shadow":
                origin = origin_handle or (tweet.handle if tweet else "")
                self._offer(mint, lane, reason, signal, tier, origin, features)
            return
        gate_scale, gate_note = 1.0, ""
        if self.protect:
            gate = self.protect.check_entry(mint, signal)
            if not gate.ok:
                self._skip(cand, mint[:6], protect_code(gate.reason), gate.reason)
                return
            gate_scale, gate_note = gate.scale, gate.reason
        if self.cfg["leader_guard"].get("enabled", True) and self.leaders.entries_blocked():
            lead, chg = self.leaders.worst()
            why = "leader prices stale — guard is blind" if self.leaders.stale() else f"leaders falling ({lead} {chg:+.1f}%)"
            self._skip(cand, mint[:6], "leader.guard", f"{why} — not buying into that")
            return
        started_entry = time.monotonic()
        self._buying.add(mint)
        try:
            if self._sync_moved():                        # live: cash may count money already gone
                self._skip(cand, mint[:6], "size.vault_moved",
                           "`vault moved` was recorded while the bot runs — restart it before it buys again")
                return
            want_usd = self.bank.quote_size(lane, self.broker.cash, self.banked())   # the quote bounds the order
            verdict, snap, conf, profile = await self.vet(mint, lane, want_usd)
            sym = snap.symbol if snap else mint[:6]
            self._vetted(cand, verdict, snap, profile)
            if tweet is not None:
                cand.latency_s = round(time.time() - tweet.created_at, 2)
            if not verdict:
                self._skip(cand, sym, cand.gates.first or "vet.timeout", "; ".join(verdict.reasons[:3]))
                no_pool = snap is None and cand.gates.first == "vet.no_pool" and not cand.gates.values.get("lookup_failed")
                return False if no_pool else None
            if self.smart:
                objection = self.smart.entry_warning(mint, snap.change_m5)
                if objection:
                    self._skip(cand, sym, "smart.objection", objection)
                    return
            hack_scale, hack_note, caution = 1.0, "", False
            if self.hackguard and tweet is not None:
                hv = self.hackguard.assess(tweet.handle, tweet.text, mint, self.celebs.posts_coins(tweet.handle),
                                           snap.age_minutes if snap.created_at_ms else None,
                                           kind=self.celebs.kind_of(tweet.handle))
                if hv.level != "ok":
                    cand.features["hack"] = hv.level
                    key = (tweet.handle.lower(), mint)        # a later dip or wallet buy of it is held to this
                    if self._guard_said.get(key, (0.0, ""))[1] != "block":
                        self._guard_said[key] = (time.time(), hv.level)
                if hv.level == "block":
                    code = "hack.compromised" if self.hackguard.compromised(tweet.handle) else "hack.block"
                    self._skip(cand, sym, code, "possible hacked account: " + "; ".join(hv.reasons))
                    return
                if hv.level == "caution":
                    hack_scale, hack_note = hv.scale, "hack caution, quarter size: " + "; ".join(hv.reasons)
                    caution = True
            elif self.hackguard and origin_handle:
                hv = self._origin_verdict(origin_handle, mint)
                if hv.level != "ok":
                    cand.features["hack"] = hv.level
                if hv.level == "block":
                    self._skip(cand, sym, "hack.origin",
                               "source account not trusted right now: " + "; ".join(hv.reasons))
                    return
                if hv.level == "caution":
                    hack_note, caution = "source account under hack caution: " + "; ".join(hv.reasons), True
            caller_scale, caller_note = 1.0, ""
            if tier == "caller":
                if not self.smart:
                    self._skip(cand, sym, "caller.unconfirmed",
                               "caller posts need the smart-money layer to confirm them")
                    return
                ok, caller_scale, caller_note = await self.smart.caller_check(tweet.handle if tweet else origin_handle,
                                                                              mint)
                if not ok:
                    self._skip(cand, sym, "caller.unconfirmed", caller_note)
                    return
            prof = (self.cfg.get("profiles") or {}).get(profile) or {}
            mult = self.smart.size_multiplier(conf) if (self.smart and conf) else 1.0
            late, late_note = self.lateness_scale(snap)
            mult *= late * gate_scale * hack_scale * caller_scale
            async with self.lock:
                if mint in self.positions:
                    return
                if self.cfg["checks"].get("strict_orders"):
                    self._check_daily_limit()
                    if (time.monotonic() - started_entry > self.cfg["checks"]["timeout_seconds"]
                            or not 0 <= time.time() - snap.ts <= self.cfg["checks"]["timeout_seconds"]
                            or self.blacklist.get(mint, (0,))[0] > time.time()
                            or (self.cfg["leader_guard"]["enabled"] and self.leaders.entries_blocked())):
                        self._skip(cand, sym, "entry.stale", "stale checks or market guard changed")
                        return
                if self._sync_moved():                    # live: cash may count money already gone
                    self._skip(cand, sym, "size.vault_moved",
                               "`vault moved` was recorded while the bot runs — restart it before it buys again")
                    return
                if self.halted:                           # the daily loss limit was hit during the checks
                    self._skip(cand, sym, "size.daily_limit",
                               "the daily loss limit was hit during the checks — not buying")
                    return
                gate = self.protect.check_entry(mint, signal) if self.protect else None
                if gate is not None and not gate.ok:      # paused (or capped) during the checks
                    self._skip(cand, sym, protect_code(gate.reason), gate.reason)
                    return
                cash, banked = self.broker.cash, self.banked()
                te = cand.te = self.bank.te(cash, banked)
                risk = self.bank.risk_pct(lane, prof.get("risk_per_trade_pct"))
                a = self.bank.allow(lane=lane, mint=mint, want_usd=te * risk / 100 * mult, cash=cash, banked=banked,
                                    open_positions={m: (p.cost_usd, p.lane) for m, p in self.positions.items()},
                                    caution=caution)
                if not a.ok:
                    self._skip(cand, sym, a.reason, REASONS.get(a.reason, a.reason))
                    return
                quote = verdict.trip_usd if verdict.trip is not None and verdict.trip_usd > 0 else math.inf
                size, cost_note = self.cost_viable_size(a.size, verdict.trip, te, ceiling=min(a.ceiling, quote))
                if size > quote:                          # never more than the size the cost was quoted at
                    size, cost_note = self.cost_viable_size(quote, verdict.trip, te, ceiling=quote)
                if size <= 0:
                    self._skip(cand, sym, "size.cost", cost_note)
                    return
                try:
                    fill = await self.broker.buy(mint, size, snap.price_usd, snap.liquidity_usd)
                except TradeError as exc:
                    self._skip(cand, sym, "broker.failed", f"buy failed: {exc}")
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
        unproven = "[UNPROVEN LANE] " if self.bank.lane_cfg(lane)["discovery"] else ""   # paper force_live only
        if self.cfg["checks"].get("strict_orders"):
            if snap.jupiter_verified is not None:
                notes += f" | Jupiter verified {snap.jupiter_verified} | organic {snap.jupiter_organic}"
            elapsed = time.monotonic() - started_entry
            if "attention_score" in cand.features:
                notes += (f" | attention {cand.features['attention_score']}/100 (experimental)"
                          f" | watched authors 5m {cand.features['authors']}"
                          f" | repeat posts {cand.features['duplicates']}")
            cand.latency_s = pos.entry_latency_s or elapsed
            notes += (f" | checks to fill {elapsed:.2f}s | liquidity ${snap.liquidity_usd:,.0f}"
                      f" | quote cost {verdict.trip:.2%} | position {fill.usd/te:.2%}"
                      f" | committed {sum(p.cost_usd for p in self.positions.values())/te:.2%}"
                      f" | cash ${self.broker.cash:,.2f}")
        self.log("BUY", sym, f"{unproven}{reason} · PAPER {mint} — ${fill.usd:,.0f} @ {fill.price:.6g}, impact {fill.impact_pct:.2f}%"
                             f"{lag}{mcap}{smart}{notes} · size x{mult:.2g}")
        cand.decision, cand.symbol, cand.size_usd = "buy", sym, fill.usd    # written only once the fill is in
        self._record(cand)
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

    # ── 3b. candidates of other lanes, and the shadow worker ─
    async def consider(self, mint: str, lane: str, reason: str, signal: str = "", tier: str = "celebrity",
                       origin_handle: str = "", features: dict | None = None) -> None:
        """A lane's candidate. A lane that trades buys it the usual way; a discovery lane or a lane
        in shadow mode only hands it to the shadow queue (no network, no database here)."""
        mode = self.bank.mode(lane)
        if mode == "off" or self.halted_now() or mint in self.leader_mints:   # never bought: nothing to record
            return
        if mode == "shadow" or self.bank.lane_cfg(lane)["discovery"]:
            self._offer(mint, lane, reason, signal, tier, origin_handle, features)
            return
        await self.try_buy(mint, reason, signal=signal, tier=tier, origin_handle=origin_handle, features=features)

    def _offer(self, mint: str, lane: str, reason: str, signal: str, tier: str, origin_handle: str,
               features: dict | None) -> None:
        """Into the shadow queue. Without a gate nothing is checked (fail closed); without a Jupiter
        key the candidate is recorded once, unchecked."""
        if self.gate is None:
            return
        item = {"mint": mint, "lane": lane, "reason": reason, "signal": signal, "tier": tier,
                "origin_handle": origin_handle, "features": dict(features or {})}
        code = self.gate.offer(lane, mint, item)
        if code == "budget.no_key":
            self._unvetted(item, code)

    async def shadow_look(self, mint: str, lane: str, reason: str, signal: str = "", tier: str = "celebrity",
                          origin_handle: str = "", features: dict | None = None) -> Candidate:
        """A record-only look: the same checks and size rules as a buy, and nothing else. Never
        touches the buys in flight, the trade lock, the protections, the broker, cash, positions
        or fills. Records "shadow" (would have bought) or "skip" with the gate vector."""
        cand = self._candidate(mint, lane, reason, signal, features, bool(origin_handle))
        if self.halted_now() or mint in self.leader_mints:   # as try_buy: silent, no row
            return cand

        def stop(code: str, text: str) -> Candidate:
            cand.gates.fail(code)
            cand.decision, cand.reason = "skip", text
            self._record(cand)
            return cand

        banned = self.blacklist.get(mint)
        if banned and banned[0] > time.time():
            return stop("pre.banned", f"banned: {banned[1]}")
        cash, banked = self.broker.cash, self.banked()
        te = cand.te = self.bank.te(cash, banked)
        verdict, snap, conf, profile = await self.vet(mint, lane, self.bank.quote_size(lane, cash, banked))
        self._vetted(cand, verdict, snap, profile)
        if not verdict:
            return stop(cand.gates.first or "vet.timeout", "; ".join(verdict.reasons[:3]))
        if self.smart:
            objection = self.smart.entry_warning(mint, snap.change_m5)
            if objection:
                return stop("smart.objection", objection)
        caution = False
        if self.hackguard and origin_handle:
            hv = self._origin_verdict(origin_handle, mint)
            if hv.level != "ok":
                cand.features["hack"] = hv.level
            if hv.level == "block":
                return stop("hack.origin", "source account not trusted right now: " + "; ".join(hv.reasons))
            caution = hv.level == "caution"
        caller_scale = 1.0
        if tier == "caller":
            if not self.smart:
                return stop("caller.unconfirmed", "caller posts need the smart-money layer to confirm them")
            ok, caller_scale, note = await self.smart.caller_check(origin_handle, mint)
            if not ok:
                return stop("caller.unconfirmed", note)
        prof = (self.cfg.get("profiles") or {}).get(profile) or {}
        mult = self.smart.size_multiplier(conf) if (self.smart and conf) else 1.0
        mult *= self.lateness_scale(snap)[0] * caller_scale
        risk = self.bank.risk_pct(lane, prof.get("risk_per_trade_pct"))
        a = self.bank.allow(lane=lane, mint=mint, want_usd=te * risk / 100 * mult, cash=cash, banked=banked,
                            open_positions={m: (p.cost_usd, p.lane) for m, p in self.positions.items()},
                            caution=caution, shadow=True)
        cand.features["would_fit"] = a.would_fit
        if not a.ok:
            return stop(a.reason, REASONS.get(a.reason, a.reason))
        quote = verdict.trip_usd if verdict.trip is not None and verdict.trip_usd > 0 else math.inf
        size, cost_note = self.cost_viable_size(a.size, verdict.trip, te, ceiling=min(a.ceiling, quote))
        if size > quote:
            size, cost_note = self.cost_viable_size(quote, verdict.trip, te, ceiling=quote)
        if size <= 0:
            return stop("size.cost", cost_note)
        cand.decision, cand.size_usd = "shadow", size
        self._record(cand)
        return cand

    async def shadow_worker(self) -> None:
        """Once a second: record what will never be checked, then run at most one shadow check
        when the gate allows it. A watched post cancels the check in flight; it goes back once."""
        while True:
            await self._shadow_step()
            await asyncio.sleep(1)

    async def _shadow_step(self) -> str:
        """One round of the worker: "" (nothing to do), "done" or "requeued"."""
        if self.gate is None:
            return ""
        for item in self.gate.stale():
            self._unvetted(item, item.pop("code", "budget.stale"))
        if self.cfg.get("market_only") and self.leaders.entries_blocked():
            return ""
        item = self.gate.take(buying=bool(self._buying))
        if item is None:
            return ""
        kw = {k: item[k] for k in ITEM_KEYS if k in item}
        if self.bank.mode(kw["lane"]) == "live":          # a discovery lane trading on paper (force_live)
            del kw["lane"]
            task = asyncio.create_task(self.try_buy(**kw))
        else:
            task = asyncio.create_task(self.shadow_look(**kw))
        self._shadow_task = task
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            task.cancel()
            raise
        finally:
            self._shadow_task = None
        if task.cancelled():                              # a watched post came first
            self.gate.requeue(item)
            return "requeued"
        exc = task.exception()
        if exc is not None:
            self._note_once("shadow", f"shadow check failed ({exc.__class__.__name__}) — the worker goes on")
        return "done"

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
        if not math.isfinite(px) or px <= 0:
            return
        self.last_px[mint] = px
        pos = self.positions.get(mint)
        if not pos:
            return
        if mint in self.urgent_exits:
            await self.close(pos, self.urgent_exits[mint], urgent=True)
            return
        pos.peak_price = max(pos.peak_price, px)
        ex = self.cfg["exits"]
        liq = self.last_snap[mint].liquidity_usd if mint in self.last_snap else 0
        if self.store and time.time() - self._last_tick.get(mint, 0) >= 10:     # price path for the time machine
            self._last_tick[mint] = time.time()
            self.store.tick(mint, px)

        async with self.exit_locks.setdefault(mint, asyncio.Lock()):
            if self.positions.get(mint) is not pos:
                return
            for s in ladder_sells(pos, px, ex):
                if s.skip:                                    # rung reached, sale not worth the fee
                    pos.ladder_hits.append(s.rung)
                    self.log("KOL", pos.symbol, s.reason)
                    continue
                qty = min(s.qty, pos.qty)
                if s.initial and hasattr(self.broker, "recovery_qty"):
                    qty = min(pos.qty, self.broker.recovery_qty(
                        pos.cost_usd + pos.fees_usd - pos.realized_usd, px, liq))
                    if qty <= 0:
                        pos.initial_taken = pos.realized_usd >= pos.cost_usd + pos.fees_usd
                        continue
                if qty <= 0:
                    break
                try:
                    fill = await self.broker.sell(mint, qty, px, liq)
                except TradeError as exc:
                    self.log("HALT", pos.symbol, f"ladder sell failed: {exc}")
                    break
                pos.qty = max(0, pos.qty + fill.qty)
                pos.realized_usd += -fill.usd
                pos.fees_usd += getattr(fill, "fee_usd", 0.0)
                pos.initial_taken |= pos.realized_usd >= pos.cost_usd + pos.fees_usd - 1e-8
                if s.rung:
                    pos.ladder_hits.append(s.rung)
                if self.store:
                    self.store.fill(mint, pos.symbol, "sell", -fill.qty, -fill.usd, fill.price, fill.impact_pct,
                                    getattr(fill, "signature", ""), s.reason)
                    self.store.save_position(pos)
                    self.store.put("cash", self.broker.cash)   # paper restarts from it: a partial sale counts too
                if pos.qty > 1e-12:
                    self._after_sell()                    # a closing sale sweeps in _finish
                self.log("SELL", pos.symbol, f"PAPER {pos.token} · {s.reason} (+${-fill.usd:,.0f})")
                if pos.qty <= 1e-12:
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
            who = backed[1]
            await self.try_buy(s.token, reason=f"panic flush exhausted (backed by {who})", signal=f"dip:{who}",
                               origin_handle=who[1:] if who.startswith("@") else "")

    # ── exits ────────────────────────────────────────────────
    async def on_rug_alert(self, mint: str, reason: str) -> None:
        pos = self.positions.get(mint)
        if pos:
            await self.close(pos, f"RUG ALERT — {reason}", urgent=True)

    async def trim(self, pos: Position, fraction: float, why: str) -> None:
        """Sell a fraction of what's left (keeps the position open)."""
        async with self.exit_locks.setdefault(pos.token, asyncio.Lock()):
            if self.positions.get(pos.token) is not pos or pos.qty <= 0:
                return
            qty = pos.qty * fraction
            px = self.last_px.get(pos.token, pos.entry_price)
            liq = self.last_snap[pos.token].liquidity_usd if pos.token in self.last_snap else 0
            try:
                fill = await self.broker.sell(pos.token, qty, px, liq, urgent=True)
            except TradeError as exc:
                self.log("HALT", pos.symbol, f"trim failed — {exc}")
                return
            pos.qty = max(0, pos.qty + fill.qty)
            pos.realized_usd += -fill.usd
            pos.fees_usd += getattr(fill, "fee_usd", 0.0)
            pos.initial_taken |= pos.realized_usd >= pos.cost_usd + pos.fees_usd
            if self.store:
                self.store.fill(pos.token, pos.symbol, "sell", -fill.qty, -fill.usd, fill.price, fill.impact_pct,
                                getattr(fill, "signature", ""), why)
                self.store.save_position(pos)
                self.store.put("cash", self.broker.cash)
            if pos.qty <= 1e-12:
                self._finish(pos, why)
                return
            self._after_sell()
            self.log("SELL", pos.symbol, f"PAPER {pos.token} · {why} (sold {fraction:.0%}, +${-fill.usd:,.0f})")

    async def close(self, pos: Position, why: str, urgent: bool = False) -> None:
        async with self.exit_locks.setdefault(pos.token, asyncio.Lock()):
            if self.positions.get(pos.token) is not pos or pos.qty <= 0:
                return
            px = self.last_px.get(pos.token, pos.entry_price)
            liq = self.last_snap[pos.token].liquidity_usd if pos.token in self.last_snap else 0
            try:
                fill = await self.broker.sell(pos.token, pos.qty, px, liq, urgent=urgent)
            except TradeError as exc:
                if urgent:
                    self.urgent_exits[pos.token] = why
                self.log("HALT", pos.symbol, f"EXIT FAILED — {exc}. Will retry on next tick.")
                return
            if self.store:
                self.store.fill(pos.token, pos.symbol, "sell", -fill.qty, -fill.usd, fill.price, fill.impact_pct,
                                getattr(fill, "signature", ""), why)
            pos.realized_usd += -fill.usd
            pos.fees_usd += getattr(fill, "fee_usd", 0.0)
            pos.qty = max(0, pos.qty + fill.qty)
            if pos.qty > 1e-12:
                if self.store:
                    self.store.save_position(pos)
                    self.store.put("cash", self.broker.cash)
                if urgent:
                    self.urgent_exits[pos.token] = why
                self.log("HALT", pos.symbol, f"partial exit, {pos.qty} remains {pos.token}")
                return
            self._finish(pos, why)

    def _finish(self, pos: Position, why: str) -> None:
        self.urgent_exits.pop(pos.token, None)
        self.exit_locks.pop(pos.token, None)
        self.positions.pop(pos.token, None)
        if self.store:
            self.store.tick(pos.token, self.last_px.get(pos.token, pos.entry_price))
            self.store.put("cash", self.broker.cash)
        pnl = pos.realized_usd - pos.cost_usd - pos.fees_usd           # net of every fee paid
        self.closed_pnl += pnl
        self._after_sell()                                # the vault line comes just before its sale's line
        self.log("SELL", pos.symbol, f"PAPER {pos.token} · " + why + (f" · fees ${pos.fees_usd:,.2f}" if pos.fees_usd else ""), pnl)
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
