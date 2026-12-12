"""Phone alerts + remote control.

Notifier         queues events and sends them in the background (never inside the buy path).
                 Telegram (TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID) and/or a Discord webhook
                 (DISCORD_WEBHOOK_URL). Duplicates are suppressed for a minute; CRITICAL alerts
                 (rug alerts, pauses, kill switch) are never suppressed.        (DSA / freqtrade / jesse)
                 Vault and hack-guard notes always come through: they ask the owner to act. They
                 and the daily shadow digest go to the owner's own Telegram chat only - or, with
                 no Telegram set up, to the Discord webhook, the only channel there is (send_owner).
TelegramControl  commands from YOUR chat only:
                 /status /profit /pause /resume /sellall /sell SYMBOL /unblock HANDLE /help
                                                                                (freqtrade RPC)
"""
from __future__ import annotations

import asyncio
import os
import logging
import time

import httpx

ICON = {"BUY": "🟢", "SELL": "🟣", "HALT": "⛔", "TWEET": "🐦", "KOL": "🧠", "RADAR": "📡", "SKIP": "⚪",
        "VAULT": "🔒", "HACK": "🛡"}
ALWAYS_SENT = ("VAULT", "HACK")      # whatever notify.kinds says: money to move, accounts blocked;
                                     # to the owner's Telegram chat only (they can tell a reader the balance),
                                     # or to Discord when that is the only channel


def severity(ev) -> str:
    if ev.kind == "HALT" or "RUG ALERT" in ev.detail:
        return "critical"
    return "info" if ev.kind in ("BUY", "SELL") else "low"


def format_event(ev) -> str:
    icon = "🚨" if "RUG ALERT" in ev.detail else ICON.get(ev.kind, "•")
    pnl = f"  {'+' if ev.pnl_usd >= 0 else '-'}${abs(ev.pnl_usd):,.2f}" if ev.pnl_usd else ""
    return f"{icon} {ev.kind} {ev.symbol}{pnl}\n{ev.detail}"


class Notifier:
    def __init__(self, rules: dict, http: httpx.AsyncClient | None = None):
        self.r = rules
        self.http = http or httpx.AsyncClient(timeout=10)
        self.tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "")
        self.tg_chat = os.getenv("TELEGRAM_CHAT_ID", "")
        self.discord = os.getenv("DISCORD_WEBHOOK_URL", "")
        self.kinds = set(rules.get("kinds", ["BUY", "SELL", "HALT"]))
        self.q: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._recent: dict[str, float] = {}

    @property
    def enabled(self) -> bool:
        return bool((self.tg_token and self.tg_chat) or self.discord)

    def publish(self, ev) -> None:
        """Non-blocking. Called from Trader.log for every event."""
        if not self.enabled:
            return
        sev = severity(ev)
        if sev != "critical" and ev.kind not in self.kinds and ev.kind not in ALWAYS_SENT:
            return
        key = f"{ev.kind}|{ev.symbol}|{ev.detail[:40]}"
        now = time.time()
        window = 10 if sev == "critical" else self.r.get("dedup_seconds", 60)   # critical: only exact repeats merged
        if now - self._recent.get(key, 0) < window:
            return
        self._recent[key] = now
        try:
            self.q.put_nowait((format_event(ev), ev.kind in ALWAYS_SENT))
        except asyncio.QueueFull:
            pass

    async def send(self, text: str, owner_only: bool = False) -> None:
        """To Telegram, and to Discord unless `owner_only` (then only when Telegram is not set up)."""
        if self.r.get("private_only") and (not self.tg_chat.isdigit() or self.tg_chat != os.getenv("TELEGRAM_OWNER_ID")):
            return
        telegram = bool(self.tg_token and self.tg_chat)
        if telegram:
            for chunk in [text[i:i + 4000] for i in range(0, len(text), 4000)] or [""]:
                await self._post(f"https://api.telegram.org/bot{self.tg_token}/sendMessage",
                                 {"chat_id": self.tg_chat, "text": chunk, "disable_web_page_preview": True})
        if self.discord and not self.r.get("private_only") and (not owner_only or not telegram):
            await self._post(self.discord, {"content": text[:1900]})

    async def send_owner(self, text: str) -> None:
        """The owner's own Telegram chat only (Discord when no Telegram is set up): the daily
        digest, vault and hack-guard notes."""
        await self.send(text, owner_only=True)

    async def _post(self, url: str, payload: dict) -> None:
        for attempt in range(3):                      # retry server errors / timeouts, never 4xx
            try:
                r = await self.http.post(url, json=payload)
                if r.status_code < 500 and r.status_code != 429:
                    return
            except httpx.InvalidURL:
                return                                # a malformed address never gets better on a retry
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.5 * 2 ** attempt)

    async def run(self) -> None:
        while True:
            text, owner_only = await self.q.get()
            try:
                await self.send(text, owner_only)
            except Exception:
                pass                                  # alerts must never take the bot down


