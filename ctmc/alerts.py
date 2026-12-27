"""Instant Telegram alerts between the hourly desk reports (docs/PERPS_SPEC.md 6.19).

Why it exists: the owner missed a +10% FARTCOIN hour because only buys were announced. A coin on the meme
watchlist, or BTC, ETH or SOL, that moves past its threshold now alerts whether or not anything was bought,
and the paper books' opens and closes are announced as they happen.

Network happens only here, and only to DexScreener (watchlist prices) and Telegram (delivery). Every number
from outside is checked finite and plausible; an unknown value stays None and prints "n/a", never 0. Every
dynamic part of a message is cleaned of control characters, length-limited and HTML-escaped, because
Telegram reads the text as HTML. The bot token never reaches a log line, an exception or a return value.

How "held" is known: DexScreener rows and perps_health.market rows say nothing about positions, so the
caller marks a mover row, or perps_market[symbol], with "held": True (or the number of open positions) when
it knows one is open. The engine can do that for BTC, ETH and SOL from its books. Without the mark an alert
says "not held", which is exactly the owner's case: a move with nothing bought still alerts.
"""
from __future__ import annotations

import html
import json
import logging
import math
import os
import re
import time
from collections.abc import Mapping
from typing import Any, NamedTuple

import httpx

from ctmc.perps.config import PERPS_DEFAULTS
from ctmc.perps.feeds.base import clean_text, num
from ctmc.perps.models import BOOK_TITLES, MAJORS, SCRATCH_R, SYMBOLS, ClosedTrade, Position

log = logging.getLogger(__name__)

# The one retry_after wait in deliver_text. The spec fixes its signature without a sleep argument, so
# tests replace this module attribute instead of waiting for real.
_sleep = time.sleep

DEX_URL = "https://api.dexscreener.com/token-pairs/v1/solana/"   # + one mint: that token's pools
DEX_MAX_MINTS = 30                # mints asked per round, one call each (DexScreener allows 300 calls a minute)
_DEX_STOP = frozenset({403, 418, 429, 451})   # answers that apply to every call: the round ends there
TG_API = "https://api.telegram.org/bot"
TG_MAX_TEXT = 4096                # Telegram's limit for one message
TIMEOUT_S = 15.0
DEX_MAX_BYTES = 4_000_000         # a real answer (30 pools of one token) is about 45 kB: refuse anything this big
TG_MAX_BYTES = 1_000_000          # a Telegram reply is a few hundred bytes
MAX_RETRY_AFTER_S = 30.0          # a longer requested wait drops the alert instead of blocking the sender
HOUR_S = 3600.0
CLOCK_SKEW_S = 60.0               # a saved time this far ahead of `now` is not a real record
SYMBOL_MAX = 24                   # in a message; a fetched row keeps up to WATCH_SYMBOL_MAX
WATCH_SYMBOL_MAX = 64
BOOK_MAX = 32
REASON_MAX = 32
STATE_VERSION = 1
STATE_MAX_KEYS = 512              # keeps kv alert_state small even with a long cooldown and a big watchlist
STATE_MAX_SENT = 1000
STATE_KEY_MAX = 80

# Plausibility limits for numbers from outside: a value past them is a bad row, not a market move.
PRICE_MAX = 1e12
CHANGE_PCT_MAX = 1e7              # DexScreener changes are percent; -100% is the floor
LIQUIDITY_MAX = 1e13
PERPS_CHANGE_MAX = 1.0            # perps_health changes are fractions: above +100% a percent slipped in
MONEY_MAX = 1e12
R_MAX = 1e6
LEVERAGE_MAX = 1000.0
HOLD_MAX_S = 1e9
HOLD_DAYS_FROM_S = 3 * 86400         # a hold this long reads in days and hours

_MINT = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}")             # a Solana address in base58
_DEX_PAGE = re.compile(r"https://dexscreener\.com/[A-Za-z0-9/_.\-]{1,150}")
_BOT_TOKEN = re.compile(r"[0-9]{1,20}:[A-Za-z0-9_-]{1,200}")
_OWNER_ID = re.compile(r"[1-9][0-9]{0,19}")                    # a person's chat id: positive, ASCII digits
_TOKEN_IN_URL = re.compile(r"(api\.telegram\.org/(?:file/)?bot)[^/\s\"']+")

_UNKNOWN_PAIR = {"price": None, "h1": None, "h24": None, "liquidity_usd": None, "url": None}
_PERPS_DP = {"BTC": 0, "ETH": 2, "SOL": 2, "DOGE": 5, "kPEPE": 6,
             "WIF": 5, "FARTCOIN": 5, "TRUMP": 4, "HYPE": 3, "ZEC": 2, "XRP": 4,
             "NEAR": 4, "PUMP": 6, "ENA": 5, "ONDO": 5, "WLD": 5}             # the desk's price decimals

