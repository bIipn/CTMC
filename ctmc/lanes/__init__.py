"""Lanes at a glance: the start-up banner, the daily shadow digest and `ctmc lanes`.

  banner     one line per lane - its mode and why it is primary, unproven, inert or how much
             record it has - then the vault, the shadow checks and the leader coins.
  digest     yesterday's shadow lanes in one message: what they saw, what they would have bought
             and which single gate kept the rest out. Public coin data only, never a balance; it
             goes to the owner's own Telegram chat only.
  start      the lane tasks the runner keeps alive: the trend list (with a Jupiter key only) and
             the daily digest.
  cmd_lanes  the banner on the command line. No network, no task, no vault row.
"""
from __future__ import annotations

import asyncio
import functools
import os
import sqlite3
import time
from collections import Counter
from pathlib import Path
from typing import Callable

from ctmc.candidates import GATES, WOULD_BUY, CandidateJournal, day_of
from ctmc.config import DEFAULTS
from ctmc.constants import STABLES, WSOL
from ctmc.jstats import LANE_ORDER, _failed, _lane_key, _plain
from ctmc.lanes.trend import Trend

PRIMARY = "primary path"
UNPROVEN = "UNPROVEN - kept as before (no finding); `mode: shadow` records without trading"
INERT_CLUSTER = "INERT: {path} is empty - run `python -m ctmc kols discover` (needs HELIUS_API_KEY)"
INERT_TREND = "INERT: set JUPITER_API_KEY (free) - without it discovery makes no Jupiter call"
LIVE_GUARD = "configured live, running SHADOW - discovery lanes cannot trade real money in this version"
FORCE_LIVE = "UNPROVEN - paper-trading without a record"
SWITCHED_OFF = "switched off - nothing traded, nothing recorded"
NO_JOURNAL = "nothing recorded - the candidate journal is off"
RECORD = "{n} of {need} would-buy entries, {d} of {days} days (real money: not in this version)"
CLOSING = "Unproven lanes - not orders. Cap per coin if one were live: ${cap:,.2f}."
DIGEST_KEY = "digest:last"         # jkv: the UTC day the last digest covered
MAX_SYMBOLS = 10


def lane_names(cfg: dict) -> list[str]:
    """Every lane in config order, then any lane the file adds."""
    own = (cfg or {}).get("lanes") or {}
    return [*LANE_ORDER, *(n for n, sec in own.items() if isinstance(sec, dict) and n not in DEFAULTS["lanes"])]


def registry_path(cfg: dict) -> str:
    return str(((cfg or {}).get("kol") or {}).get("registry") or "data/kols.json")


def registry_count(cfg: dict) -> int:
    """How many entries the smart-money registry file holds (0 when there is no file)."""
    from ctmc.kol.registry import Registry
    return len(Registry(registry_path(cfg)).load().kols)


def _status(lane: str, cfg: dict, bank, cjournal, registry_size: int, live: bool, keyed: bool) -> str:
    c, mode = bank.lane_cfg(lane), bank.mode(lane)
    if mode == "off":
        return SWITCHED_OFF
    if not c["discovery"]:
        return PRIMARY if lane == "celebrity" else UNPROVEN
    if lane == "cluster" and registry_size <= 0:
        return INERT_CLUSTER.format(path=registry_path(cfg))
    if lane == "trend" and not keyed:
        return INERT_TREND
    if live and c.get("mode") == "live":
        return LIVE_GUARD
    if mode == "live":
        return FORCE_LIVE
    if cjournal is None:
        return NO_JOURNAL
    promo = {**DEFAULTS["lanes"]["promotion"], **((cfg.get("lanes") or {}).get("promotion") or {})}
    try:
        n, d = cjournal.counts(lane)
    except sqlite3.Error as exc:
        return f"record unreadable ({exc.__class__.__name__}: {exc})"
    return RECORD.format(n=n, need=promo["min_entries"], d=d, days=promo["min_days"])


