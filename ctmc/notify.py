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
        telegram = bool(self.tg_token and self.tg_chat)
        if telegram:
            for chunk in [text[i:i + 4000] for i in range(0, len(text), 4000)] or [""]:
                await self._post(f"https://api.telegram.org/bot{self.tg_token}/sendMessage",
                                 {"chat_id": self.tg_chat, "text": chunk, "disable_web_page_preview": True})
        if self.discord and (not owner_only or not telegram):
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
            "/resume — allow buys again\n/sellall — sell every position now\n/sell SYMBOL — sell one position now\n"
            "/unblock HANDLE — clear a hack block, caution or compromised mark")

    def __init__(self, trader, protect, reporter, http: httpx.AsyncClient | None = None):
        self.trader, self.protect, self.reporter = trader, protect, reporter
        self.http = http or httpx.AsyncClient(timeout=40)
        self.token = os.getenv("TELEGRAM_BOT_TOKEN", "")
        self.chat = os.getenv("TELEGRAM_CHAT_ID", "")
        self.offset = 0

    async def handle(self, text: str) -> str:
        t = self.trader
        cmd, *args = (text.strip().split() or [""])
        cmd = cmd.split("@")[0].lower()
        if cmd == "/status":
            lines = [f"equity ${t.equity():,.2f} · cash ${t.broker.cash:,.2f} · "
                     f"{'PAUSED' if self.protect and self.protect.halted() else 'active'}"
                     + (" · daily loss limit hit: no new buys until the next UTC day"
                        if getattr(t, "halted", False) else "")
                     + (" · no new buys until a restart (vault moved while running)"
                        if getattr(t, "moved_while_running", False) else "")]
            for p in t.positions.values():
                px = t.last_px.get(p.token, p.entry_price)
                lines.append(f"{p.symbol}: {p.multiple(px):.2f}x · bag ${p.value(px):,.2f} · banked ${p.realized_usd:,.2f}")
            if len(lines) == 1:
                lines.append("no open positions")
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
        if cmd == "/sellall":
            n = len(t.positions)
            for p in list(t.positions.values()):
                await t.close(p, "manual: /sellall from Telegram", urgent=True)
            return f"selling {n} position(s)."
        if cmd == "/sell" and args:
            hits = [p for p in t.positions.values() if p.symbol.lower() == args[0].lower().lstrip("$")]
            for p in hits:
                await t.close(p, "manual: /sell from Telegram", urgent=True)
            return f"selling {hits[0].symbol}." if hits else f"no open position called {args[0]}"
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
        if not (self.token and self.chat):
            await asyncio.Event().wait()
        base = f"https://api.telegram.org/bot{self.token}"
        while True:
            try:
                r = await self.http.get(f"{base}/getUpdates", params={"timeout": 30, "offset": self.offset})
                for u in (r.json() or {}).get("result", []):
                    self.offset = u["update_id"] + 1
                    msg = u.get("message") or {}
                    if str((msg.get("chat") or {}).get("id")) != str(self.chat) or not msg.get("text"):
                        continue                         # only YOUR chat can control the bot
                    reply = await self.handle(msg["text"])
                    await self.http.post(f"{base}/sendMessage", json={"chat_id": self.chat, "text": reply})
            except (httpx.HTTPError, ValueError):
                await asyncio.sleep(5)