UP, DOWN = "\U0001F680", "\U0001F53B"                          # rocket, red down triangle
LONG_ICON, SHORT_ICON, NEUTRAL = "\U0001F7E2", "\U0001F534", "\u26AA"
WIN_ICON, LOSS_ICON, PARTIAL_ICON = "\u2705", "\u274C", "\u2702\uFE0F"
DOT = " \u00B7 "

EXIT_WORDS = {
    "stop_initial": "stop loss",
    "stop_breakeven": "breakeven stop",
    "stop_trail": "trailing stop",
    "take_profit": "take profit",
    "partial": "partial target",
    "time": "time stop",
    "trend_flip": "trend-flip stop",
    "event": "flattened before news",
    "liquidation": "liquidated",
    "manual": "manual close",
    "risk_off": "risk-off close",
    "rank_left": "left the ranking",
    "cut_back": "cut back to size",
    "delisted": "delisted",
    "end_of_data": "end of data",
}


# ── small helpers ─────────────────────────────────────────────────────────────

def _finite(value: Any) -> float | None:
    """num() that also survives integers too big for a float: valid JSON, so a hostile answer can send one."""
    try:
        return num(value)
    except (OverflowError, TypeError, ValueError):
        return None


def _within(value: Any, lo: float, hi: float, *, lo_open: bool = False) -> float | None:
    out = _finite(value)
    if out is None or out > hi or out < lo or (lo_open and out == lo):
        return None
    return out