def banner(cfg: dict, bank, cjournal, registry_size: int, live: bool, keyed: bool) -> list[str]:
    """The lane table and the lines under it, as plain text lines. Reads config and the journal's
    counts only: no network, and no vault row is created."""
    rows = [(lane, bank.mode(lane), _status(lane, cfg, bank, cjournal, registry_size, live, keyed))
            for lane in lane_names(cfg)]
    if cfg.get("market_only"):
        rows = [(n, "paper" if m == "live" else m, s) for n,m,s in rows]
    w1 = max(len(r[0]) for r in [("lane",), *rows]) + 2
    w2 = max(len(r[1]) for r in [("", "mode"), *rows]) + 3
    out = [f"{lane:<{w1}}{mode:<{w2}}{status}" for lane, mode, status in [("lane", "mode", "status"), *rows]]
    store = getattr(bank.vault, "store", None)
    vault = f"vault: persistent ({Path(getattr(store, 'path', '?')).as_posix()})" if bank.persistent else "vault: in-memory (tests only)"
    spacing = float({**DEFAULTS["lanes"], **(cfg.get("lanes") or {})}["shadow_vet_spacing_s"])
    vets = ("shadow vets: OFF - no JUPITER_API_KEY" if not keyed
            else "shadow vets: OFF - the candidate journal is off" if cjournal is None
            else f"shadow vets: 1 per {spacing:g} s")
    out.append(f"{vault} · {vets}")
    leaders = [name for name, mint in (cfg.get("leaders") or {}).items() if mint != WSOL and mint not in STABLES]
    out.append(f"leader mints (never bought): {', '.join(leaders) or 'none'}")
    out.append(f"smart-money registry: {registry_size:,} {'entry' if registry_size == 1 else 'entries'} "
               f"in {registry_path(cfg)}")
    return out


# ── the daily digest ─────────────────────────────────────────
def _symbol(row) -> str:
    return _plain(row["symbol"])[:16] or str(row["mint"])[:6]


def digest(rows: list, cap_usd: float) -> str:
    """One message for the shadow lanes' rows of a day: per lane the coins seen, the symbols that
    would have been bought (at most 10), how many one gate alone blocked and which gate did so
    most. "" when there is no row."""
    lanes: dict[str, list] = {}
    for r in rows:
        lanes.setdefault(r["lane"], []).append(r)
    if not lanes:
        return ""
    days = sorted({r["day"] for r in rows if r["day"]})
    when = days[0] if len(days) == 1 else f"{days[0]} to {days[-1]}" if days else "yesterday"
    out = [f"SHADOW LANES · {when} (UTC)"]
    for lane in sorted(lanes, key=_lane_key):
        lr = lanes[lane]
        seen = len({r["mint"] for r in lr})
        buys: dict[str, str] = {}
        for r in lr:
            if r["decision"] in WOULD_BUY:
                buys.setdefault(r["mint"], _symbol(r))
        last_vetted = {r["mint"]: r for r in lr if r["vetted"] and r["mint"] not in buys}
        sole = {m: f[0] for m, r in last_vetted.items() if len(f := _failed(r)) == 1}
        unchecked = {r["mint"] for r in lr} - set(buys) - set(last_vetted)
        out.append(f"{lane}: {seen:,} coin{'' if seen == 1 else 's'} seen")
        names = list(buys.values())
        more = f" and {len(names) - MAX_SYMBOLS} more" if len(names) > MAX_SYMBOLS else ""
        out.append(f"  would have bought {len(names)}: {', '.join(names[:MAX_SYMBOLS])}{more}" if names
                   else "  would have bought: none")
        if sole:
            code, n = Counter(sole.values()).most_common(1)[0]
            out.append(f"  blocked by one gate only: {len(sole):,}, most often {GATES.get(code, code)} ({code}, {n:,})")
        else:
            out.append("  blocked by one gate only: none")
        if unchecked:
            out.append(f"  not fully checked: {len(unchecked):,}")
    out.append(CLOSING.format(cap=max(0.0, float(cap_usd or 0.0))))
    return "\n".join(out)