class TelegramControl:
    """Long-polls Telegram for commands from the configured chat only."""

    HELP = ("/status — positions & equity\n/profit — performance summary\n/pause — stop new buys (exits keep running)\n"
            "Paste mint or /buy ADDRESS for paper order. /check ADDRESS, /why ADDRESS, /missed, /positions. /sell ADDRESS [percent]. "
            "/resume — allow buys again\n/sellall — sell every position now\n/sell SYMBOL — sell one position now\n"
            "/unblock HANDLE — clear a hack block, caution or compromised mark")

    def __init__(self, trader, protect, reporter, http: httpx.AsyncClient | None = None):
        self.trader, self.protect, self.reporter = trader, protect, reporter
        self.http = http or httpx.AsyncClient(timeout=40)
        self.token = os.getenv("TELEGRAM_BOT_TOKEN", "")
        self.chat = os.getenv("TELEGRAM_CHAT_ID", "")
        self.owner = os.getenv("TELEGRAM_OWNER_ID", "")
        self.offset = 0

    def accept(self, update):
        """Claim a fresh private owner message exactly once before dispatch."""
        msg = update.get("message") or {}
        sender, chat = msg.get("from", {}), msg.get("chat", {})
        if (not self.owner or self.owner != self.chat or chat.get("type") != "private"
                or str(sender.get("id")) != self.owner or str(chat.get("id")) != self.chat
                or sender.get("is_bot") or not msg.get("text")
                or any(k in msg for k in ("forward_origin", "forward_date", "edit_date", "via_bot", "sender_chat"))
                or not -3 <= time.time() - msg.get("date", 0) <= 30):
            return False
        store = self.trader.store
        if store is None:
            return False
        with store.txn() as db:
            db.execute("CREATE TABLE IF NOT EXISTS commands (chat TEXT, msg INTEGER, ts INTEGER, PRIMARY KEY(chat,msg))")
            db.execute("DELETE FROM commands WHERE ts < ?", (time.time() - 86400,))
            return db.execute("INSERT OR IGNORE INTO commands VALUES(?,?,?)",
                              (self.chat, msg["message_id"], msg["date"])).rowcount == 1

    @staticmethod
    def mint(value):
        digits = "123456789" "ABCDEFGHJKLMNPQRSTUVWXYZ" "abcdefghijkmnopqrstuvwxyz"
        if not 32 <= len(value) <= 44 or any(c not in digits for c in value):
            return False
        n = 0
        for c in value:
            n = n * 58 + digits.index(c)
        return n > 0 and (n.bit_length()+7)//8 + len(value)-len(value.lstrip("1")) == 32


    async def handle(self, text: str) -> str:
        t = self.trader
        cmd, *args = (text.strip().split() or [""])
        cmd = cmd.split("@")[0].lower()
        if self.mint(text.strip()):
            cmd, args = "/buy", [text.strip()]
        if cmd in ("/check", "/buy", "/why"):
            if len(args) != 1 or not self.mint(args[0]):
                return "Expected one Solana mint address."
            mint = args[0]
            if cmd == "/why":
                return t.research.explain(mint) if t.research else t.decisions.get(mint, "No decision this session.")
            if cmd == "/check":
                size = t.bank.quote_size("manual", t.broker.cash, t.banked())
                v, snap, _, _ = await t.vet(mint, "manual", size)
                market = (f"{snap.symbol} | cap ${snap.market_cap:,.0f} | liquidity ${snap.liquidity_usd:,.0f}"
                          if snap else "No market")
                if snap and snap.jupiter_verified is not None:
                    market += f" | Jupiter verified {snap.jupiter_verified} | organic {snap.jupiter_organic}"
                if snap and t.research:
                    pulse = t.research.pulse(mint, time.time())
                    market += (f" | experimental attention {t.research.score(snap, pulse)}/100"
                               f" | watched authors 5m {pulse['authors']} | repeat posts {pulse['duplicates']}")
                return f"CHECK ONLY {mint} | {market} | " + ("checks passed" if v else "; ".join(v.reasons))
            if t.bank.live:
                return "Manual buying is paper-only."
            if mint in t.positions:
                return f"Already held {mint} | {t.positions[mint].qty:g} tokens. No additional order."
            if mint in t._buying:
                return "Order already in progress."
            t.decisions.pop(mint, None)
            await t.try_buy(mint, "private Telegram request", signal="manual")
            if mint in t.positions:
                p = t.positions[mint]
                return f"FILLED {p.symbol} {mint} | ${p.cost_usd:.2f} at ${p.entry_price:.8g}"
            return t.decisions.get(mint, "No order placed. Check pause, bans and eligibility.")
        if cmd == "/missed":
            from ctmc.jstats import missed
            if t.cjournal is None:
                return "Journal unavailable"
            rows, _ = missed(t.cjournal.rows(None, time.time() - 30*86400))
            return chr(10).join(f"{x['mint']} {x['max_mult']:.2f}x {x['gates']}"
                                for x in rows[:10] if not x["incomplete"]) or "No verified misses yet."
        if cmd in ("/status", "/positions"):
            lines = [f"equity ${t.equity():,.2f} · cash ${t.broker.cash:,.2f} · "
                     f"{'PAUSED' if self.protect and self.protect.halted() else 'active'}"
                     + (" · daily loss limit hit: no new buys until the next UTC day"
                        if getattr(t, "halted", False) else "")
                     + (" · no new buys until a restart (vault moved while running)"
                        if getattr(t, "moved_while_running", False) else "")]
            for p in t.positions.values():
                px = t.last_px.get(p.token, p.entry_price)
                lines.append(f"{p.symbol} {p.token}: {p.multiple(px):.2f}x · bag ${p.value(px):,.2f} · banked ${p.realized_usd:,.2f}")
            if len(lines) == 1:
                lines.append("no open positions")
            if t.cfg.get("market_only"):
                lines.append("Market-only paper | X and trader wallets off")
                lines.append("Established watch: " + ", ".join(t.cfg.get("established", {})))
                lines.append("Leader guard: " + ("blocked" if t.leaders.entries_blocked() else "ready"))
                lines.append(f"Pending screens: {t.gate.pending if t.gate else 0}")
            if t.bank is not None:
                lines += t.bank.status_lines(t.broker.cash, t.banked())
            return "\n".join(lines)
        if cmd == "/profit":
            return self.reporter() if self.reporter else "no journal yet"
        if cmd == "/pause" and self.protect:
            self.protect.halt("telegram /pause")
            return "⛔ paused: no new buys. Exits keep running. /resume to trade again."
        if cmd == "/resume" and self.protect:
            self.protect.resume()
            still = [why for why, on in (
                ("the daily loss limit (until the next UTC day)", getattr(t, "halted", False)),
                ("a `vault moved` made while running (until a restart)", getattr(t, "moved_while_running", False)),
            ) if on]
            return "🟢 resumed." + (f" Buys stay stopped by {' and '.join(still)}." if still
                                   else " Buys allowed again.")
        if cmd == "/sellall" and not args:
            if not self.protect:
                return "Pause unavailable. Use individual sells."
            self.protect.halt("telegram /sellall")
            results = await asyncio.gather(*(t.close(p, "manual: /sellall from Telegram", urgent=True)
                                             for p in list(t.positions.values())), return_exceptions=True)
            return f"Buys paused. {len(results)} exits attempted. Still held: " + (", ".join(t.positions) or "none")
        if cmd == "/sell" and len(args) in (1, 2):
            key = args[0]
            pct = args[1].removesuffix("%") if len(args) == 2 else "100"
            if not pct.isascii() or not pct.isdigit() or len(pct)>3 or not 1 <= int(pct) <= 100:
                return "Use /sell ADDRESS [1-100]"
            if self.mint(key):
                hits = [t.positions[key]] if key in t.positions else []
            else:
                hits = [p for p in t.positions.values() if p.symbol.lower() == key.lower().lstrip("$")]
            if len(hits) != 1:
                return "No unique position. Use /sell with the exact mint from /positions."
            p = hits[0]
            before = p.qty
            if int(pct) == 100:
                await t.close(p, "manual: /sell from Telegram", urgent=True)
            else:
                await t.trim(p, int(pct)/100, "manual: /sell from Telegram")
            if p.qty >= before:
                return "Exit unconfirmed. Position still held."
            return f"selling {p.symbol} completed | {p.token} | sold {before-p.qty:g} | remaining {p.qty:g}"
        if cmd == "/unblock" and args:
            handle = args[0].strip().lstrip("@")
            guard = getattr(t, "hackguard", None)
            if guard is None:
                return "the hack guard is not running"
            if not guard.unblock(handle):
                return f"@{handle} has no block, caution or compromised mark to clear"
            t.log("HACK", f"@{handle}", "cleared by the owner (/unblock): block, caution and compromised mark removed")
            return f"🟢 @{handle} cleared: its posts are bought normally again."
        return self.HELP

    async def run(self) -> None:
        if not (self.token and self.chat.isdigit() and self.chat == self.owner):
            await asyncio.Event().wait()
        base = f"https://api.telegram.org/bot{self.token}"
        while True:
            try:
                r = await self.http.get(f"{base}/getUpdates", timeout=40, params={"timeout": 30, "offset": self.offset})
                r.raise_for_status()
                for u in (r.json() or {}).get("result", []):
                    self.offset = u["update_id"] + 1
                    msg = u.get("message") or {}
                    if not self.accept(u):
                        continue                         # only YOUR chat can control the bot
                    try:
                        reply = "PAPER | " + await self.handle(msg["text"])
                    except Exception as exc:
                        logging.error("Command failed (%s)", type(exc).__name__)
                        reply = "PAPER | Command interrupted. Check /positions before retrying."
                    await self.http.post(f"{base}/sendMessage", json={"chat_id": self.chat, "text": reply[:4000], "disable_web_page_preview": True})
            except (httpx.HTTPError, ValueError):
                await asyncio.sleep(5)