def _real(value: Any) -> float | None:
    """A finite int or float, never a bool or a numeric string: for our own settings and saved state."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return _finite(value)


def _plain(value: Any, limit: int) -> str:
    """Untrusted text, not yet escaped: str only, control characters out, whitespace collapsed, shortened."""
    if not isinstance(value, str):
        return ""
    out = " ".join(clean_text(value, 4 * limit).split())
    return out if len(out) <= limit else out[: limit - 1] + "\u2026"


def _symbol(value: Any) -> str | None:
    return _plain(value, SYMBOL_MAX) or None


def _esc(text: str) -> str:
    return html.escape(text, quote=True)


def _reaches(value: float, threshold: float) -> bool:
    """value >= threshold, forgiving float noise such as 0.57 * 100 == 56.99999999999999."""
    return value >= threshold * (1 - 1e-9)


def _pct(value: float | None) -> str:
    if value is None:
        return "n/a"
    text = f"{value:+,.1f}%"
    return "0.0%" if text in ("+0.0%", "-0.0%") else text


def _sig_price(value: float) -> str:
    """A dollar and up with two decimals; below a dollar four significant digits (0.0003989, 0.01234)."""
    if value >= 1:
        return f"{value:,.2f}"
    if value < 1e-8:
        return f"{value:.2e}"
    decimals = min(12, 3 - math.floor(math.log10(value)))
    whole, _, frac = f"{value:.{decimals}f}".rstrip("0").partition(".")
    return f"{whole}.{frac.ljust(2, '0')}"


def _price(symbol: str, value: float | None) -> str:
    """Desk prices: BTC without decimals, ETH and SOL with two, anything else by its size."""
    if value is None:
        return "n/a"
    dp = _PERPS_DP.get(symbol)
    return _sig_price(value) if dp is None else f"{value:,.{dp}f}"


def _money(value: float | None) -> str:
    if value is None:
        return "n/a"
    text = f"{value:+,.2f}"
    return "$0.00" if text in ("+0.00", "-0.00") else f"{text[0]}${text[1:]}"


def _r(value: float | None) -> str:
    if value is None:
        return "R n/a"
    text = f"{value:+.1f}R"
    return "0.0R" if text in ("+0.0R", "-0.0R") else text


def _hold(seconds: float | None) -> str:
    """2h10m, 35m, 45s, and from three days on 45d 7h (the long-hold book's trades). Seconds under a minute
    keep "<1m" (a bare "<" breaks Telegram HTML) out of it."""
    if seconds is None or seconds < 0 or seconds > HOLD_MAX_S:
        return "n/a"
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < HOLD_DAYS_FROM_S:
        return f"{s // 3600}h{s % 3600 // 60:02d}m"
    return f"{s // 86400}d {s % 86400 // 3600}h"


def _leverage(value: float | None) -> str:
    if value is None:
        return "(leverage n/a)"
    return f"{value:.1f}".rstrip("0").rstrip(".") + "x"


def _held(value: Any) -> bool:
    """True only for an explicit True or a positive count of open positions (see the module docstring)."""
    if value is True:
        return True
    count = _real(value)
    return count is not None and count > 0


# ── fetch_movers ──────────────────────────────────────────────────────────────

def fetch_movers(client: httpx.Client, watchlist: dict[str, str]) -> list[dict]:
    """The meme watchlist's prices and 1h / 24h moves (percent) from DexScreener, one row per symbol in
    watchlist order. A symbol without a pair, a failed call or a malformed value gives None, never 0, so a
    broken feed can never read as a flat market. Never raises.

    Each mint's pools come from one token-pairs call, and the deepest pool with that mint as its base token
    gives the row. The batch tokens endpoint returns a single pool per mint, picked by DexScreener's own
    ranking rather than by depth: on 2026-12-18 WIF's was an $82k Orca pool (1h -0.15%) beside its $3.2M
    Raydium pool (1h +1.63%). At most DEX_MAX_MINTS mints are asked per round, in watchlist order. A call
    that fails in a way every call would (no connection, HTTP 403/418/429/451, a redirect) ends the round:
    the mints not asked yet stay unknown."""
    entries = _watch_entries(watchlist)
    wanted: list[str] = []
    seen: set[str] = set()
    for _, mint in entries:
        if _MINT.fullmatch(mint) and mint not in seen:
            seen.add(mint)
            wanted.append(mint)
    if len(wanted) > DEX_MAX_MINTS:
        log.warning("DexScreener movers: %d watchlist mints, only the first %d are asked", len(wanted),
                    DEX_MAX_MINTS)
    found: dict[str, dict] = {}
    for mint in wanted[:DEX_MAX_MINTS]:
        pairs, go_on = _dex_pairs(client, mint)
        if pairs is not None:
            found.update(_best_pairs(pairs, [mint]))
        if not go_on:
            break
    return [{"symbol": symbol, "mint": mint, **found.get(mint, _UNKNOWN_PAIR)} for symbol, mint in entries]


def _watch_entries(watchlist: Any) -> list[tuple[str, str]]:
    """(symbol, mint) for each entry with text on both sides. The symbol stays as written (control
    characters out), so callers can match rows to their watchlist. A mint that is not a Solana address
    still gets its row (with None values) but never goes into a URL."""
    if not isinstance(watchlist, Mapping):
        return []
    out = []
    for key, value in watchlist.items():
        symbol = _plain(key, WATCH_SYMBOL_MAX)
        mint = clean_text(value, 64) if isinstance(value, str) else ""
        if symbol and mint:
            out.append((symbol, mint))
    return out


def _dex_pairs(client: Any, mint: str) -> tuple[list | None, bool]:
    """One GET for one mint's pools: (the pairs, or None when the call or its answer is unusable; whether
    the round may go on). It may not after no answer at all, a redirect (never followed) or an answer
    that would repeat for every mint (_DEX_STOP); an error of this call alone (5xx, 404, a bad body) does
    not stop the others."""
    what = "DexScreener movers"
    response = _send(client, "GET", DEX_URL + mint, None, what)
    if response is None:
        return None, False
    try:
        status = response.status_code
        if status != 200:
            log.warning("%s: HTTP %d", what, status)
            return None, not (status in _DEX_STOP or 300 <= status < 400)
        body = _read_capped(response, DEX_MAX_BYTES, what)
    finally:
        _close(response)
    if body is None:
        return None, True
    try:
        data = json.loads(body)
    except Exception as exc:          # invalid JSON, nesting too deep, an integer too long to read
        log.warning("%s: unreadable answer (%s)", what, type(exc).__name__)
        return None, True
    if isinstance(data, dict):        # the older {"pairs": [...]} wrapper
        data = data.get("pairs")
    if not isinstance(data, list):
        log.warning("%s: the answer is not a list of pairs", what)
        return None, True
    return data, True


def _send(client: Any, method: str, url: str, payload: dict | None, what: str) -> httpx.Response | None:
    """One request that never follows a redirect, streamed so its body can be size-capped."""
    try:
        request = client.build_request(method, url, json=payload, timeout=TIMEOUT_S)
        return client.send(request, stream=True, follow_redirects=False)
    except Exception as exc:          # the message may hold the URL (and so the token): log the type only
        log.warning("%s: request failed (%s)", what, type(exc).__name__)
        return None


def _close(response: httpx.Response) -> None:
    try:
        response.close()
    except Exception:                 # nothing useful left to do with a broken connection
        pass


def _read_capped(response: httpx.Response, cap: int, what: str) -> bytes | None:
    body = bytearray()
    try:
        for chunk in response.iter_bytes():
            body += chunk
            if len(body) > cap:
                log.warning("%s: answer larger than %d bytes, ignored", what, cap)
                return None
    except Exception as exc:
        log.warning("%s: answer cut off (%s)", what, type(exc).__name__)
        return None
    return bytes(body)


def _best_pairs(pairs: list, batch: list[str]) -> dict[str, dict]:
    """Per asked mint, the pair with that mint as its base token and the most liquidity (spec 6.19). Known
    liquidity beats unknown; only on equal liquidity does a usable price win, and a full tie keeps the first
    seen. A broken price on the deepest pool leaves the price unknown rather than handing the row to a thin
    pool, whose 1h move could fake an alert. A pool holding the mint as its quote token never counts: its
    priceUsd is the other token's price (token-pairs lists those too: 8 of WIF's 30 on 2026-12-18)."""
    asked = set(batch)
    best: dict[str, tuple[tuple, dict]] = {}
    for pair in pairs:
        if not isinstance(pair, dict):
            continue
        base = pair.get("baseToken")
        mint = base.get("address") if isinstance(base, dict) else None
        if not isinstance(mint, str) or mint not in asked:
            continue
        chain = pair.get("chainId")
        if isinstance(chain, str) and chain != "solana":
            continue
        row = _pair_row(pair)
        liquidity = row["liquidity_usd"]
        rank = (liquidity is not None, liquidity or 0.0, row["price"] is not None)
        if mint not in best or rank > best[mint][0]:
            best[mint] = (rank, row)
    return {mint: row for mint, (_, row) in best.items()}


def _pair_row(pair: dict) -> dict:
    change = pair.get("priceChange")
    change = change if isinstance(change, dict) else {}
    liquidity = pair.get("liquidity")
    url = pair.get("url")
    return {
        "price": _within(pair.get("priceUsd"), 0.0, PRICE_MAX, lo_open=True),
        "h1": _within(change.get("h1"), -100.0, CHANGE_PCT_MAX),
        "h24": _within(change.get("h24"), -100.0, CHANGE_PCT_MAX),
        "liquidity_usd": _within(liquidity.get("usd"), 0.0, LIQUIDITY_MAX) if isinstance(liquidity, dict) else None,
        "url": url if isinstance(url, str) and _DEX_PAGE.fullmatch(url) else None,
    }


# ── mover_alerts ──────────────────────────────────────────────────────────────

class _Settings(NamedTuple):
    enabled: bool
    meme_h1: float
    meme_h24: float
    perps_h1: float
    meme_perp_h1: float
    cooldown_s: float
    max_per_hour: int


class _Candidate(NamedTuple):
    strength: float      # the move against its own threshold: when the cap bites, the biggest moves go out
    order: int           # a tie keeps input order: BTC, ETH, SOL, then the watchlist
    symbol: str
    key: str
    text: str


def mover_alerts(movers: list[dict], perps_market: dict[str, dict], state: dict, now: float,
                 acfg: dict) -> tuple[list[str], dict]:
    """Alert texts for the coins that moved past their thresholds, and the new state. Pure: no clock, no
    I/O, and the inputs are never changed.

    A watchlist coin alerts when |h1| >= meme_h1_pct or |h24| >= meme_h24_pct (percent, as fetch_movers
    gives them); BTC, ETH or SOL when |chg_1h| * 100 >= perps_h1_pct (perps_health.market holds fractions).
    Each coin and direction (key "SYMBOL:up" or "SYMBOL:down") alerts at most once per cooldown_h, and at
    most max_per_hour alerts go out in any rolling hour, strongest first. A coin held back by the cap is not
    marked, so it still goes out once there is room. Whether anything is held only changes the last words
    ("held" / "not held"), never whether the alert goes out.

    The state is {"v": 1, "last": {key: epoch}, "sent": [epoch, ...]}: plain JSON for kv alert_state,
    pruned of expired keys so it stays small however long the engine runs. A malformed state reads as empty.
    """
    cfg = _settings(acfg)
    t = _finite(now)
    if t is None:
        return [], _load_state(state, None, cfg.cooldown_s)
    current = _load_state(state, t, cfg.cooldown_s)
    if not cfg.enabled:
        return [], current
    candidates = _perps_candidates(perps_market, cfg) + _meme_candidates(movers, cfg, start=len(SYMBOLS))
    candidates.sort(key=lambda c: (-c.strength, c.order))
    last = dict(current["last"])
    sent = list(current["sent"])
    texts: list[str] = []
    alerted: set[str] = set()
    for cand in candidates:
        if len(sent) >= cfg.max_per_hour:
            break
        previous = last.get(cand.key)
        if cand.symbol in alerted or (previous is not None and t - previous < cfg.cooldown_s):
            continue
        texts.append(cand.text)
        alerted.add(cand.symbol)
        last[cand.key] = t
        sent.append(t)
    return texts, _load_state({"last": last, "sent": sent}, t, cfg.cooldown_s)


def _settings(acfg: Any) -> _Settings:
    """The alerts section over the defaults. perps_config has already validated it; a value that is still
    unusable (missing, not a number, not positive) falls back to its default rather than silencing alerts."""
    base = PERPS_DEFAULTS["alerts"]
    raw = acfg if isinstance(acfg, Mapping) else {}

    def positive(name: str) -> float:
        value = _real(raw.get(name, base[name]))
        return value if value is not None and value > 0 else float(base[name])

    cap = _real(raw.get("max_per_hour", base["max_per_hour"]))
    enabled = raw.get("enabled", True)
    return _Settings(
        enabled=enabled if isinstance(enabled, bool) else True,
        meme_h1=positive("meme_h1_pct"),
        meme_h24=positive("meme_h24_pct"),
        perps_h1=positive("perps_h1_pct"),
        meme_perp_h1=positive("meme_perp_h1_pct"),
        cooldown_s=positive("cooldown_h") * HOUR_S,
        max_per_hour=min(int(cap), STATE_MAX_SENT) if cap is not None and cap >= 1 else int(base["max_per_hour"]),
    )


def _perps_candidates(perps_market: Any, cfg: _Settings) -> list[_Candidate]:
    market = perps_market if isinstance(perps_market, Mapping) else {}
    out = []
    for order, symbol in enumerate(SYMBOLS):
        row = market.get(symbol)
        if not isinstance(row, Mapping):
            continue
        hour = _perps_change(row.get("chg_1h"))
        threshold = cfg.perps_h1 if symbol in MAJORS else cfg.meme_perp_h1
        if hour is None or not _reaches(abs(hour), threshold):
            continue
        day = _perps_change(row.get("chg_24h"))
        price = _within(row.get("price"), 0.0, PRICE_MAX, lo_open=True)
        price_text = "price n/a" if price is None else "$" + _price(symbol, price)
        text = _mover_text(symbol, hour, "1h", price_text, "24h", day, _held(row.get("held")))
        out.append(_Candidate(abs(hour) / threshold, order, symbol, _key(symbol, hour), text))
    return out


def _perps_change(value: Any) -> float | None:
    """A perps_health fraction as percent. Outside (-100%, +100%] it is a bad value, not a move."""
    fraction = _finite(value)
    if fraction is None or not -1.0 < fraction <= PERPS_CHANGE_MAX:
        return None
    return fraction * 100


def _meme_candidates(movers: Any, cfg: _Settings, start: int) -> list[_Candidate]:
    rows = movers if isinstance(movers, list) else []
    out = []
    seen: set[str] = set()
    for order, row in enumerate(rows, start=start):
        if not isinstance(row, Mapping):
            continue
        symbol = _symbol(row.get("symbol"))
        if symbol is None or symbol in seen:        # the same coin twice: the first row counts
            continue
        seen.add(symbol)
        h1 = _within(row.get("h1"), -100.0, CHANGE_PCT_MAX)
        h24 = _within(row.get("h24"), -100.0, CHANGE_PCT_MAX)
        hit1 = h1 is not None and _reaches(abs(h1), cfg.meme_h1)
        hit24 = h24 is not None and _reaches(abs(h24), cfg.meme_h24)
        if not (hit1 or hit24):
            continue
        ratios = ([abs(h1) / cfg.meme_h1] if hit1 else []) + ([abs(h24) / cfg.meme_h24] if hit24 else [])
        price = _within(row.get("price"), 0.0, PRICE_MAX, lo_open=True)
        price_text = "price n/a" if price is None else "$" + _sig_price(price)
        held = _held(row.get("held"))
        if hit1:            # the fresher 1h move leads; the 24h move is context
            lead, text = h1, _mover_text(symbol, h1, "1h", price_text, "24h", h24, held)
        else:
            lead, text = h24, _mover_text(symbol, h24, "24h", price_text, "1h", h1, held)
        out.append(_Candidate(max(ratios), order, symbol, _key(symbol, lead), text))
    return out


def _key(symbol: str, move: float) -> str:
    return f"{symbol}:{'up' if move > 0 else 'down'}"


def _mover_text(symbol: str, lead: float, lead_window: str, price_text: str, other_window: str,
                other: float | None, held: bool) -> str:
    """🚀 FARTCOIN +10.4% in 1h · $1.23 · 24h +18.0% · not held (🔻 for a fall)."""
    icon = UP if lead > 0 else DOWN
    return DOT.join([f"{icon} {_esc(symbol)} {_pct(lead)} in {lead_window}", price_text,
                     f"{other_window} {_pct(other)}", "held" if held else "not held"])


def _load_state(state: Any, now: float | None, cooldown_s: float) -> dict:
    """The saved state, checked and pruned: finite times only, nothing from the future, cooldown keys only
    while they still cool, sends only from the last hour, and both capped in size. Without a usable `now`
    nothing time-based is pruned."""
    raw = state if isinstance(state, Mapping) else {}
    last_in, sent_in = raw.get("last"), raw.get("sent")
    last: dict[str, float] = {}
    if isinstance(last_in, Mapping):
        for key, value in last_in.items():
            ts = _real(value)
            if not isinstance(key, str) or not key or len(key) > STATE_KEY_MAX or ts is None or ts <= 0:
                continue
            if now is None or now - cooldown_s < ts <= now + CLOCK_SKEW_S:
                last[key] = float(ts)
    if len(last) > STATE_MAX_KEYS:
        last = dict(sorted(last.items(), key=lambda item: item[1], reverse=True)[:STATE_MAX_KEYS])
    sent: list[float] = []
    if isinstance(sent_in, list):
        for value in sent_in:
            ts = _real(value)
            if ts is not None and ts > 0 and (now is None or now - HOUR_S < ts <= now + CLOCK_SKEW_S):
                sent.append(float(ts))
    return {"v": STATE_VERSION, "last": last, "sent": sorted(sent)[-STATE_MAX_SENT:]}


# ── trade_alert ───────────────────────────────────────────────────────────────

def trade_alert(kind: str, book: str, item: Position | ClosedTrade, *, explain: str | None = None) -> str:
    """One line when a book opens ("open", from the Position) or closes ("close", from the combined
    ClosedTrade row) a position. Fields are read defensively, so a missing or broken value prints n/a;
    only an unknown kind raises, because that is a programming error rather than bad data.

    `explain` (the journal's short explanation, 6.22) follows the line on its own lines, cleaned of
    control characters, HTML-escaped and cut so the whole message stays under Telegram's 4096 characters."""
    if kind not in ("open", "close"):
        raise ValueError("trade_alert kind must be 'open' or 'close'")
    symbol = _symbol(getattr(item, "symbol", None)) or "n/a"
    side = _plain(getattr(item, "side", None), 12).lower()
    book_name = BOOK_TITLES.get(book) or _plain(book, BOOK_MAX) or "n/a"
    head = _open_text(item, symbol, side, book_name) if kind == "open" else _close_text(item, symbol, side, book_name)
    return head + _explain_text(explain, TG_MAX_TEXT - 96 - len(head))


def _explain_text(explain: Any, budget: int) -> str:
    """The explanation under a trade alert: each line cleaned, escaped, the whole cut to `budget` escaped
    characters (an ellipsis marks a cut). "" when there is nothing to add."""
    if not isinstance(explain, str) or budget < 40:
        return ""
    lines = [" ".join(clean_text(line, 2000).split()) for line in explain.split("\n")]
    lines = [line for line in lines if line]
    if not lines:
        return ""
    out: list[str] = []
    used = 0
    for line in lines:
        esc = _esc(line)
        if used + len(esc) + 1 > budget:
            room = budget - used - 2
            cut = line
            while cut and len(_esc(cut)) > room:
                cut = cut[: max(0, min(len(cut) - 1, int(len(cut) * 0.9)))]
            if cut:
                out.append(_esc(cut.rstrip()) + "\u2026")
            break
        out.append(esc)
        used += len(esc) + 1
    return "\n" + "\n".join(out) if out else ""


def _open_text(item: Any, symbol: str, side: str, book: str) -> str:
    """🟢 LONG SOL 10x · base · entry 187.42 · stop 184.90 (-$9.80) · liq 170.10"""
    icon = {"long": LONG_ICON, "short": SHORT_ICON}.get(side, NEUTRAL)
    leverage = _within(getattr(item, "leverage", None), 0.1, LEVERAGE_MAX)
    risk = _within(getattr(item, "r_usd", None), 0.0, MONEY_MAX, lo_open=True)
    head = f"{icon} {_esc(side.upper() or 'n/a')} {_esc(symbol)} {_leverage(leverage)}"
    entry = _price(symbol, _attr_price(item, "entry"))
    stop = _price(symbol, _attr_price(item, "stop"))
    liq = _price(symbol, _attr_price(item, "liq_price"))
    risk_text = "risk n/a" if risk is None else _money(-risk)
    return DOT.join([head, _esc(book), f"entry {entry}", f"stop {stop} ({risk_text})", f"liq {liq}"])


def _close_text(item: Any, symbol: str, side: str, book: str) -> str:
    """✅ CLOSED SOL long +$18.40 (+1.9R) · trailing stop · held 2h10m. A book other than base is named,
    so a second book's closes cannot be mistaken for the main book's."""
    net = _within(getattr(item, "net", None), -MONEY_MAX, MONEY_MAX)
    r = _within(getattr(item, "r_multiple", None), -R_MAX, R_MAX)
    if getattr(item, "partial", False) is True:      # part of the position stays open: never "CLOSED"
        head = f"{PARTIAL_ICON} PARTIAL"
    else:
        head = f"{_outcome_icon(r, net)} CLOSED"
    head = f"{head} {_esc(symbol)} {_esc(side or 'n/a')}"
    result = f"{_money(net)} ({_r(r)})"
    opened = _finite(getattr(item, "opened_at", None))
    closed = _finite(getattr(item, "closed_at", None))
    hold = None if opened is None or closed is None else closed - opened
    parts = [f"{head} {result}"] if book == "base" else [head, _esc(book), result]
    return DOT.join(parts + [_reason(getattr(item, "reason", None)), f"held {_hold(hold)}"])


def _attr_price(item: Any, name: str) -> float | None:
    return _within(getattr(item, name, None), 0.0, PRICE_MAX, lo_open=True)


def _outcome_icon(r: float | None, net: float | None) -> str:
    """Win, loss or scratch, decided like ClosedTrade.outcome: by R when known, else by net."""
    if r is not None:
        return NEUTRAL if abs(r) <= SCRATCH_R else WIN_ICON if r > 0 else LOSS_ICON
    if net is None or net == 0:
        return NEUTRAL
    return WIN_ICON if net > 0 else LOSS_ICON


def _reason(code: Any) -> str:
    if isinstance(code, str) and code in EXIT_WORDS:
        return EXIT_WORDS[code]
    text = _plain(code.replace("_", " ") if isinstance(code, str) else None, REASON_MAX)
    return _esc(text) if text else "n/a"


# ── the "follow the buyers" account ───────────────────────────────────────────

def flow_trades(opened: list[Position], reduced: list[ClosedTrade], equity: float | None, longs: int,
                shorts: int) -> str:
    """The day's trades in one message: what was opened, closed and cut back, and what is held now."""
    whole = [t for t in reduced if not t.partial]
    groups = [
        (f"{LONG_ICON} New longs", [_opened(p) for p in opened if p.side == "long"]),
        (f"{SHORT_ICON} New shorts", [_opened(p) for p in opened if p.side == "short"]),
        (f"{WIN_ICON} Closed", [_taken(t) for t in whole if t.net > 0]),
        (f"{LOSS_ICON} Closed", [_taken(t) for t in whole if t.net <= 0]),
        (f"{PARTIAL_ICON} Cut back", [_taken(t) for t in reduced if t.partial]),
    ]
    lines = [DOT.join([head, *items]) for head, items in groups if items]
    return "\n".join([_flow_head("today's trades" if lines else "nothing to change today"), *lines,
                      f"{longs} longs, {shorts} shorts{DOT}{_account(equity)}"])


def flow_cut(trade: ClosedTrade, left_usd: float) -> str:
    return (f"{PARTIAL_ICON} " + _flow_head(f"{_esc(_symbol(trade.symbol) or 'n/a')} {trade.side} had grown to twice "
                                            f"its size, cut back to ${left_usd:,.0f}") + DOT + _money(trade.net))


def flow_closed(reason: str, trades: list[ClosedTrade], equity: float | None) -> str:
    """Trades closed outside the daily round: shorts whose coin has fallen far enough, a liquidation, a coin that is
    gone, no new ranking for days."""
    names = [_esc(_symbol(t.symbol) or "n/a") for t in trades]
    fell = ", ".join(f"{name} {t.exit / t.entry - 1:.0%}" for name, t in zip(names, trades))
    whose = "the short's" if len(trades) == 1 else "the shorts'"
    icon, why = {
        "take_profit": ("\U0001F4B0", f"{fell}: {whose} profit is taken"),
        "liquidation": ("\U0001F4A5", "LIQUIDATED: the account no longer covered its margin"),
        "delisted": ("\U0001F44B", f"{', '.join(names)} leaves Hyperliquid"),
        "risk_off": ("\u26D4", "no new ranking for days, so nothing is held any more"),
    }[reason]
    count = f"{len(trades)} trade{'' if len(trades) == 1 else 's'} closed"
    return f"{icon} {_flow_head(why)}\n{count}, {_money(math.fsum(t.net for t in trades))}{DOT}{_account(equity)}"


def flow_late(day: int) -> str:
    """`day` counts from 1970-01-01, as everywhere in the flow modules."""
    date = time.gmtime(day * 86400)
    return "\u23F3 " + _flow_head(f"no trades yet today, Binance's numbers for {time.strftime('%b', date)} "
                                  f"{date.tm_mday} are late. What it holds stays as it is.")


def flow_unread(why: str) -> str:
    """No first trades hours after the start; `why` is the last error, if there was one."""
    text = "\u23F3 " + _flow_head("no trades yet, it cannot read the numbers it ranks by. It keeps trying.")
    return f"{text}\n{_esc(clean_text(why, 200))}" if why else text


def _flow_head(text: str) -> str:
    return f"<b>{BOOK_TITLES['flow']}</b>{DOT}{text}"


def _opened(pos: Position) -> str:
    return f"{_esc(_symbol(pos.symbol) or 'n/a')} ${pos.qty * pos.entry:,.0f}"


def _taken(trade: ClosedTrade) -> str:
    return f"{_esc(_symbol(trade.symbol) or 'n/a')} {trade.side} {_money(trade.net)}"


def _account(equity: float | None) -> str:
    return "account n/a" if equity is None else f"account ${equity:,.2f}"


# ── deliver_text ──────────────────────────────────────────────────────────────

def deliver_text(text: str, client: httpx.Client, env=os.environ) -> bool:
    """Send one HTML message to the owner's private chat; True only when Telegram confirms it.

    The same owner-only checks as the desk: TELEGRAM_OWNER_ID is numeric and equals TELEGRAM_CHAT_ID, and
    getChat says that chat is private and has that id, so an alert can never land in a group. One
    sendMessage; one retry_after of at most 30 s is honoured (shared by both calls), never a loop. Any
    failure is logged without the token or the URL and returns False; nothing is raised."""
    try:
        return _deliver(text, client, env)
    except Exception as exc:
        log.warning("Telegram alert not sent: unexpected %s", type(exc).__name__)
        return False


def _deliver(text: Any, client: Any, env: Any) -> bool:
    source = env if isinstance(env, Mapping) else {}
    token = _env_value(source, "TELEGRAM_BOT_TOKEN")
    owner = _env_value(source, "TELEGRAM_OWNER_ID")
    chat = _env_value(source, "TELEGRAM_CHAT_ID")
    if not _BOT_TOKEN.fullmatch(token):
        log.warning("Telegram alert not sent: TELEGRAM_BOT_TOKEN is missing or malformed")
        return False
    if not _OWNER_ID.fullmatch(owner) or chat != owner:
        log.warning("Telegram alert not sent: TELEGRAM_OWNER_ID must be a numeric user id equal to "
                    "TELEGRAM_CHAT_ID")
        return False
    if not isinstance(text, str) or not text.strip() or len(text) > TG_MAX_TEXT:
        log.warning("Telegram alert not sent: the text is empty or longer than %d characters", TG_MAX_TEXT)
        return False
    waits = [1]                         # one honoured retry_after per message, shared by both calls
    reply = _telegram(client, token, "getChat", {"chat_id": owner}, waits)
    if reply is None:
        return False
    chat_info = reply.get("result")
    if not (reply.get("ok") is True and isinstance(chat_info, dict) and chat_info.get("type") == "private"
            and _same_id(chat_info.get("id"), owner)):
        log.warning("Telegram alert not sent: the configured chat is not the owner's private chat")
        return False
    payload = {"chat_id": owner, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    reply = _telegram(client, token, "sendMessage", payload, waits)
    if reply is None:
        return False
    message = reply.get("result")
    sent_to = message.get("chat") if isinstance(message, dict) else None
    if reply.get("ok") is True and isinstance(sent_to, dict) and _same_id(sent_to.get("id"), owner):
        return True
    log.warning("Telegram alert not sent: Telegram did not confirm the message to the owner")
    return False


def _env_value(source: Mapping, name: str) -> str:
    value = source.get(name)
    return value.strip() if isinstance(value, str) else ""


def _same_id(value: Any, owner: str) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, str)) and str(value) == owner