def _midnight(ts: float) -> float:
    return ts - ts % 86400


def _day_rows(file, cfg: dict, lanes: list[str], since: float, until: float) -> list[dict]:
    """The rows of these lanes in [since, until), read on a connection of its own (a thread)."""
    cj = CandidateJournal(file, cfg)
    try:
        cj.db.execute("PRAGMA query_only = ON")
        return [dict(zip(r.keys(), r)) for lane in lanes for r in cj.rows(lane, since, until)]
    finally:
        cj.close()


async def send_digest(trader, cjournal, cfg: dict, send, now: float) -> str:
    """Yesterday's digest (UTC), once per day even across restarts. Returns the text sent."""
    today = _midnight(now)
    day = day_of(today - 86400)
    if cjournal.get(DIGEST_KEY) == day:
        return ""
    lanes = [lane for lane in lane_names(cfg) if trader.bank.mode(lane) == "shadow"]
    rows = await asyncio.to_thread(_day_rows, cjournal.file, cfg, lanes, today - 86400, today)
    text = ""
    if rows:
        te = trader.bank.te(trader.broker.cash, trader.banked())
        cap = max(trader.bank._cap(lane, te) for lane in {r["lane"] for r in rows})
        text = digest(rows, cap)
    if text:
        try:
            await send(text)
        except Exception as exc:                          # the day still counts as sent: never resent in a loop
            trader.log("KOL", "-", f"daily digest could not be sent ({exc.__class__.__name__}: {exc})")
    cjournal.put(DIGEST_KEY, day)
    return text


async def _digest_loop(trader, cjournal, cfg: dict, send, clock=time.time) -> None:
    while True:
        await send_digest(trader, cjournal, cfg, send, clock())
        now = clock()
        await asyncio.sleep(max(60.0, _midnight(now) + 86400 + 60 - now))   # a minute past the next UTC midnight


def start(trader, cjournal, http, budget, cfg: dict, keyed: bool, send=None) -> list[tuple[str, Callable]]:
    """(name, coroutine function) for every lane task the runner should keep alive."""
    tasks: list[tuple[str, Callable]] = []
    if keyed and cjournal is not None and trader.gate is not None and trader.bank.mode("trend") != "off":
        tasks.append(("trend list", Trend(trader, cjournal, http, budget, cfg).run))
    wants = {**DEFAULTS["notify"], **(cfg.get("notify") or {})}.get("shadow_digest")
    if wants and send is not None and cjournal is not None:
        tasks.append(("shadow digest", functools.partial(_digest_loop, trader, cjournal, cfg, send)))
    return tasks


def cmd_lanes(cfg, args, con) -> None:
    """python -m ctmc lanes [--live]: the start-up banner for that mode. No network, no task,
    no vault row; a candidate journal that does not exist yet is not created."""
    from ctmc.bankroll import Bankroll
    from ctmc.storage import Store

    live = bool(getattr(args, "live", False))
    mode = "live" if live else "paper"
    bank = Bankroll(cfg, Store.for_mode(mode), live=live)
    file = Path("data") / f"{mode}-candidates.sqlite"
    cj = None
    try:
        if (cfg.get("journal") or {}).get("enabled", True):
            cj = CandidateJournal(file if file.exists() else ":memory:", cfg)
            cj.db.execute("PRAGMA query_only = ON")
        lines = banner(cfg, bank, cj, registry_count(cfg), live, bool(os.environ.get("JUPITER_API_KEY")))
    except sqlite3.Error as exc:
        con.print(f"lanes: the candidate journal could not be read ({exc.__class__.__name__}: {exc}).",
                  style="bold red", markup=False, highlight=False)
        raise SystemExit(1) from exc
    finally:
        if cj is not None:
            cj.close()
    for line in lines:
        con.print(line, markup=False, emoji=False, highlight=False, soft_wrap=True)