def _telegram(client: Any, token: str, method: str, payload: dict, waits: list[int]) -> dict | None:
    """One Bot API call: the JSON object of an HTTP 200 answer, else None (already logged). A 429 with a
    usable retry_after spends the message's single wait, then the call is tried once more."""
    what = f"Telegram {method}"
    for _ in range(2):
        response = _send(client, "POST", f"{TG_API}{token}/{method}", payload, what)
        if response is None:
            return None
        try:
            status = response.status_code
            body = _read_capped(response, TG_MAX_BYTES, what)
        finally:
            _close(response)
        data = _json_object(body)
        if status == 429 or (data is not None and data.get("error_code") == 429):
            wait = _retry_after(response, data)
            if wait is None:
                log.warning("%s: rate limited without a retry_after of %d s or less; dropped", what,
                            int(MAX_RETRY_AFTER_S))
                return None
            if waits[0] < 1:
                log.warning("%s: rate limited again after the one allowed wait; dropped", what)
                return None
            waits[0] -= 1
            log.info("%s: rate limited, waiting %.0f s once", what, wait)
            _sleep(wait)
            continue
        if status != 200 or data is None:
            log.warning("%s: HTTP %d%s", what, status, _description(data, token))
            return None
        return data
    return None


def _json_object(body: bytes | None) -> dict | None:
    if body is None:
        return None
    try:
        data = json.loads(body)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _retry_after(response: httpx.Response, data: dict | None) -> float | None:
    """Seconds Telegram asks us to wait (the JSON parameters first, then the header), if 0 to 30 s."""
    params = data.get("parameters") if data is not None else None
    value = params.get("retry_after") if isinstance(params, dict) else None
    if value is None:
        value = response.headers.get("retry-after")
    seconds = None if isinstance(value, bool) else _finite(value)
    if seconds is None or not 0 <= seconds <= MAX_RETRY_AFTER_S:
        return None
    return seconds


def _description(data: dict | None, token: str) -> str:
    """Telegram's error text for the log: the token removed first, then cleaned and shortened."""
    text = data.get("description") if data is not None else None
    if not isinstance(text, str):
        return ""
    text = text.replace(token, "***").replace(token.split(":", 1)[-1], "***")
    return f" ({_plain(text, 120)})"


class _TelegramTokenFilter(logging.Filter):
    """httpx logs every request URL at INFO, and a Bot API URL carries the token: mask it in place."""

    _ctmc_token_redactor = True

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        if "api.telegram.org" in message:
            record.msg = _TOKEN_IN_URL.sub(r"\1***", message)
            record.args = None
        return True


def _install_token_filter() -> None:
    """Once per process (a reload does not stack a second filter)."""
    logger = logging.getLogger("httpx")
    if not any(getattr(f, "_ctmc_token_redactor", False) for f in logger.filters):
        logger.addFilter(_TelegramTokenFilter())


_install_token_filter()
