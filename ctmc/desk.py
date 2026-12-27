"""The owner's hourly desk report (docs/PERPS_SPEC.md 6.20): perps first, then market, memes and health.

build() reads local files only (perps.sqlite, the intel file, the meme runner's databases, /proc) and never
raises: a part that fails says so in one line and the rest still renders. It writes Telegram HTML for a phone:
short lines, blank lines between blocks, tables in <pre> no wider than 32 characters, every dynamic string
cleaned and escaped. deliver() is the only network code here: owner-only Telegram, the chart first, then each
part, and the report counts as sent only when every part is confirmed from the owner's own chat.
"""
from __future__ import annotations

import html
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import time
import unicodedata
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, time as dtime
from itertools import zip_longest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Mapping, NamedTuple
from zoneinfo import ZoneInfo

import httpx

from ctmc.candidates import GATES
from ctmc.forward import report as jupiter_report
from ctmc.perps.charts import desk_chart, price_label
from ctmc.perps.config import PERPS_DEFAULTS, perps_config, variant_config
from ctmc.perps.events import load_calendar
from ctmc.perps.flow import BOOK as FLOW, normal
from ctmc.perps.flow_book import flow_refills
from ctmc.perps.models import BOOK_TITLES, EXIT_REASONS, STOP_REASONS, SYMBOLS, TF_SECONDS
from ctmc.perps.news import NewsMonitor
from ctmc.perps.paper import paper_refills
from ctmc.perps.polymarket import PolymarketWatch
from ctmc.perps.risk import RiskGate, open_risk
from ctmc.perps.stats import attribution, by_day, equity_at, positions_from_pieces, summarize
from ctmc.perps.store import PerpsStore

log = logging.getLogger(__name__)

PART_LIMIT = 4000                # Telegram's message limit is 4096; the spec keeps every part at 4000
SHORT_MARKET_MAX = 8            # coins the hourly message lists
CAPTION_LIMIT = 1000             # Telegram's photo caption limit is 1024
PRE_WIDTH = 32                   # a phone never wraps a 32-column monospace table
_PACK_LIMIT = 3900               # parts are packed a little short so deliver can add the chart note
TITLE = "CTMC Desk · Paper"
NO_ORDERS = "<b>No real orders</b> · paper only"
DEFAULT_TZ = "America/Los_Angeles"
INTEL_FILE = "perps-intel.sqlite"
PARITY_FILE = "perps-parity.json"
FRESH_S = 45.0                   # a heartbeat older than this is stale (6.20, 6.21)
JUDGE_POSITIONS, JUDGE_LOSSES = 100, 30          # section 7: a book is judged only past both
RANK_REMOVED, RANK_LOSSES = 100, 30              # 6.13: a filter is ranked only past both
SKIP_NOISE = frozenset({"used", "replayed", "shutdown"})   # bookkeeping skips, not setups the desk passed on
_PROC = Path("/proc")            # vm_stats reads here; tests point it at a fake root
_sleep = time.sleep              # deliver's pauses; tests replace it
_SPACING_S = 1.1                 # Telegram allows about one message a second in a private chat
_MAX_RETRY_AFTER_S = 30.0
_CHART_NOTE = "<i>Chart unavailable: Telegram did not take the picture.</i>"
_API = "https://api.telegram.org/bot{token}/{method}"
_TOKEN_SHAPE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")
_PARTS = (("📈 Perps", "Perps", "_perps_part"), ("🌐 Market", "Market", "_market_part"),
          ("🐸 Memes", "Memes", "_memes_part"), ("🩺 Health", "Health", "_health_part"))
_STOP_KIND = {"stop_initial": "initial", "stop_breakeven": "breakeven", "stop_trail": "trailing",
              "trend_flip": "trend flip"}
_EXIT_LONG = {"stop_initial": "initial stop", "stop_breakeven": "breakeven stop", "stop_trail": "trailing stop",
              "trend_flip": "trend-flip stop", "take_profit": "take profit", "partial": "partial take profit",
              "time": "time stop", "event": "event exit", "liquidation": "LIQUIDATED", "manual": "manual close",
              "risk_off": "risk-off close", "rank_left": "left the ranking", "cut_back": "cut back to size",
              "delisted": "delisted", "end_of_data": "end of data"}
_EXIT_SHORT = {"stop_initial": "initial stop", "stop_breakeven": "breakeven", "stop_trail": "trailing",
               "trend_flip": "trend flip", "take_profit": "take profit", "partial": "partial TP",
               "time": "time stop", "event": "event exit", "liquidation": "LIQUIDATED", "manual": "manual",
               "risk_off": "risk-off", "rank_left": "left ranking", "cut_back": "cut back",
               "delisted": "delisted", "end_of_data": "end of data"}
_SOURCES = {"forexfactory": "Forex Factory", "file": "event file", "fixed_windows": "fixed windows"}
_ARROWS = {1: "↑", 0: "→", -1: "↓"}
_TRENDS = ("4h", "1h", "15m", "5m", "1m")


@dataclass
class DeskReport:
    parts: list[str]         # Telegram HTML messages in order, each <= 4000 characters
    caption: str             # HTML caption for the chart, <= 1000 characters
    chart: bytes | None
    plain: str               # tag-free preview
    healthy: bool            # meme runner heartbeat fresh (unchanged meaning)
    perps_healthy: bool      # perps_health.paper is true and 0 <= now - ts <= 45
    complete: bool           # the separate Jupiter study finished (unchanged meaning)


class _HideTokens(logging.Filter):
    """Masks bot tokens in httpx's request log lines, which carry the full URL (token included)."""

    def __init__(self) -> None:
        super().__init__()
        self.known: set[str] = set()

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            text = record.getMessage()
        except Exception:                      # a record that cannot format is not ours to fix
            return True
        masked = _TOKEN_SHAPE.sub("bot[hidden]", text)
        for token in self.known:
            masked = masked.replace(token, "[hidden]")
        if masked != text:
            record.msg, record.args = masked, ()
        return True


_HIDE = next((f for f in logging.getLogger("httpx").filters if type(f).__name__ == "_HideTokens"), None)
if _HIDE is None:
    _HIDE = _HideTokens()
    logging.getLogger("httpx").addFilter(_HIDE)


# --- small formatting helpers ---------------------------------------------------------------------

def _num(value: Any) -> float | None:
    """A finite float, or None. Strings and bools are not numbers here: the inputs are JSON we wrote."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        x = float(value)
    except OverflowError:
        return None
    return x if math.isfinite(x) else None


def _positive(value: Any) -> float | None:
    x = _num(value)
    return x if x is not None and x > 0 else None


def _clean(value: Any, limit: int = 120) -> str:
    """Untrusted text as one short printable line: control and format characters dropped, spaces collapsed."""
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    text = text[: max(limit * 4, 64)]
    kept = []
    for ch in text:
        if unicodedata.category(ch)[0] == "C":
            kept.append(" " if ch in "\t\n\r\x0b\x0c" else "")
        else:
            kept.append(ch)
    text = " ".join("".join(kept).split())
    if len(text) > limit:
        text = text[: max(1, limit - 1)].rstrip() + "…"
    return text


def _esc(value: Any, limit: int = 120) -> str:
    """Cleaned and HTML-escaped: safe inside a Telegram HTML message."""
    return html.escape(_clean(value, limit), quote=False)


def _ascii(value: Any, limit: int) -> str:
    """Printable ASCII only, for table cells: a wide or bidi character would break the columns."""
    text = "".join(ch for ch in _clean(value, limit * 4) if " " <= ch <= "~")
    return " ".join(text.split())[:limit]


def _redact(text: str, token: str = "") -> str:
    """Masks the bot token: the one deliver was given (its env may not be os.environ) and the environment's,
    whole or only its secret half, and anything shaped like bot<id>:<secret>."""
    for known in (token, os.environ.get("TELEGRAM_BOT_TOKEN") or ""):
        known = known.strip()
        for secret in (known, known.partition(":")[2]):
            if len(secret) >= 6:
                text = text.replace(secret, "[token]")
    return _TOKEN_SHAPE.sub("bot[token]", text)


def _why(exc: BaseException, root: Path | None = None) -> str:
    """A short owner-facing reason for a failure: no paths of the data folder, never a token."""
    text = str(exc) or type(exc).__name__
    if isinstance(exc, KeyError):
        text = f"missing {exc.args[0]!r}" if exc.args else "missing value"
    if root is not None:
        try:
            text = text.replace(str(Path(root).resolve()) + os.sep, "")
        except (OSError, RuntimeError, ValueError):
            pass
    return _clean(_redact(text), 160) or type(exc).__name__


def _money(value: Any, places: int = 2) -> str:
    """$1,012.40 or -$3.00; n/a when unknown."""
    v = _num(value)
    if v is None:
        return "n/a"
    if round(v, places) == 0:
        v = 0.0
    return f"{'-' if v < 0 else ''}${abs(v):,.{places}f}"


def _smoney(value: Any, places: int = 2) -> str:
    """+$18.00, -$15.00 or $0.00: a result, always signed."""
    v = _num(value)
    if v is None:
        return "n/a"
    if round(v, places) == 0:
        return f"${0:.{places}f}"
    return f"{'+' if v > 0 else '-'}${abs(v):,.{places}f}"


def _compact(v: float) -> str:
    """310K, 1.25M, 3.4B: a large non-negative amount in a few characters."""
    for unit, size in (("T", 1e12), ("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if v >= size * 0.9995 or unit == "K" and v >= 999.5:
            q = v / size
            if unit == "K":
                return f"{q:,.0f}K" if round(q) < 1000 else f"{v / 1e6:.2f}M"
            return f"{q:.2f}{unit}" if q < 9.995 else f"{q:.1f}{unit}" if q < 99.95 else f"{q:,.0f}{unit}"
    return f"{v:,.0f}"


def _cash(value: Any) -> str:
    """$1.25M, $310K, $950: liquidation and volume sizes."""
    v = _num(value)
    if v is None or v < 0:
        return "n/a"
    return "$" + _compact(v)


def _tmoney(value: Any, width: int, signed: bool = True) -> str:
    """Whole dollars for a table cell, compact (+$1.2M) when they would not fit with a space before them."""
    v = _num(value)
    if v is None:
        return "n/a"
    whole = round(v)
    sign = "+" if whole > 0 and signed else "-" if whole < 0 else ""
    text = f"{sign}${abs(whole):,.0f}"
    return text if len(text) < width else f"{sign}${_compact(abs(v))}"


def _pct(frac: Any, places: int = 1, signed: bool = True) -> str:
    """A fraction as a percent: +0.4%, -1.2%, 0.0%."""
    v = _num(frac)
    if v is None:
        return "n/a"
    p = v * 100.0
    if round(p, places) == 0:
        return f"{0:.{places}f}%"
    return f"{p:+,.{places}f}%" if signed else f"{p:,.{places}f}%"


def _fit_pct(frac: Any, width: int, places: int = 1) -> str:
    text = _pct(frac, places)
    if len(text) < width:
        return text
    return ">+999%" if (_num(frac) or 0) > 0 else "<-999%"


def _r(value: Any, places: int = 1) -> str:
    """+1.2R, -4.0R, 0.0R."""
    v = _num(value)
    if v is None:
        return "n/a"
    if round(v, places) == 0:
        return f"{0:.{places}f}R"
    if abs(v) >= 100:
        return f"{v:+,.0f}R"
    return f"{v:+.{places}f}R"


def _count(value: Any) -> str:
    v = _num(value)
    if v is None or v < 0:
        return "n/a"
    return f"{int(v):,}" if v < 1e7 else _compact(v)


def _span(seconds: Any) -> str:
    """4s, 12m, 2h 10m, 3d 20h."""
    s = _num(seconds)
    if s is None or s < 0:
        return "n/a"
    s = int(s)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h {s % 3600 // 60}m"
    if s < 999 * 86400:
        return f"{s // 86400}d {s % 86400 // 3600}h"
    return ">999d"


def _age(seconds: Any) -> str:
    """One unit, for a table column: 2s, 15m, 2h, 3d."""
    s = _num(seconds)
    if s is None or s < 0:
        return "n/a"
    s = int(s)
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if s >= size:
            return f"{s // size}{unit}" if s < 999 * size else f">999{unit}"
    return f"{s}s"


def _hold(seconds: Any) -> str:
    """2h10m, 35m, 45s, and 45d 7h from three days on: how long a position is or was open, in the trade
    alerts' own style, so the desk and the close alert of the same position say the same thing."""
    s = _num(seconds)
    if s is None or s < 0 or s > 1e9:
        return "n/a"
    s = int(s)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 3 * 86400:
        return f"{s // 3600}h{s % 3600 // 60:02d}m"
    return f"{s // 86400}d {s % 86400 // 3600}h"


def _local(ts: float, zone: ZoneInfo) -> datetime | None:
    try:
        return datetime.fromtimestamp(ts, zone)
    except (OverflowError, OSError, ValueError, TypeError):
        return None


def _stamp(ts: Any, zone: ZoneInfo) -> str:
    """Tue Dec 22 05:30 PST: the report's one date style, US order with the weekday, like the chart."""
    t = _num(ts)
    dt = _local(t, zone) if t is not None else None
    if dt is None:
        return "n/a"
    return f"{dt:%a %b} {dt.day} {dt:%H:%M %Z}"


def _when(ts: Any, now: float, zone: ZoneInfo) -> str:
    """07:00 today, Thu 14:00 this week, Thu Dec 10 14:00 before that."""
    t = _num(ts)
    dt = _local(t, zone) if t is not None else None
    today = _local(now, zone)
    if dt is None or today is None:
        return "n/a"
    if dt.date() == today.date():
        return f"{dt:%H:%M}"
    if 0 <= now - t < 6 * 86400:
        return f"{dt:%a %H:%M}"
    return f"{dt:%a %b} {dt.day} {dt:%H:%M}"


def _midnight(now: float, zone: ZoneInfo) -> float:
    local = datetime.fromtimestamp(now, zone)
    return datetime.combine(local.date(), dtime(0), tzinfo=zone).timestamp()


def _pre(lines: Iterable[str]) -> str:
    """A <pre> table: each row cut to 32 characters before escaping, so no entity is ever split."""
    rows = []
    for line in lines:
        text = "".join(ch for ch in str(line) if unicodedata.category(ch)[0] != "C")
        rows.append(text[:PRE_WIDTH].rstrip())
    return "<pre>" + html.escape("\n".join(rows), quote=False) + "</pre>"


def _plain(text: str) -> str:
    """Telegram HTML to plain text for the preview."""
    return html.unescape(re.sub(r"<[^>]*>", "", text))


def _between(ts: Any, lo: float, hi: float) -> bool:
    t = _num(ts)
    return t is not None and lo <= t <= hi


# --- reading the data folder ----------------------------------------------------------------------

def _ro(path: Path):
    """A read-only connection by URI: never creates or changes the file."""
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
    db.row_factory = sqlite3.Row
    return closing(db)


def _fresh_heartbeat(health: Any, now: float) -> bool:
    if not isinstance(health, Mapping) or health.get("paper") is not True:
        return False
    ts = _num(health.get("ts"))
    return ts is not None and 0 <= now - ts <= FRESH_S


def _context(root: Path, now: float, cfg: Mapping, movers: Any, vm: Any) -> SimpleNamespace:
    """Everything the parts share, read once. Each read failure is kept as a reason, never raised."""
    ctx = SimpleNamespace(root=root, now=now, cfg=cfg, movers=movers, vm=vm, pcfg=None, perps_error="",
                          disabled=False, tz_name=DEFAULT_TZ, zone=ZoneInfo(DEFAULT_TZ), store=None,
                          store_error="", store_missing=False, health=None, perps_healthy=False,
                          meme=None, meme_activity=None, healthy=False, jupiter=None, complete=False,
                          chart_note="", cache={})
    try:
        ctx.pcfg = perps_config(dict(cfg))
    except Exception as exc:
        ctx.perps_error = _why(exc, root)
    if ctx.pcfg is not None:
        ctx.disabled = ctx.pcfg.get("enabled") is False
        try:
            ctx.zone, ctx.tz_name = ZoneInfo(ctx.pcfg["timezone"]), ctx.pcfg["timezone"]
        except Exception:
            pass
    path = root / "perps.sqlite"
    try:
        exists = path.exists()
    except OSError:
        exists = False
    if not exists:
        ctx.store_missing = True
        ctx.store_error = "there is no perps database yet (the engine creates it on its first start)"
    else:
        try:
            ctx.store = PerpsStore(path, readonly=True)
        except Exception as exc:
            ctx.store_error = _why(exc, root)
    if ctx.store is not None:
        try:
            health = ctx.store.get("perps_health")
        except Exception as exc:
            log.warning("desk: the perps heartbeat could not be read (%s)", type(exc).__name__)
            health = None
        ctx.health = health if isinstance(health, dict) else None
    ctx.perps_healthy = _fresh_heartbeat(ctx.health, now)
    ctx.healthy = ctx.perps_healthy          # the machine runs the perps desk; the spot runner is not started
    _load_meme(ctx)
    ctx.healthy = ctx.perps_healthy          # a leftover spot heartbeat must not mark the desk healthy
    _load_jupiter(ctx)
    return ctx


def _load_meme(ctx: SimpleNamespace) -> None:
    """The meme runner's heartbeat and last hour, from paper.sqlite (the old check-in's reads)."""
    path = ctx.root / "paper.sqlite"
    if not path.exists():
        return
    since = ctx.now - 3600
    try:
        with _ro(path) as db:
            row = db.execute("SELECT value FROM kv WHERE key='paper_health'").fetchone()
            health = json.loads(row[0]) if row else None
            if isinstance(health, dict):
                ctx.meme = health
                ts = _num(health.get("ts"))
                if ts is not None:
                    age = round(ctx.now - ts)
                    ctx.healthy = health.get("paper") is True and 0 <= age <= FRESH_S
            buys, sells = [db.execute("SELECT count(*) FROM fills WHERE status='confirmed' AND side=? AND ts>=?",
                                      (side, since)).fetchone()[0] for side in ("buy", "sell")]
            rows = db.execute("""SELECT pnl_usd, fees_usd FROM positions WHERE status='closed' AND closed_at>=?
                UNION ALL SELECT pnl_usd, fees_usd FROM archived_positions WHERE closed_at>=?""",
                              (since, since)).fetchall()
            net = math.fsum(_num(r["pnl_usd"]) or 0.0 for r in rows)
            fees = math.fsum(_num(r["fees_usd"]) or 0.0 for r in rows)
            ctx.meme_activity = (int(buys), int(sells), len(rows), net, fees)
    except (sqlite3.Error, ValueError, TypeError, OverflowError) as exc:
        log.warning("desk: the meme runner's file could not be read fully (%s)", type(exc).__name__)


def _load_jupiter(ctx: SimpleNamespace) -> None:
    """The separate Jupiter study: complete when every 24h outcome has its result (unchanged meaning)."""
    path = ctx.root / "jupiter-study.sqlite"
    if not path.exists():
        return
    try:
        with _ro(path) as db:
            data = jupiter_report(db)
            last = db.execute("SELECT max(ts) FROM runs").fetchone()[0]
        outcomes = [o for o in data["outcomes"] if o["minutes"] == 1440]
        ctx.complete = bool(outcomes) and not any(o["pending"] for o in outcomes)
        ctx.jupiter = (data, _num(last))
    except Exception as exc:                   # a damaged study file must not stop the report
        log.warning("desk: the Jupiter study could not be read (%s)", type(exc).__name__)
        ctx.jupiter = None
        ctx.complete = False


def _cached(ctx: SimpleNamespace, key: str, make: Callable[[], Any]) -> Any:
    if key not in ctx.cache:
        ctx.cache[key] = make()
    return ctx.cache[key]


def _all_trades(ctx: SimpleNamespace) -> list:
    return _cached(ctx, "trades", lambda: list(ctx.store.trades()))


def _by_book(ctx: SimpleNamespace) -> dict[str, list]:
    def group() -> dict[str, list]:
        out: dict[str, list] = {}
        for t in _all_trades(ctx):
            out.setdefault(str(t.variant), []).append(t)
        return out
    return _cached(ctx, "by_book", group)


def _all_positions(ctx: SimpleNamespace) -> list:
    return _cached(ctx, "positions", lambda: list(ctx.store.positions()))


def _book_names(ctx: SimpleNamespace) -> list[str]:
    variants = (ctx.pcfg or {}).get("variants")
    if not isinstance(variants, Mapping):
        return ["base"]
    return [str(name) for name, over in variants.items() if over is not False]


def _flow_on(ctx: SimpleNamespace) -> bool:
    """Whether the "follow the buyers" account trades beside the books."""
    return ctx.pcfg["flow"]["enabled"]


def _account(ctx: SimpleNamespace, book: str) -> Mapping:
    """The settings of a book's paper account: what it starts with and when it is topped up."""
    return ctx.pcfg["flow"] if book == FLOW else variant_config(ctx.pcfg, book)["risk"]


def _starting_equity(ctx: SimpleNamespace, book: str) -> float:
    try:
        return float(_account(ctx, book)["starting_equity"])
    except Exception:
        try:
            return float(ctx.pcfg["risk"]["starting_equity"])
        except Exception:
            return float(PERPS_DEFAULTS["risk"]["starting_equity"])


def _refills(ctx: SimpleNamespace, book: str) -> list[tuple[float, float]]:
    """(time, dollars) of the paper money added to the book so far, as the engine has it."""
    if book == FLOW:
        return flow_refills(ctx.store)
    risk = _account(ctx, book)
    rows = [(_num(t.closed_at) or 0.0, net) for t in _by_book(ctx).get(book, []) if (net := _num(t.net)) is not None]
    return paper_refills(sorted(rows, key=lambda row: row[0]), float(risk["starting_equity"]),
                         risk.get("refill_below_usd"), float(risk.get("refill_usd", 1000.0)))


def _topups(ctx: SimpleNamespace, book: str) -> float:
    return math.fsum(usd for _, usd in _refills(ctx, book))


def _summary(ctx: SimpleNamespace, book: str) -> dict:
    key = "summary:" + book
    if key not in ctx.cache:
        ctx.cache[key] = summarize(_by_book(ctx).get(book, []), _starting_equity(ctx, book), ctx.tz_name)
    return ctx.cache[key]


def _symbols(ctx: SimpleNamespace) -> list[str]:
    symbols = (ctx.pcfg or {}).get("symbols")
    if isinstance(symbols, (list, tuple)) and symbols:
        return [str(s) for s in symbols if isinstance(s, str)][:24]
    return list(SYMBOLS)


def _market(ctx: SimpleNamespace) -> Mapping | None:
    health = ctx.health
    if not isinstance(health, Mapping) or health.get("disabled") is True:
        return None
    market = health.get("market")
    return market if isinstance(market, Mapping) and market else None


def _market_row(ctx: SimpleNamespace, symbol: str) -> Mapping:
    market = _market(ctx) or {}
    row = market.get(symbol)
    return row if isinstance(row, Mapping) else {}


def _intel(ctx: SimpleNamespace) -> Mapping:
    intel = ctx.health.get("intel") if isinstance(ctx.health, Mapping) else None
    return intel if isinstance(intel, Mapping) else {}


def _news(ctx: SimpleNamespace) -> NewsMonitor | None:
    """The intel file's headlines and calendar, read-only and judged on the report's clock."""
    def make() -> NewsMonitor | None:
        path = ctx.root / INTEL_FILE
        if ctx.pcfg is None or not path.exists():
            return None
        try:
            windows = ctx.pcfg["events"]["windows_min"]
            after = max((float(w[1]) for w in windows.values()), default=90.0)
            ncfg = {**ctx.pcfg["news"], "stale_after_s": ctx.pcfg["stale_after_s"], "after_min": after}
            return NewsMonitor(ncfg, None, path, clock=lambda: ctx.now)
        except Exception as exc:
            log.warning("desk: the intel file could not be opened for news (%s)", type(exc).__name__)
            return None
    return _cached(ctx, "news", make)


def _poly(ctx: SimpleNamespace) -> PolymarketWatch | None:
    def make() -> PolymarketWatch | None:
        path = ctx.root / INTEL_FILE
        if ctx.pcfg is None or not path.exists():
            return None
        try:
            pmcfg = {**ctx.pcfg["polymarket"], "stale_after_s": ctx.pcfg["stale_after_s"]}
            return PolymarketWatch(pmcfg, None, path, clock=lambda: ctx.now)
        except Exception as exc:
            log.warning("desk: the intel file could not be opened for Polymarket (%s)", type(exc).__name__)
            return None
    return _cached(ctx, "poly", make)


def _guard(name: str, make: Callable[[SimpleNamespace], str], ctx: SimpleNamespace) -> str:
    """One block; a failure becomes '<name> unavailable: <reason>' and the report goes on."""
    try:
        return make(ctx)
    except Exception as exc:
        log.warning("desk: the %s block failed (%s)", name, type(exc).__name__)
        return f"{name} unavailable: {_esc(_why(exc, ctx.root), 200)}"


# --- build ----------------------------------------------------------------------------------------

def build(root: Path, now: float, cfg: dict, *, movers: list[dict] | None = None,
          vm: dict | None = None) -> DeskReport:
    """The hourly report from local files only. Never uses the network and never raises."""
    try:
        return _build(Path(root), now, cfg, movers, vm)
    except Exception as exc:                   # the last line of defence: a short report that says so
        log.warning("desk: the report could not be built (%s)", type(exc).__name__, exc_info=True)
        try:
            reason = _esc(_why(exc), 200)
        except Exception:
            reason = "unexpected error"
        text = f"<b>{TITLE}</b>\nReport unavailable: {reason}\n\n{NO_ORDERS}"
        return DeskReport([text], f"<b>{TITLE}</b>", None, _plain(text), False, False, False)


def _build(root: Path, now: Any, cfg: Any, movers: Any, vm: Any) -> DeskReport:
    t = _num(now)
    now = t if t is not None else time.time()
    cfg = cfg if isinstance(cfg, Mapping) else {}
    ctx = _context(root, now, cfg, movers, vm)
    try:
        chart = _chart(ctx)
        blocks = [_header(ctx)]
        try:
            blocks.extend(b for b in _short_blocks(ctx) if b)
        except Exception as exc:
            log.warning("desk: the short report failed (%s)", type(exc).__name__)
            blocks.append(f"Report unavailable: {_esc(_why(exc, ctx.root), 200)}")
        if ctx.chart_note:
            blocks.append(ctx.chart_note)
        blocks.append(NO_ORDERS)
        parts = _pack([blocks])
        plain = "\n\n".join(_plain(p) for p in parts)
        return DeskReport(parts, _caption(ctx), chart, plain, bool(ctx.healthy), bool(ctx.perps_healthy),
                          bool(ctx.complete))
    finally:
        for key in ("news", "poly"):
            monitor = ctx.cache.get(key)
            if monitor is not None:
                try:
                    monitor.close()
                except Exception:
                    pass
        if ctx.store is not None:
            try:
                ctx.store.close()
            except Exception:
                pass


def _part(title: str, name: str, fn_name: str, ctx: SimpleNamespace) -> list[str]:
    """One part's blocks under its title. The function is looked up when called, so one part can fail
    (or be replaced in a test) without the others noticing."""
    try:
        blocks = [b for b in globals()[fn_name](ctx) if b]
    except Exception as exc:
        log.warning("desk: the %s part failed (%s)", name, type(exc).__name__)
        blocks = [f"{name} unavailable: {_esc(_why(exc, ctx.root), 200)}"]
    if not blocks:
        blocks = ["n/a"]
    blocks[0] = f"<b>{title}</b>\n{blocks[0]}"
    return blocks


def _header(ctx: SimpleNamespace) -> str:
    dt = _local(ctx.now, ctx.zone)
    when = f"{dt:%a %b} {dt.day} · {dt:%H:%M %Z}" if dt else "time unknown"
    return f"<b>{TITLE}</b>\n{when}"


def _opens(ctx: SimpleNamespace, book: str) -> bool:
    """Whether the book may open trades (perps.open_books)."""
    listed = ctx.pcfg.get("open_books")
    return listed is None or book in listed


def _trading_books(ctx: SimpleNamespace) -> list[str]:
    """The books of the hourly report that may open trades: base first, then the others as listed."""
    return [book for book in ["base", *_sent_books(ctx)] if _opens(ctx, book)]


def _chart_books(ctx: SimpleNamespace) -> list[str]:
    """The books whose trades the picture shows: base, or the others while base opens nothing new."""
    trading = _trading_books(ctx)
    return ["base"] if "base" in trading or not trading else trading


def _beat(ctx: SimpleNamespace, key: str) -> Any:
    return ctx.health.get(key) if isinstance(ctx.health, Mapping) else None


def _accounts(ctx: SimpleNamespace) -> list[str]:
    """The paper accounts the hourly report adds up: its books that may open trades, then "follow the buyers"."""
    return _trading_books(ctx) + [FLOW] * _flow_on(ctx)


def _samples(ctx: SimpleNamespace, book: str, since: float) -> tuple[list, list, tuple[float, float]]:
    """(equity samples with the live value last, paper money added, where the account stood at `since`)."""
    trades, added, live = _by_book(ctx).get(book, []), _refills(ctx, book), _equity(ctx, book)
    samples = ctx.store.equity_series(book, since - 7 * 86400)
    if live is not None:
        samples.append((ctx.now, live))
    return samples, added, equity_at(since, samples, trades, _starting_equity(ctx, book), added)


def _book_days(ctx: SimpleNamespace, book: str, since: float) -> dict:
    """What a book's account made on each day since then: open trades counted, paper money added left out
    (stats.by_day)."""
    def make() -> dict:
        samples, added, start = _samples(ctx, book, since)
        return {row["day"]: row["change"] for row in by_day([], ctx.tz_name, samples, added, start)}
    return _cached(ctx, f"days:{book}", make)


def _book_profit(ctx: SimpleNamespace, book: str, since: float) -> list[tuple[float, float]]:
    """[(time, dollars)]: what a book's account had made since then, sample by sample: open trades counted, paper
    money added left out. The line starts at zero, or where the account does when that is later."""
    samples, added, (began, first) = _samples(ctx, book, since)
    line = [(since, 0.0)] if any(ts <= since for ts, _ in samples) else []
    for ts, equity in samples:
        if since < ts <= ctx.now and _num(equity) is not None:
            line.append((ts, equity - first - math.fsum(usd for at, usd in added if began < at <= ts)))
    return line


def _setup_days(ctx: SimpleNamespace, since: float) -> dict:
    """What every account that trades made together on each day since the setup started."""
    days: dict = {}
    for book in _accounts(ctx):
        for day, made in _book_days(ctx, book, since).items():
            days[day] = days.get(day, 0.0) + made
    return days


def _so_far(ctx: SimpleNamespace) -> str:
    """so far +$70.00 · today +$50.00 · 1 of 2 days up: the running setup since it started, today not yet
    counted as a day; '' while that is unknown."""
    since = _num(_beat(ctx, "setup_since"))
    days = _setup_days(ctx, since) if since is not None else {}
    if not days:
        return ""
    today = _local(ctx.now, ctx.zone).date()
    over = [made for day, made in days.items() if day < today]
    text = f"so far {_smoney(math.fsum(days.values()))}"
    if over:
        text += (f" · today {_smoney(days.get(today, 0.0))} · {sum(made > 0 for made in over)} of {len(over)} "
                 f"day{'s' if len(over) != 1 else ''} up")
    return f"all books {text}" if _flow_on(ctx) or _chart_books(ctx) != _trading_books(ctx) else text


def _caption(ctx: SimpleNamespace) -> str:
    dt = _local(ctx.now, ctx.zone)
    lines = [f"<b>{TITLE}</b> · " + (f"{dt:%a %b} {dt.day} {dt:%H:%M %Z}" if dt else "time unknown")]
    prices = []
    for sym in _chart_symbols(ctx):
        px = _positive(_market_row(ctx, sym).get("price"))
        if px is not None:
            prices.append(f"{_esc(sym, 8)} {price_label(sym, px)}")
    if prices:
        lines.append(" · ".join(prices))
    drawn = "base"
    try:
        if ctx.store is not None and ctx.pcfg is not None and not ctx.disabled:
            books = _chart_books(ctx)
            if books != ["base"]:
                drawn = "long-hold" if set(books) <= set(BOOK_TITLES) else ", ".join(_esc(b, 24) for b in books)
            name, so_far = _esc(_beat(ctx, "setup"), 40), _so_far(ctx)
            if so_far or books != ["base"]:
                lines.append(" · ".join(x for x in (f"Setup {name}" if name else "", so_far) if x) or "Setup n/a")
            else:
                pieces = _by_book(ctx).get("base", [])
                midnight = _midnight(ctx.now, ctx.zone)
                today = math.fsum(_num(p.net) or 0.0 for p in pieces if _between(p.closed_at, midnight, ctx.now))
                lines.append(f"Base equity {_money(_equity(ctx))} · today {_smoney(today)}")
    except Exception:
        pass
    rep = (ctx.pcfg or {}).get("report") or {}
    tf, hours = rep.get("chart_tf"), _num(rep.get("chart_hours"))
    if tf in TF_SECONDS and hours:
        window = f"{hours / 24:g} days" if hours >= 48 and hours % 24 == 0 else f"{hours:g}h"
        lines.append(f"<i>{tf} candles, last {window} · {drawn} entries and exits · 7-day profit by book</i>")
    text = "\n".join(lines)
    while len(text) > CAPTION_LIMIT and len(lines) > 1:
        lines.pop()
        text = "\n".join(lines)
    return text if len(text) <= CAPTION_LIMIT else f"<b>{TITLE}</b>"


def _chart_symbols(ctx: SimpleNamespace) -> list[str]:
    """Up to six symbols for the phone chart: the coins its books hold, the newest trade first, then the
    configured order."""
    ordered = _symbols(ctx)
    held: list[str] = []
    if ctx.store is not None and ctx.pcfg is not None:
        try:
            books = _chart_books(ctx)
            open_now = sorted((p for p in _all_positions(ctx) if p.variant in books), key=lambda p: -p.opened_at)
            held = [p.symbol for p in open_now if isinstance(p.symbol, str)]
        except Exception:
            held = []
    picked: list[str] = []
    for sym in held + ordered:
        if sym in ordered and sym not in picked:
            picked.append(sym)
        if len(picked) == 6:
            break
    return picked or ordered[:6]


def _short_blocks(ctx: SimpleNamespace) -> list[str]:
    """The hourly Telegram text: the running setup, its books, one line per perp, and a stale warning. Base
    leads with its open trades and the hour's closes; while it opens nothing new, the other books do."""
    if ctx.perps_error:
        return [f"Perps unavailable: {_esc(ctx.perps_error, 200)}"]
    if ctx.disabled:
        return ["Perps disabled in config.yaml: no paper trading and no chart."]
    if ctx.store is None:
        return [f"Perps unavailable: {_esc(ctx.store_error, 200)}"]
    blocks = [_guard("Setup", _short_setup, ctx)]
    others = [_guard(_book_title(book), lambda c, b=book: _short_other(c, b), ctx) for book in _sent_books(ctx)]
    if _flow_on(ctx):
        others.append(_guard(_book_title(FLOW), _short_flow, ctx))
    if _opens(ctx, "base"):
        blocks += [_guard("Book", _short_book, ctx), _guard("Open", _short_open, ctx),
                   _guard("Last hour", _short_closed, ctx), *others]
    else:
        blocks += [*others, _guard("Short-term trades", _short_off, ctx)]
        closed = _guard("Last hour", _short_closed, ctx)
        blocks += [closed] if "\n" in closed else []
    blocks.append(_guard("Market", _short_market, ctx))
    if not ctx.perps_healthy:
        blocks.append(_esc(_perps_beat(ctx), 160))
    event = _short_event(ctx)
    if event:
        blocks.append(event)
    return blocks


def _short_setup(ctx: SimpleNamespace) -> str:
    """Which settings trade, since when, on which code and what they have made: what the engine's heartbeat
    says of itself, so the owner never has to guess which version the machine runs."""
    name, version, since = _esc(_beat(ctx, "setup"), 40), _ascii(_beat(ctx, "version"), 7), _num(_beat(ctx, "setup_since"))
    facts = [f"since {_stamp(since, ctx.zone)}"] if since is not None else []
    facts += [f"version {html.escape(version)}"] if version else []
    lines = [text[0].upper() + text[1:] for text in (" · ".join(facts), _so_far(ctx)) if text]
    return "\n".join([f"<b>Setup {name}</b>", *lines] if name else lines)


def _short_off(ctx: SimpleNamespace) -> str:
    """The base book while it opens nothing new: one line, and the trades it still holds until they close."""
    return "\n".join(["<b>Short-term trades</b> · off, no new ones", *_short_open(ctx).split("\n")[1:]])


def _short_book(ctx: SimpleNamespace) -> str:
    pieces = _by_book(ctx).get("base", [])
    midnight = _midnight(ctx.now, ctx.zone)
    today = math.fsum(_num(p.net) or 0.0 for p in pieces if _between(p.closed_at, midnight, ctx.now))
    positions = [p for p in _all_positions(ctx) if p.variant == "base"]
    view = _BookView(positions, pieces, ctx.pcfg["costs"])
    line = (f"<b>Base</b> · equity {_money(_equity(ctx))} · today {_smoney(today)} · "
            f"open risk {_money(view.open_risk())} · {len(positions)} open")
    added = _topups(ctx, "base")
    if added:
        line += f"\nPaper refills so far: {_money(added)} (not profit)"
    status = _gate_status(ctx, view)
    return line + ("\n⏸ " + _esc(status, 160) if status else "")


def _short_open(ctx: SimpleNamespace) -> str:
    base = [p for p in _all_positions(ctx) if p.variant == "base"]
    if not base:
        return "<b>Open</b> · none"
    lines = ["<b>Open</b>"]
    for p in base[:6]:
        side = p.side if p.side in ("long", "short") else "?"
        mark = _mark(ctx, p.symbol)
        upnl = _num(p.unrealized(mark)) if mark is not None else None
        lev = _positive(p.leverage)
        lines.append(f"{'🟢' if side == 'long' else '🔴'} {_esc(p.symbol, 8)} {side} "
                     f"{f'{lev:g}x' if lev else 'n/a'} · {_smoney(upnl)} · "
                     f"stop {price_label(p.symbol, p.stop)} · liq {price_label(p.symbol, p.liq_price)}")
    if len(base) > 6:
        lines.append(f"and {len(base) - 6} more")
    return "\n".join(lines)


def _sent_books(ctx: SimpleNamespace) -> list[str]:
    """The books besides base whose trades are sent as they happen (alerts.trade_books). Each gets its own
    block in the hourly text, so a trade that was pinged can be followed there until it closes."""
    try:
        listed = ctx.pcfg["alerts"]["trade_books"]
    except Exception:
        return []
    kept = set(_book_names(ctx))
    return [b for b in listed if isinstance(b, str) and b != "base" and b in kept]


def _book_title(book: str) -> str:
    return BOOK_TITLES.get(book) or _clean(book, 24).capitalize()


def _short_other(ctx: SimpleNamespace, book: str) -> str:
    """Long holds · equity $1,085.00 · 2 open · closed so far +$12.40, then one line per open trade with
    how long it has been open: the trades of this book run for days, so the hour's closes say little."""
    positions = [p for p in _all_positions(ctx) if p.variant == book]
    off = "" if _opens(ctx, book) else "off, no new ones · "
    lines = [f"<b>{_esc(_book_title(book), 24)}</b> · {off}equity {_money(_equity(ctx, book))} · "
             f"{len(positions) or 'none'} open · closed so far {_smoney(ctx.store.realized(book))}"]
    for p in positions[:8]:
        side = p.side if p.side in ("long", "short") else "?"
        mark = _mark(ctx, p.symbol)
        upnl = _num(p.unrealized(mark)) if mark is not None else None
        lev = _positive(p.leverage)
        opened = _num(p.opened_at)
        lines.append(f"{'🟢' if side == 'long' else '🔴'} {_esc(p.symbol, 8)} {side} "
                     f"{f'{lev:g}x' if lev else 'n/a'} · {_smoney(upnl)} · "
                     f"open {_hold(ctx.now - opened) if opened is not None else 'n/a'} · "
                     f"stop {price_label(p.symbol, p.stop)}")
    if len(positions) > 8:
        lines.append(f"and {len(positions) - 8} more")
    added = _topups(ctx, book)
    if added:
        lines.append(f"Paper refills so far: {_money(added)} (not profit)")
    return "\n".join(lines)


def _short_flow(ctx: SimpleNamespace) -> str:
    """The "follow the buyers" account: what it is worth and has made, then its longs and shorts side by side,
    the best first, each with what it has made after its fee and funding."""
    live = _beat(ctx, "flow") if ctx.perps_healthy else None
    live = live if isinstance(live, Mapping) else {}
    marks = live.get("marks") if isinstance(live.get("marks"), Mapping) else {}
    sides: dict[str, list[tuple[str, float | None]]] = {"long": [], "short": []}
    for pos in _all_positions(ctx):
        if pos.variant == FLOW and pos.side in sides:
            mark = _positive(marks.get(pos.symbol))
            made = None if mark is None else _num(pos.unrealized(mark) - pos.fees_paid - pos.funding_paid)
            sides[pos.side].append((_ascii(pos.symbol, 9) or "?", made))
    held = ", ".join(f"{len(rows)} {side}{'s' * (len(rows) != 1)}" for side, rows in sides.items() if rows)
    lines = [f"<b>{_book_title(FLOW)}</b> · equity {_money(_equity(ctx, FLOW))} · {held or 'none open'}"]
    if live.get("traded") is not None:
        since = _num(_beat(ctx, "setup_since"))
        today = _book_days(ctx, FLOW, since).get(_local(ctx.now, ctx.zone).date()) if since is not None else None
        lines.append(f"So far {_smoney(live.get('made'))} · today {_smoney(today)}")
        if expected := _flow_normal(ctx, _num(live.get("made"))):
            lines.append(expected)
    added = _topups(ctx, FLOW)
    if added:
        lines.append(f"Paper refills so far: {_money(added)} (not profit)")
    if held:
        columns = [[_flow_cell(f"{side.capitalize()}s", _total([made for _, made in rows])),
                    *(_flow_cell(*row) for row in sorted(rows, key=lambda row: -(row[1] or 0.0)))]
                   for side, rows in sides.items()]
        lines.append(_pre(f"{left:<15}  {right}" for left, right in zip_longest(*columns, fillvalue="")))
    if live and live.get("traded") is None:
        lines.append("It cannot read its numbers yet. The first trades follow once it can." if live.get("late")
                     else "It is reading its data. The first trades follow right after.")
    elif live:
        lines.append("Today's trades are waiting for Binance's numbers" if live.get("late")
                     else f"Next trades {_stamp(live.get('next'), ctx.zone)}")
    return "\n".join(lines)


def _flow_normal(ctx: SimpleNamespace, made: float | None) -> str:
    """What the account would normally have made at its age, so that a red week can be told from an edge that is gone.
    Nothing where the replay cannot speak for it: other settings than the replayed ones, or new paper money put in."""
    cfg = _account(ctx, FLOW)
    opened = [row.opened_at for row in _by_book(ctx).get(FLOW, [])]
    opened += [pos.opened_at for pos in _all_positions(ctx) if pos.variant == FLOW]
    if made is None or not opened or _topups(ctx, FLOW) or cfg != PERPS_DEFAULTS["flow"] | {"enabled": True}:
        return ""
    days = int((ctx.now - min(opened)) // 86400)
    span = normal(days)
    if span is None:
        return ""
    age = f"{days} day{'s' * (days != 1)}"
    low, high = (round(part * cfg["starting_equity"], -1) for part in span)
    if made < low:
        return f"⚠️ Worse than normal after {age} ({_smoney(low, 0)} to {_smoney(high, 0)})"
    return f"Normal after {age}: {_smoney(low, 0)} to {_smoney(high, 0)}"


def _flow_cell(name: str, made: float | None) -> str:
    return f"{name:<9}{_tmoney(made, 7):>6}"


def _total(values: list[float | None]) -> float | None:
    return None if None in values else math.fsum(values)


def _short_closed(ctx: SimpleNamespace) -> str:
    since = ctx.now - 3600
    closed = [p for p in positions_from_pieces(_by_book(ctx).get("base", []))
              if _between(p.closed_at, since, ctx.now)]
    closed.sort(key=lambda p: p.closed_at, reverse=True)
    if not closed:
        return "<b>Last hour</b> · no closes"
    lines = ["<b>Last hour</b>"]
    for p in closed[:6]:
        reason = _EXIT_SHORT.get(p.reason, _esc(p.reason, 16))
        lines.append(f"{_esc(p.symbol, 8)} {_esc(p.side, 6)} {_smoney(p.net)} · {_r(p.r_multiple)} · {reason}")
    if len(closed) > 6:
        lines.append(f"and {len(closed) - 6} more")
    return "\n".join(lines)


def _short_market(ctx: SimpleNamespace) -> str:
    if _market(ctx) is None:
        return "<b>Market</b> · no snapshot yet"
    lines = ["<b>Market</b>"]
    symbols = _symbols(ctx)
    if len(symbols) > SHORT_MARKET_MAX:              # a phone screen: the hour's biggest movers, in the usual order
        moved = {sym: abs(_num(_market_row(ctx, sym).get("chg_1h")) or 0.0) for sym in symbols}
        top = set(sorted(symbols, key=lambda sym: -moved[sym])[:SHORT_MARKET_MAX])
        lines = [f"<b>Market</b> · the hour's {SHORT_MARKET_MAX} biggest movers of {len(symbols)}"]
        symbols = [sym for sym in symbols if sym in top]
    for sym in symbols:
        row = _market_row(ctx, sym)
        px = _positive(row.get("price"))
        regime = _ascii(row.get("regime"), 8) or "n/a"
        price = price_label(sym, px) if px is not None else "n/a"
        lines.append(f"{_esc(sym, 8)} {price} · 1h {_pct(row.get('chg_1h'))} · {regime}")
    return "\n".join(lines)


def _short_event(ctx: SimpleNamespace) -> str:
    """One line for the next high-impact release when it is inside a day."""
    try:
        text = _event_block(ctx)
    except Exception:
        return ""
    stamp = None
    monitor = _news(ctx)
    if monitor is not None:
        try:
            rows = monitor.upcoming(ctx.now, hours=24) or []
        except Exception:
            rows = []
        future = [_num(r.get("ts")) for r in rows if isinstance(r, Mapping)]
        future = [ts for ts in future if ts is not None and ts >= ctx.now]
        stamp = min(future) if future else None
    if stamp is None:
        candidate = _intel(ctx).get("next_event")
        if isinstance(candidate, Mapping):
            stamp = _num(candidate.get("ts"))
    if stamp is None or not 0 <= stamp - ctx.now <= 86400:
        return ""
    lines = _plain(text).splitlines()
    title = lines[1] if len(lines) > 1 else "event"
    return f"<b>Next event</b> · {_esc(title, 60)} · in {_span(stamp - ctx.now)}"


def _chart(ctx: SimpleNamespace) -> bytes | None:
    """The picture per 6.17: chart_tf bars, the base book's trades and positions (while base opens nothing new,
    those of the books that do), and what every reported account made over 7 days. None when charts are off, perps
    are off or nothing could be drawn."""
    if ctx.pcfg is None or ctx.disabled or ctx.store is None:
        return None
    rep = ctx.pcfg.get("report") or {}
    if rep.get("chart") is not True:
        return None
    tf, hours = rep.get("chart_tf"), _num(rep.get("chart_hours"))
    if tf not in TF_SECONDS or hours is None or hours <= 0:
        ctx.chart_note = "<i>Chart unavailable: report.chart_tf or chart_hours is not usable.</i>"
        return None
    since = ctx.now - 3600.0 * hours - 250 * TF_SECONDS[tf]
    try:
        bars = {sym: ctx.store.bars(sym, tf, since=since) for sym in _chart_symbols(ctx)}
        books = _chart_books(ctx)
        trades = [t for book in books for t in ctx.store.trades(book, since=since)]
        positions = [p for p in _all_positions(ctx) if p.variant in books]
        profit = {_book_title(book): _book_profit(ctx, book, ctx.now - 7 * 86400) for book in _accounts(ctx) or books}
        # the chart stamps the Pacific time in its own corner, so the title does not say it twice
        png = desk_chart(bars, trades, positions, profit, ctx.now, ctx.tz_name, TITLE, hours=hours)
    except Exception as exc:
        log.warning("desk: the chart failed (%s)", type(exc).__name__)
        ctx.chart_note = f"<i>Chart unavailable: {_esc(_why(exc, ctx.root), 160)}</i>"
        return None
    if not isinstance(png, (bytes, bytearray)) or not png:
        ctx.chart_note = "<i>Chart unavailable: nothing to draw yet, or matplotlib is missing.</i>"
        return None
    return bytes(png)


# --- perps ----------------------------------------------------------------------------------------

def _perps_part(ctx: SimpleNamespace) -> list[str]:
    if ctx.perps_error:
        return [f"Perps unavailable: {_esc(ctx.perps_error, 200)}"]
    if ctx.disabled:
        return ["Perps disabled in config.yaml: no paper trading and no chart."]
    if ctx.store is None:
        return [f"Perps unavailable: {_esc(ctx.store_error, 200)}"]
    blocks = [_guard(name, make, ctx) for name, make in (
        ("Books", _books_block), ("Base book", _base_block), ("Open positions", _positions_block),
        ("Closed last hour", _closed_block), ("Exits", _exits_block), ("Best skip", _skip_block),
        ("Filters", _filters_block))]
    if ctx.chart_note:
        blocks.append(ctx.chart_note)
    return blocks


def _ci(summary: Mapping) -> tuple[float, float] | None:
    ci = summary.get("expectancy_r_ci")
    if isinstance(ci, (list, tuple)) and len(ci) == 2:
        lo, hi = _num(ci[0]), _num(ci[1])
        if lo is not None and hi is not None:
            return lo, hi
    return None


def _books_block(ctx: SimpleNamespace) -> str:
    """Every book R first: positions, expectancy in R with its 95% interval, then net dollars."""
    groups = _by_book(ctx)
    names = _book_names(ctx)
    names += sorted(set(groups) - set(names))
    rows, waiting = [], 0
    for name in names:
        summary = _summary(ctx, name) if groups.get(name) else None
        if not summary or not summary.get("trades"):
            waiting += 1
            continue
        rows.append((name, summary))
    lines = ["<b>Books</b> · expectancy in R"]
    if rows:
        table = [f"{'Book':<11}{'Pos':>5}{'Avg R':>7}{'Net':>9}"]
        for name, s in rows:
            table.append(f"{_ascii(name, 11):<11}{_count(s.get('trades')):>5}{_r(s.get('expectancy_r')):>7}"
                         f"{_tmoney(s.get('net'), 9):>9}")
            ci = _ci(s)
            if ci:
                table.append(f"  95% {_r(ci[0])} to {_r(ci[1])}")
        lines.append(_pre(table))
        if waiting:
            lines.append(f"{waiting} more book{'s' if waiting != 1 else ''} without a close yet")
    else:
        lines.append("No closed positions yet.")
    judged = [(name, s) for name, s in rows if s.get("verdict") == "judged" and _num(s.get("expectancy_r")) is not None]
    if judged:
        name, s = max(judged, key=lambda item: _num(item[1]["expectancy_r"]))
        ci = _ci(s)
        interval = f" (95% {_r(ci[0])} to {_r(ci[1])})" if ci else ""
        lines.append(f"Best book: {_esc(name, 24)} {_r(s['expectancy_r'])}{interval} on {_count(s['trades'])} "
                     f"positions")
    else:
        base = dict(rows).get("base") or {}
        lines.append(f"Too early to tell: base has {_count(base.get('trades', 0))} of {JUDGE_POSITIONS} positions "
                     f"and {_count(base.get('losses', 0))} of {JUDGE_LOSSES} losses.")
    return "\n".join(lines)


class _BookView:
    """The broker members RiskGate.status reads, answered from stored rows (the desk has no live broker)."""

    def __init__(self, positions: list, pieces: list, costs: Mapping) -> None:
        self.positions = {p.symbol: p for p in positions}
        self._pieces = pieces
        self._costs = costs

    def recent_positions(self, n: int = 20) -> list:
        k = int(n)
        return positions_from_pieces(self._pieces)[-k:] if k > 0 else []

    def day_net(self, now: float, tz: str) -> float:
        midnight = _midnight(now, ZoneInfo(tz))
        return math.fsum(t.net for t in self._pieces if _between(t.closed_at, midnight, now))

    def open_risk(self, symbol: str | None = None, side: str | None = None) -> float:
        risks = [open_risk(p, self._costs) for sym, p in self.positions.items()
                 if (symbol is None or sym == symbol) and (side is None or p.side == side)]
        if any(not math.isfinite(v) for v in risks):
            return math.inf
        return math.fsum(risks)


def _equity(ctx: SimpleNamespace, book: str = "base") -> float | None:
    """A book's equity (base unless named): the live heartbeat, else a stored sample at most 15 minutes old."""
    if ctx.perps_healthy:
        books = ctx.health if book == FLOW else ctx.health.get("books")
        row = books.get(book) if isinstance(books, Mapping) else None
        value = _num(row.get("equity")) if isinstance(row, Mapping) else None
        if value is not None:
            return value
    try:
        series = ctx.store.equity_series(book, since=ctx.now - 900)
    except Exception:
        return None
    for ts, value in reversed(series):
        if _num(value) is not None and _between(ts, ctx.now - 900, ctx.now + 60):
            return float(value)
    return None


def _funding_text(value: float) -> str:
    if value > 0.005:
        return f"funding paid {_money(value)}"
    if value < -0.005:
        return f"funding received {_money(-value)}"
    return "funding $0.00"


def _gate_status(ctx: SimpleNamespace, view: _BookView) -> str:
    try:
        return RiskGate(variant_config(ctx.pcfg, "base")["risk"], ctx.tz_name).status(view, ctx.now)
    except Exception as exc:
        log.warning("desk: the risk gate status could not be worked out (%s)", type(exc).__name__)
    if ctx.perps_healthy:
        books = ctx.health.get("books")
        base = books.get("base") if isinstance(books, Mapping) else None
        paused = base.get("paused") if isinstance(base, Mapping) else None
        if isinstance(paused, str):
            return paused
    return ""


def _base_block(ctx: SimpleNamespace) -> str:
    pieces = _by_book(ctx).get("base", [])
    now = ctx.now
    midnight = _midnight(now, ctx.zone)
    week = [t for t in pieces if _between(t.closed_at, now - 7 * 86400, now)]
    today = math.fsum(_num(t.net) or 0.0 for t in pieces if _between(t.closed_at, midnight, now))
    week_net = math.fsum(_num(t.net) or 0.0 for t in week)
    fees = math.fsum(_num(t.fees) or 0.0 for t in week)
    funding = math.fsum(_num(t.funding) or 0.0 for t in week)
    positions = [p for p in _all_positions(ctx) if p.variant == "base"]
    view = _BookView(positions, pieces, ctx.pcfg["costs"])
    risk = view.open_risk()
    lines = ["<b>Base book</b>",
             f"Equity {_money(_equity(ctx))} · realized {_smoney(ctx.store.realized('base'))}",
             f"Today {_smoney(today)} · 7 days {_smoney(week_net)}",
             f"Fees {_money(fees)} · {_funding_text(funding)} (7 days)",
             f"Open risk {_money(risk)} · {len(positions)} open"]
    status = _gate_status(ctx, view)
    if status:
        lines.append("⏸ " + _esc(status, 200))
    return "\n".join(lines)


def _mark(ctx: SimpleNamespace, symbol: str) -> float | None:
    """A fresh price: the live heartbeat, else a stored context mark (2 min) or 1m close (3 min)."""
    if ctx.perps_healthy:
        px = _positive(_market_row(ctx, symbol).get("price"))
        if px is not None:
            return px
    try:
        for sample in reversed(ctx.store.ctx_series(symbol, ctx.now - 120)):
            px = _positive(sample.mark)
            if px is not None and _between(sample.ts, ctx.now - 120, ctx.now + 60):
                return px
    except Exception:
        pass
    try:
        for bar in reversed(ctx.store.bars(symbol, "1m", since=ctx.now - 180)):
            px = _positive(bar.c)
            if px is not None:
                return px
    except Exception:
        pass
    return None


def _position_lines(ctx: SimpleNamespace, p: Any) -> list[str]:
    sym = _ascii(p.symbol, 8) or "?"
    side = p.side if p.side in ("long", "short") else "?"
    lev = _positive(p.leverage)
    mark = _mark(ctx, p.symbol)
    upnl = r = None
    if mark is not None:
        upnl = _num(p.unrealized(mark))
        r_usd = _positive(p.r_usd)
        r = upnl / r_usd if upnl is not None and r_usd else None
    kind = _STOP_KIND.get(p.stop_reason, _esc(p.stop_reason, 16))
    head = f"{'🟢' if side == 'long' else '🔴'} {html.escape(sym)} {side} {f'{lev:g}x' if lev else 'n/a'}"
    opened = _num(p.opened_at)
    held = _hold(ctx.now - opened) if opened is not None else "n/a"
    since = f"open {held} · since {_when(opened, ctx.now, ctx.zone)}" if held != "n/a" else "open n/a"
    return [f"<b>{head}</b> · {since}",                         # bold: positions stay apart
            f"Entry {price_label(sym, p.entry)} · mark {price_label(sym, mark)}",
            f"uPnL {_smoney(upnl)} · {_r(r)}",
            f"Stop {price_label(sym, p.stop)} {kind} · liq {price_label(sym, p.liq_price)}"]


def _positions_block(ctx: SimpleNamespace) -> str:
    everything = _all_positions(ctx)
    base = [p for p in everything if p.variant == "base"]
    lines = ["<b>Open positions</b> · base"]
    for p in base[:6]:
        lines += _position_lines(ctx, p)
    if len(base) > 6:
        lines.append(f"and {len(base) - 6} more")
    if not base:
        lines.append("No open base positions.")
    others = Counter(str(p.variant) for p in everything if p.variant != "base")
    if others:
        order = {name: i for i, name in enumerate(_book_names(ctx))}
        listed = sorted(others, key=lambda name: (order.get(name, len(order)), name))
        detail = ", ".join(f"{_esc(name, 16)} {others[name]}" for name in listed[:6])
        more = ", …" if len(listed) > 6 else ""
        lines.append(f"Other books: {sum(others.values())} open ({detail}{more})")
    return "\n".join(lines)


def _closed_block(ctx: SimpleNamespace) -> str:
    since = ctx.now - 3600
    closed = [p for p in positions_from_pieces(_by_book(ctx).get("base", [])) if _between(p.closed_at, since, ctx.now)]
    closed.sort(key=lambda p: p.closed_at, reverse=True)
    lines = ["<b>Closed last hour</b>"]
    if not closed:
        lines.append("No closes in the last hour.")
    for p in closed[:8]:
        if p.reason == "liquidation":
            mark = "💥"
        else:
            mark = {"win": "✅", "loss": "❌"}.get(p.outcome, "➖")
        reason = _EXIT_LONG.get(p.reason, _esc(p.reason, 20))
        held = _num(p.closed_at) - _num(p.opened_at) if _num(p.opened_at) is not None else None
        lines.append(f"{mark} {_esc(p.symbol, 8)} {_esc(p.side, 6)} {_smoney(p.net)} · {_r(p.r_multiple)}")
        lines.append(f"   {reason} · held {_hold(held)}")
    if len(closed) > 8:
        lines.append(f"and {len(closed) - 8} more")
    return "\n".join(lines)


def _exits_block(ctx: SimpleNamespace) -> str:
    """Exits by reason for the base book, so stop-outs and liquidations are never mixed up."""
    pieces = _by_book(ctx).get("base", [])
    lines = ["<b>Exits by reason</b> · base, all time"]
    if not pieces:
        lines.append("No exits yet.")
        return "\n".join(lines)
    summary = _summary(ctx, "base")
    by_reason = summary.get("by_reason") or {}
    order = {code: i for i, code in enumerate(EXIT_REASONS)}
    table = [f"{'Exit':<13}{'N':>4}{'Avg R':>7}{'Net':>8}"]
    for code in sorted(by_reason, key=lambda c: (order.get(c, len(order)), str(c))):
        row = by_reason[code] or {}
        label = _EXIT_SHORT.get(code) or _ascii(code, 13)
        table.append(f"{label[:13]:<13}{_count(row.get('n')):>4}{_r(row.get('avg_r')):>7}"
                     f"{_tmoney(row.get('net'), 8):>8}")
    lines += _outcome_lines(positions_from_pieces(pieces))
    lines.append(_pre(table))
    return "\n".join(lines)


# what closed a position, in words: any stop that closed a loser is a stop-out; a winner says which stop
_LOSS_WORD = {**{code: "stopped out" for code in STOP_REASONS}, "time": "time stop"}
_CAUSE_WORD = {"stop_initial": "initial stop", "stop_breakeven": "breakeven stop", "stop_trail": "trailing stop",
               "trend_flip": "trend flip", "take_profit": "target", "partial": "partial target",
               "time": "time stop", "event": "event exit", "manual": "manual", "risk_off": "risk-off",
               "end_of_data": "end of data"}


def _outcome_lines(finished: list) -> list[str]:
    """Losses, wins and scratches by cause, one count per finished position (never per piece), so the
    owner reads straight off whether losses come from stops or from liquidation. The liquidation count
    always shows, even at 0; a liquidation is a loss whatever its R."""
    order = {code: i for i, code in enumerate(EXIT_REASONS)}
    groups: dict[str, dict[str, list[int]]] = {"loss": {}, "win": {}, "scratch": {}, "unknown": {}}
    liquidated = 0
    for p in finished:
        code = str(p.reason or "")
        if code == "liquidation":
            liquidated += 1
            continue
        try:
            outcome = p.outcome
        except Exception:                       # a damaged row (no net, no R) is not guessed at
            outcome = "unknown"
        group = groups.get(outcome, groups["unknown"])
        word = (_LOSS_WORD.get(code) if outcome == "loss" else None) or _CAUSE_WORD.get(code) \
            or _ascii(code, 16) or "unknown"
        rank, n = group.get(word, [len(order), 0])
        group[word] = [min(rank, order.get(code, len(order))), n + 1]

    def causes(group: dict[str, list[int]]) -> str:
        return " · ".join(f"{n} {html.escape(word)}" for word, (_, n) in
                          sorted(group.items(), key=lambda item: (item[1][0], item[0])))

    losses = causes(groups["loss"])
    lines = [f"Losses: {losses} · {liquidated} liquidated" if losses
             else f"Losses: {liquidated} liquidated" if liquidated else "Losses: none · 0 liquidated",
             f"Wins: {causes(groups['win']) or 'none'}"]
    lines += [f"{name}: {causes(groups[key])}" for key, name in (("scratch", "Scratches"), ("unknown", "Unknown"))
              if groups[key]]
    return lines


def _skip_block(ctx: SimpleNamespace) -> str:
    """The strongest setup the base book passed on in the last hour, and why."""
    lines = ["<b>Best skip this hour</b>"]
    best = None
    for d in ctx.store.decisions(since=ctx.now - 3600, variant="base", limit=500):
        score = _num(d.score)
        if d.action != "skip" or d.code in SKIP_NOISE or score is None or not _between(d.ts, ctx.now - 3600, ctx.now):
            continue
        if best is None or score >= _num(best.score):
            best = d
    if best is not None:
        why = _esc(best.reason or best.code, 80) or "no reason given"
        lines.append(f"{_esc(best.symbol, 8)} {_esc(best.side, 6)} · score {_num(best.score):.0f} · {why}"
                     f" · {_when(best.ts, ctx.now, ctx.zone)}")
        return "\n".join(lines)
    skip = ctx.health.get("best_skip_1h") if isinstance(ctx.health, Mapping) else None
    if isinstance(skip, Mapping) and skip.get("symbol"):
        score = _num(skip.get("score"))
        lines.append(f"{_esc(skip.get('symbol'), 8)} {_esc(skip.get('side'), 6)} · score "
                     f"{f'{score:.0f}' if score is not None else 'n/a'} · {_esc(skip.get('reason'), 80) or 'n/a'}")
    else:
        lines.append("No skipped setups this hour.")
    return "\n".join(lines)


def _filters_block(ctx: SimpleNamespace) -> str:
    """The shadow run's best and worst filter, only once a filter removed 100 setups with 30 losses."""
    lines = ["<b>Filters</b> · shadow run"]
    blockers = attribution(ctx.store.shadow()).get("blockers") or {}
    stats = []
    for code, row in blockers.items():
        removed, losses, mean = _num(row.get("removed")), _num(row.get("removed_losses")), _num(row.get("removed_mean_r"))
        if removed is not None and losses is not None:
            stats.append((str(code), int(removed), int(losses), mean))
    ranked = [s for s in stats if s[1] >= RANK_REMOVED and s[2] >= RANK_LOSSES and s[3] is not None]

    def line(label: str, s: tuple) -> str:
        return f"{label}: {_esc(s[0], 24)} · {s[1]:,} removed · mean {_r(s[3])}"

    if len(ranked) >= 2:
        lines.append(line("Best filter", min(ranked, key=lambda s: (s[3], s[0]))))
        lines.append(line("Worst filter", max(ranked, key=lambda s: (s[3], s[0]))))
    elif ranked:
        lines.append(line("Only ranked filter", ranked[0]))
    elif stats:                               # worded like the books' "too early to tell" line
        top = max(stats, key=lambda s: (s[1], s[2], s[0]))
        lines.append(f"Too early to rank filters: {_esc(top[0], 24)} has {top[1]:,} of {RANK_REMOVED} removed"
                     f" and {top[2]:,} of {RANK_LOSSES} losses.")
    else:
        lines.append("Too early to rank filters: no shadow results yet.")
    return "\n".join(lines)


# --- market ---------------------------------------------------------------------------------------

def _trend_arrow(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, int):
        return "·"
    return _ARROWS.get(value, "·")


def _price_cell(symbol: str, value: Any, width: int) -> str:
    px = _positive(value)
    if px is None:
        return "n/a"
    text = price_label(symbol, px)
    return text if len(text) < width else _compact(px)


def _market_part(ctx: SimpleNamespace) -> list[str]:
    blocks = []
    market = _market(ctx)
    if market is None:
        if ctx.disabled:
            blocks.append("No market snapshot: perps are disabled in config.yaml.")
        else:
            blocks.append("No market snapshot from the perps engine yet.")
    else:
        blocks.append(_market_tables(ctx))
        blocks.append(_guard("Liquidations", _liquidations_block, ctx))
    blocks += [_guard("Next event", _event_block, ctx), _guard("Headline", _headline_block, ctx),
               _guard("Polymarket", _polymarket_block, ctx)]
    return blocks


def _market_tables(ctx: SimpleNamespace) -> str:
    symbols = _symbols(ctx)
    prices = [f"{'':<4}{'Price':>11}{'1h':>8}{'24h':>9}"]
    trends = [f"{'':<4}{'4h':>3}{'1h':>3}{'15m':>4}{'5m':>3}{'1m':>3}  Regime"]
    derivs = [f"{'':<4}{'Fund 8h':>10}{'OI 1h':>8}{'Buyers':>9}"]
    for sym in symbols:
        row = _market_row(ctx, sym)
        name = _ascii(sym, 4)
        prices.append(f"{name:<4}{_price_cell(sym, row.get('price'), 11):>11}{_fit_pct(row.get('chg_1h'), 8):>8}"
                      f"{_fit_pct(row.get('chg_24h'), 9):>9}")
        raw = row.get("trends")
        marks = [_trend_arrow(raw.get(tf)) if isinstance(raw, Mapping) else "·" for tf in _TRENDS]
        regime = _ascii(row.get("regime"), 10) or "n/a"
        trends.append(f"{name:<4}{marks[0]:>3}{marks[1]:>3}{marks[2]:>4}{marks[3]:>3}{marks[4]:>3}  {regime}")
        buyers = _num(row.get("buy_ratio_1h"))
        buyers_text = _pct(buyers, 0, signed=False) if buyers is not None and 0 <= buyers <= 1 else "n/a"
        derivs.append(f"{name:<4}{_fit_pct(row.get('funding_8h'), 10, 3):>10}{_fit_pct(row.get('oi_chg_1h'), 8):>8}"
                      f"{buyers_text:>9}")
    lines = []
    health_ts = _num(ctx.health.get("ts")) if isinstance(ctx.health, Mapping) else None
    if not ctx.perps_healthy:
        if health_ts is not None and ctx.now >= health_ts:
            lines.append(f"Snapshot {_span(ctx.now - health_ts)} old · engine offline or stale")
        else:
            lines.append("Snapshot time unknown · engine offline or stale")
    lines.append(_pre(prices + [""] + trends + [""] + derivs))
    return "\n".join(lines)


def _liquidations_block(ctx: SimpleNamespace) -> str:
    rows = []
    for sym in _symbols(ctx):
        liq = _market_row(ctx, sym).get("liq_1h")
        if not isinstance(liq, Mapping):
            continue
        longs, shorts = _num(liq.get("long_usd")), _num(liq.get("short_usd"))
        if longs is None and shorts is None:
            continue
        rows.append(f"{_esc(sym, 8)} longs {_cash(longs)} · shorts {_cash(shorts)}")
    if not rows:
        return "Liquidations: n/a (price-shock guard only)"
    return "\n".join(["<b>Liquidations 1h</b>"] + rows)


def _source_label(source: Any) -> str:
    return _SOURCES.get(source, _esc(source, 30) if source else "source n/a") if isinstance(source, str) \
        else "source n/a"


def _event_block(ctx: SimpleNamespace) -> str:
    """The next high-impact US release: the intel file, else the engine's heartbeat, else the event file.
    Three short lines (label and source, title, time and countdown) so a phone never wraps them. A fresh
    calendar with nothing high-impact says how far it reaches; one whose days are over says the new week
    is not published yet when neither other source has an event."""
    now = ctx.now
    event, source, unpublished = None, "", False
    monitor = _news(ctx)
    if monitor is not None:
        rows = monitor.upcoming(now, hours=168)
        until = monitor.calendar_until()                  # the end of the days the fresh calendar covers
        if rows is not None:
            future = [r for r in rows if _num(r.get("ts")) is not None and r["ts"] >= now]
            if not future:
                if until is not None and until < now + 7 * 86400:      # Forex Factory publishes one week
                    return f"<b>Next event</b> · Forex Factory\nNothing high-impact\nbefore {_stamp(until, ctx.zone)}"
                return "<b>Next event</b> · Forex Factory\nNothing high-impact in the next 7 days"
            event, source = future[0], "forexfactory"
        elif until is not None and now >= until:
            unpublished = True                            # fresh, but about days that are over
    if event is None:
        candidate = _intel(ctx).get("next_event")
        if isinstance(candidate, Mapping) and _between(candidate.get("ts"), now, now + 30 * 86400) \
                and candidate.get("title"):
            event, source = candidate, candidate.get("source")
    if event is None and ctx.pcfg is not None:
        try:
            path = Path(ctx.pcfg["events"]["file"])
            rows = load_calendar(path) if path.is_file() else []
        except Exception:
            rows = []
        future = [r for r in rows if _between(r.get("ts"), now, now + 7 * 86400)]
        if future:
            event, source = future[0], "file"
    if event is None:
        if unpublished:
            return "<b>Next event</b> · Forex Factory\nNew week's calendar not published yet"
        return "<b>Next event</b> · n/a"
    ts = float(event["ts"])
    return (f"<b>Next event</b> · {_source_label(source)}\n{_esc(event.get('title'), 80) or 'title n/a'}\n"
            f"{_stamp(ts, ctx.zone)} · in {_span(ts - now)}")


def _headline_block(ctx: SimpleNamespace) -> str:
    """The newest headline: assets and age on the label line, then the title on a line of its own."""
    item = None
    monitor = _news(ctx)
    if monitor is not None:
        rows = monitor.recent(1, since=ctx.now - 86400)
        if rows:
            item = rows[0]
    if item is None:
        candidate = _intel(ctx).get("headline")
        if isinstance(candidate, Mapping) and candidate.get("title"):
            item = candidate
    if item is None:
        return "<b>Headline</b> · n/a"
    parts = ["<b>Headline</b>"]
    assets = item.get("assets")
    if isinstance(assets, (list, tuple)):
        names = [a for a in (_ascii(x, 6) for x in assets[:3]) if a]
        if names:
            parts.append(html.escape(", ".join(names)))
    seen = _num(item.get("first_seen"))
    if seen is not None and ctx.now >= seen:
        parts.append(f"{_span(ctx.now - seen)} ago")
    return " · ".join(parts) + "\n" + (_esc(item.get("title"), 160) or "title n/a")


def _polymarket_block(ctx: SimpleNamespace) -> str:
    rows: list = []
    monitor = _poly(ctx)
    if monitor is not None:
        rows = monitor.top(ctx.now, 3)
    if not rows:
        stored = _intel(ctx).get("polymarket")
        rows = [r for r in stored if isinstance(r, Mapping)][:3] if isinstance(stored, list) else []
    if not rows:
        return "Polymarket · n/a"
    lines = ["<b>Polymarket</b>"]
    for row in rows:
        price = _num(row.get("price"))
        tail = [f"{price * 100:.0f}%" if price is not None and 0 <= price <= 1 else "n/a"]
        change = _num(row.get("d24h"))
        if change is not None and abs(change) <= 1:
            tail += ["·", "24h", f"{change * 100:+.1f}", "pts"]
        # no-break spaces: a long question wraps, but "46% · 24h +8.0 pts" moves to the next line whole
        lines.append(f"• {_esc(row.get('question'), 90)} " + "\u00a0".join(tail))
    return "\n".join(lines)


# --- memes ----------------------------------------------------------------------------------------

def _watchlist(ctx: SimpleNamespace) -> dict[str, str]:
    """report.meme_watchlist as name -> mint, cleaned; read raw when the perps settings are invalid."""
    if ctx.pcfg is not None:
        raw = (ctx.pcfg.get("report") or {}).get("meme_watchlist")
    else:
        perps = ctx.cfg.get("perps")
        rep = perps.get("report") if isinstance(perps, Mapping) else None
        raw = rep.get("meme_watchlist") if isinstance(rep, Mapping) else None
    out: dict[str, str] = {}
    if isinstance(raw, Mapping):
        for name, mint in raw.items():
            label = _clean(name, 16)
            if label and isinstance(mint, str) and mint.strip():
                out[label] = mint.strip()
            if len(out) >= 20:
                break
    return out


def _mover_rows(ctx: SimpleNamespace) -> list[dict] | None:
    if not isinstance(ctx.movers, list):
        return None
    out = []
    for item in ctx.movers[:50]:
        if not isinstance(item, Mapping):
            continue
        symbol = _clean(item.get("symbol"), 16)
        if not symbol:
            continue
        mint = item.get("mint")
        out.append({"symbol": symbol, "mint": mint.strip() if isinstance(mint, str) else "",
                    "price": _positive(item.get("price")), "h1": _num(item.get("h1")), "h24": _num(item.get("h24"))})
    return out


def _mover_mark(row: Mapping, h1_pct: float, h24_pct: float) -> str:
    h1, h24 = row.get("h1"), row.get("h24")
    if h1 is not None and abs(h1) >= h1_pct:
        return "🚀" if h1 >= 0 else "🔻"
    if h24 is not None and abs(h24) >= h24_pct:
        return "🚀" if h24 >= 0 else "🔻"
    return ""


def _mover_line(name: str, row: Mapping | None, mark: str) -> str:
    label = html.escape(name)
    if row is None or (row["price"] is None and row["h1"] is None and row["h24"] is None):
        text = f"{label} · price n/a"
    else:
        price = "$" + price_label(name, row["price"]) if row["price"] is not None else "price n/a"
        h1 = _pct(None if row["h1"] is None else row["h1"] / 100.0)
        h24 = _pct(None if row["h24"] is None else row["h24"] / 100.0)
        text = f"{label} {price} · 1h {h1} · 24h {h24}"
    return f"{mark} {text}" if mark else text


_QUIET = "▫️"                     # a coin that is not moving keeps the emoji column, so names line up


def _watchlist_block(ctx: SimpleNamespace) -> str:
    """Watchlist movers first (marked), then the rest of report.meme_watchlist, under a heading that
    counts the movers so the owner knows at a glance whether anything moved."""
    watch = _watchlist(ctx)
    movers = _mover_rows(ctx)
    if movers is None:
        if watch:
            return "Watchlist prices n/a: " + ", ".join(html.escape(name) for name in watch)
        return "No meme watchlist in config.yaml (perps.report.meme_watchlist)."
    rep = (ctx.pcfg or {}).get("report") or PERPS_DEFAULTS["report"]
    h1_pct = _positive(rep.get("mover_h1_pct")) or PERPS_DEFAULTS["report"]["mover_h1_pct"]
    h24_pct = _positive(rep.get("mover_h24_pct")) or PERPS_DEFAULTS["report"]["mover_h24_pct"]
    used: set[int] = set()
    entries: list[tuple[str, dict | None]] = []
    for name, mint in watch.items():
        found = None
        for i, row in enumerate(movers):
            if i not in used and (row["mint"] and row["mint"] == mint):
                found = i
                break
        if found is None:
            for i, row in enumerate(movers):
                if i not in used and row["symbol"].upper() == name.upper():
                    found = i
                    break
        if found is not None:
            used.add(found)
        entries.append((name, movers[found] if found is not None else None))
    entries += [(row["symbol"], row) for i, row in enumerate(movers) if i not in used]
    marked = [(name, row, _mover_mark(row, h1_pct, h24_pct) if row else "") for name, row in entries]
    ordered = [e for e in marked if e[2]] + [e for e in marked if not e[2]]
    if not ordered:
        return "No meme watchlist in config.yaml (perps.report.meme_watchlist)."
    moving = sum(1 for e in ordered if e[2])
    lines = [f"<b>Watchlist</b> · {moving} mover{'s' if moving != 1 else ''}" if moving
             else "<b>Watchlist</b> · no movers"]
    lines += [_mover_line(name, row, mark or _QUIET) for name, row, mark in ordered[:12]]
    if len(ordered) > 12:
        lines.append(f"and {len(ordered) - 12} more")
    return "\n".join(lines)


def _runner_block(ctx: SimpleNamespace) -> str:
    lines = ["<b>Paper meme runner</b>"]
    h = ctx.meme
    if not isinstance(h, Mapping):
        lines.append("Runner status unavailable. Check the paper process.")
        return "\n".join(lines)
    ts = _num(h.get("ts"))
    if not ctx.healthy:
        age = f"{_span(ctx.now - ts)} old" if ts is not None and ctx.now >= ts else "of unknown age"
        lines.append(f"Snapshot {age} · runner offline or stale")
    halt, guard = h.get("halt"), h.get("guard")
    gate = "paused" if halt is True else "market guard blocked" if guard is True else \
        "enabled" if halt is False and guard is False else "state unknown"
    lines.append(f"Entries {gate} · {_count(h.get('queue'))} queued")
    lines.append(f"Cash {_money(h.get('cash'))} · {_count(h.get('open'))} open")
    if ctx.meme_activity is None:
        lines.append("Last hour activity unavailable")
    else:
        buys, sells, closed, net, fees = ctx.meme_activity
        lines.append(f"Last hour: {buys} buy{'s' if buys != 1 else ''} · {sells} sale{'s' if sells != 1 else ''} · "
                     f"{closed} closed")
        lines.append(f"Closed net {_smoney(net)} · {_money(fees)} network fees included" if closed
                     else "No closed result yet this hour")
    signals = [(label, h.get(key)) for key, label in (("x", "X"), ("smart_wallets", "smart-wallet"))]
    if all(value is False for _, value in signals):
        lines.append("X and smart-wallet signals off")
    else:                                     # the market-only runner always writes False: anything else is news
        lines.append(" · ".join(f"{label} signals {'off' if value is False else 'ON' if value is True else 'n/a'}"
                                for label, value in signals))
    return "\n".join(lines)


def _tracked(ctx: SimpleNamespace) -> list[tuple[str, str]]:
    """The leaders the old check-in followed (WIF, FARTCOIN), then the rest of the watchlist."""
    leaders = ctx.cfg.get("leaders")
    leaders = leaders if isinstance(leaders, Mapping) else {}
    out: list[tuple[str, str]] = []
    for name in ("WIF", "FARTCOIN"):
        mint = leaders.get(name)
        if isinstance(mint, str) and mint:
            out.append((name, mint))
    names = {name for name, _ in out}
    out += [(name, mint) for name, mint in _watchlist(ctx).items() if name not in names]
    return out[:8]


def _candidates_block(ctx: SimpleNamespace) -> str:
    path = ctx.root / "paper-candidates.sqlite"
    if not path.exists():
        return "Candidate journal unavailable"
    since = ctx.now - 3600
    try:
        with _ro(path) as db:
            rows = db.execute("SELECT lane, decision, gate, reason FROM candidates WHERE ts>=?", (since,)).fetchall()
            latest = []
            for name, mint in _tracked(ctx):
                r = db.execute("""SELECT decision, gate, ts FROM candidates WHERE lane='established'
                    AND mint=? ORDER BY ts DESC LIMIT 1""", (mint,)).fetchone()
                if r:
                    latest.append((name, r))
    except sqlite3.Error:
        return "Candidate journal unavailable"
    skips: Counter = Counter()
    for r in rows:
        if r["decision"] != "skip":
            continue
        code, reason = r["gate"], str(r["reason"] or "")
        if code == "clusters.linked" and "funding history incomplete" in reason:
            code = "clusters.unknown"
        if code == "jupiter.audit" and "missing fresh" in reason:
            code = "market.price"
        skips[GATES.get(code, code or "other")] += 1
    lines = ["<b>Candidates</b> · last hour", f"{len(rows)} candidate records · {sum(skips.values())} skips"]
    lines += [f"• {n} {_esc(reason, 60)}" for reason, n in skips.most_common(3)]
    for name, r in latest:
        ts = _num(r["ts"])
        minutes = int(max(0.0, ctx.now - ts) / 60) if ts is not None else None
        gate = GATES.get(r["gate"], r["gate"])
        words = " ".join(w for w in (_esc(r["decision"], 16), _esc(gate, 60)) if w)
        lines.append(f"{html.escape(name)} · {words} ({minutes if minutes is not None else 'n/a'}m ago)")
    return "\n".join(lines)


def _jupiter_block(ctx: SimpleNamespace) -> str:
    if ctx.jupiter is None:
        return "Jupiter research unavailable"
    data, last = ctx.jupiter
    state = "24h complete" if ctx.complete else "collecting" if last is not None and ctx.now - last < 120 else "stale"
    lines = [f"<b>Separate Jupiter study</b> · {state}"]
    for o in data["outcomes"][:6]:
        net = _num(o.get("observed_net"))
        result = f"{net:+.2f} USDC" if net is not None else "no quotes yet"
        missing = _num(o.get("stressed_missing"))
        extra = f" · {int(missing)} missing" if missing else ""
        lines.append(f"{_esc(o.get('source'), 20)} {_horizon(o.get('minutes'))} · {result} · "
                     f"{_count(o.get('pending'))} pending{extra}")
    return "\n".join(lines)


def _horizon(minutes: Any) -> str:
    """A study horizon the way a trader says it: 5m, 1h, 24h."""
    m = _num(minutes)
    if m is None or m < 0:
        return "n/a"
    if m >= 60 and m % 60 == 0:
        return f"{m / 60:,.0f}h"
    return f"{m:,.0f}m"


def _memes_part(ctx: SimpleNamespace) -> list[str]:
    """In the spec's order: watchlist movers, candidates and skip reasons, the runner's cash and positions."""
    return [_guard("Watchlist", _watchlist_block, ctx), _guard("Candidate journal", _candidates_block, ctx),
            _guard("Runner", _runner_block, ctx), _guard("Jupiter study", _jupiter_block, ctx)]


# --- health ---------------------------------------------------------------------------------------

def _health_part(ctx: SimpleNamespace) -> list[str]:
    blocks = [_guard("Heartbeats", _beats_block, ctx)]
    if isinstance(ctx.health, Mapping):
        blocks.append(_guard("Engine", _engine_block, ctx))
    blocks += [_guard("Feeds", _feeds_block, ctx), _guard("VM stats", _vm_block, ctx),
               _guard("Version", _version_block, ctx)]
    return blocks


def _perps_beat(ctx: SimpleNamespace) -> str:
    h = ctx.health
    if ctx.disabled:
        return "Perps engine · disabled in config.yaml"
    if ctx.store_missing:
        return "Perps engine · no heartbeat (no perps database)"
    if ctx.store is None:
        return "Perps engine · no heartbeat (database unreadable)"
    if not isinstance(h, Mapping):
        return "Perps engine · no heartbeat yet"
    if h.get("disabled") is True:
        return "Perps engine · says it is disabled (restart it after enabling perps)"
    if h.get("paper") is not True:
        return "Perps engine · heartbeat not marked paper: check the engine"
    ts = _num(h.get("ts"))
    if ts is None:
        return "Perps engine · heartbeat time unknown"
    if ctx.now < ts:
        return "Perps engine · heartbeat in the future: check the clock"
    if not ctx.perps_healthy:
        return f"Perps engine · OFFLINE or stale · last beat {_span(ctx.now - ts)} ago"
    text = f"Perps engine · running · beat {_span(ctx.now - ts)} ago"
    started = _num(h.get("started_at"))
    if started is not None and started <= ctx.now:
        text += f" · up {_span(ctx.now - started)}"
    return text


def _beats_block(ctx: SimpleNamespace) -> str:
    lines = [_perps_beat(ctx)]
    h = ctx.meme
    if not isinstance(h, Mapping):
        lines.append("Meme runner · status unavailable")
    else:
        ts = _num(h.get("ts"))
        age = round(ctx.now - ts) if ts is not None else None
        if ctx.healthy:
            lines.append(f"Meme runner · running · beat {_span(age)} ago")
        elif age is not None and age >= 0:
            lines.append(f"Meme runner · OFFLINE or stale · last beat {_span(age)} ago")
        else:
            lines.append("Meme runner · OFFLINE or stale")
        quotes = h.get("leaders_age_s")
        if isinstance(quotes, Mapping) and quotes:
            shown = []
            for name, value in list(quotes.items())[:6]:
                seconds = _num(value)
                shown.append(f"{_esc(name, 16)} {_span(seconds) if seconds is not None and seconds >= 0 else 'missing'}")
            lines.append("Leader quotes · " + " · ".join(shown))
    return "\n".join(lines)


def _engine_block(ctx: SimpleNamespace) -> str:
    h = ctx.health
    skews = [abs(v) for v in (_num(_market_row(ctx, s).get("skew_s")) for s in _symbols(ctx)) if v is not None]
    venue = _esc(h.get("venue"), 24) or "n/a"
    lines = [f"Bar venue {venue} · clock skew {f'{max(skews):.1f}s' if skews else 'n/a'}"]
    ready = []
    for sym in _symbols(ctx):
        waiting = _market_row(ctx, sym).get("readiness")
        if isinstance(waiting, list):
            items = [x for x in (_ascii(w, 32) for w in waiting[:4]) if x]      # a database row: untrusted
            ready.append(f"{_esc(sym, 8)} ✓" if not waiting
                         else f"{_esc(sym, 8)} waiting: {html.escape(', '.join(items), quote=False) or 'n/a'}")
        else:
            ready.append(f"{_esc(sym, 8)} n/a")
    lines.append("Ready · " + " · ".join(ready))
    lag = _num(h.get("loop_lag_ms"))
    lines.append(f"Errors 1h {_count(h.get('errors_1h'))} · loop lag {f'{lag:,.0f} ms' if lag is not None else 'n/a'}"
                 f" · decisions 1h {_count(h.get('decisions_1h'))}")
    cpu, rss = _num(h.get("cpu_pct_1h")), _num(h.get("rss_mb"))
    lines.append(f"Engine CPU {f'{cpu:.1f}%' if cpu is not None and cpu >= 0 else 'n/a'} · RSS "
                 f"{f'{rss:,.0f} MB' if rss is not None and rss >= 0 else 'n/a'}")
    return "\n".join(lines)


class _Feed(NamedTuple):
    """One feed's state, its text already cut to printable ASCII."""
    source: str
    kind: str
    symbol: str
    ok: bool
    age: float | None
    detail: str


def _feed_rows(ctx: SimpleNamespace) -> tuple[list[_Feed], str]:
    """Every feed's state and a note: the heartbeat's list, else the stored rows. A stale heartbeat's
    ages are counted on to now (a feed 2 s old at a beat two hours ago is two hours old), and the note
    says the states are the last beat's."""
    rows = []
    feeds = ctx.health.get("feeds") if isinstance(ctx.health, Mapping) else None
    if isinstance(feeds, list) and feeds:
        lag: float | None = 0.0
        note = ""
        if not ctx.perps_healthy:
            beat = _num(ctx.health.get("ts"))
            lag = ctx.now - beat if beat is not None and beat <= ctx.now else None
            note = f"as of the last beat, {_span(lag)} ago" if lag is not None else "as of a beat of unknown age"
        for f in feeds[:40]:
            if not isinstance(f, Mapping):
                continue
            age = _num(f.get("age_s"))
            age = age + lag if age is not None and age >= 0 and lag is not None else None
            rows.append(_Feed(_ascii(f.get("source"), 31) or "?", _ascii(f.get("kind"), 17),
                              _ascii(f.get("symbol"), 8), f.get("ok") is True, age, _ascii(f.get("detail"), 120)))
        return rows, note
    statuses: list = []
    if ctx.store is not None:
        statuses += list(ctx.store.feed_statuses())
    for monitor in (_news(ctx), _poly(ctx)):
        if monitor is not None:
            try:
                statuses += list(monitor.status())
            except Exception:
                pass
    for st in statuses[:40]:
        last = _num(getattr(st, "last_ts", None))
        age = ctx.now - last if last is not None and last <= ctx.now else None
        rows.append(_Feed(_ascii(getattr(st, "source", ""), 31) or "?", _ascii(getattr(st, "kind", ""), 17),
                          _ascii(getattr(st, "symbol", ""), 8), getattr(st, "ok", False) is True, age,
                          _ascii(getattr(st, "detail", ""), 120)))
    return rows, ""


_FEED_SHORT = {"liquidations": "liq"}     # the long kind name, cut so a source's line fits a phone


def _feed_kinds(source: str, rows: list[_Feed], sep: str) -> str:
    """'candles · trades BTC ETH SOL · ctx': kinds in first-seen order, one kind's symbols together; a kind
    that only repeats its source's name says nothing and is left out."""
    merged: dict[str, list[str]] = {}
    for row in rows:
        symbols = merged.setdefault(_FEED_SHORT.get(row.kind, row.kind), [])
        if row.symbol and row.symbol not in symbols:
            symbols.append(row.symbol)
    labels = [" ".join(x for x in (kind, *symbols) if x) for kind, symbols in merged.items()
              if symbols or kind not in ("", source)]
    return _cut_words(sep.join(labels), 150)


def _cut_words(text: str, limit: int) -> str:
    """Text of at most limit characters, cut at a word and ending in ... when it is longer."""
    if len(text) <= limit:
        return text
    out = ""
    for word in text.split():
        longer = f"{out} {word}" if out else word
        if len(longer) > limit - 3:
            break
        out = longer
    return (out or text[: limit - 3]).rstrip(" ,;:·-") + "..."


def _feeds_block(ctx: SimpleNamespace) -> str:
    """Feed status, one line per source, problems first: what is down, for how long and why (a reason
    shared by several feeds is said once), then the source's working rest on one ✓ line. A source whose
    feeds all work is a single ✓ line. While the engine is not beating, a ✓ line says how old it is."""
    rows, note = _feed_rows(ctx)
    if not rows:
        return "<b>Feeds</b>\nNo feed status yet."
    down = sum(1 for row in rows if not row.ok)
    summary = f"{down} of {len(rows)} down" if down else f"all {len(rows)} ok"
    title = " · ".join(x for x in ("<b>Feeds</b>", summary, html.escape(note)) if x)
    sources: dict[str, list[_Feed]] = {}
    for row in rows:
        sources.setdefault(row.source, []).append(row)
    lines = []
    for source, group in sorted(sources.items(), key=lambda item: all(row.ok for row in item[1])):
        reasons: dict[str, list[_Feed]] = {}
        for row in group:
            if not row.ok:
                reasons.setdefault(row.detail, []).append(row)
        for detail, same in reasons.items():
            ages: dict[str, list[_Feed]] = {}
            for row in same:
                ages.setdefault(_age(row.age), []).append(row)
            spans = []
            for age, alike in ages.items():
                kinds = _feed_kinds(source, alike, ", ")
                spans.append(" ".join(x for x in (kinds, "down", age if age != "n/a" else "(age n/a)") if x))
            why = _cut_words(detail, 60)
            lines.append(f"{source} ✗ {_cut_words(' · '.join(spans), 150)}" + (f" · {why}" if why else ""))
        fine = [row for row in group if row.ok]
        if fine:
            text = f"{source} ✓ {_feed_kinds(source, fine, ' · ')}".rstrip()
            if not ctx.perps_healthy:                    # nothing fresh proves these are still working
                ages_ = [row.age for row in fine]
                oldest = max(ages_) if all(a is not None for a in ages_) else None
                text += f" · {_age(oldest)} old" if oldest is not None else " · age n/a"
            lines.append(text)
    return "\n".join([title, *(html.escape(line) for line in lines)])


def _vm_values(ctx: SimpleNamespace) -> dict:
    if ctx.vm is None:
        return vm_stats(ctx.root)
    return ctx.vm if isinstance(ctx.vm, Mapping) else {}


def _vm_block(ctx: SimpleNamespace) -> str:
    vm = _vm_values(ctx)
    lines = ["<b>VM</b>"]
    load = vm.get("load")
    loads = [_num(x) for x in load[:3]] if isinstance(load, (list, tuple)) and len(load) >= 3 else []
    cpus = _num(vm.get("cpus"))
    cpu_text = f" · {int(cpus)} CPU{'s' if cpus != 1 else ''}" if cpus is not None and cpus >= 1 else ""
    if loads and all(x is not None and x >= 0 for x in loads):
        lines.append("Load " + " · ".join(f"{x:.2f}" for x in loads) + cpu_text)
    else:
        lines.append("Load n/a" + cpu_text)
    total, used = _positive(vm.get("mem_total_mb")), _num(vm.get("mem_used_mb"))
    if total is not None and used is not None and 0 <= used <= total:
        text = f"Memory {used:,.0f} / {total:,.0f} MB ({used / total * 100:.0f}%)"
        s_total, s_used = _num(vm.get("swap_total_mb")), _num(vm.get("swap_used_mb"))
        if s_total is not None and s_used is not None and 0 <= s_used <= max(s_total, 0):
            text += f" · swap {s_used:,.0f} / {s_total:,.0f} MB"
        lines.append(text)
    else:
        lines.append("Memory n/a")
    d_total, d_used, d_pct = _positive(vm.get("disk_total_gb")), _num(vm.get("disk_used_gb")), _num(vm.get("disk_pct"))
    if d_total is not None and d_used is not None and 0 <= d_used <= d_total:
        pct = d_pct if d_pct is not None and 0 <= d_pct <= 100 else d_used / d_total * 100
        lines.append(f"Disk {d_used:,.1f} / {d_total:,.1f} GB ({pct:.0f}%)")
    else:
        lines.append("Disk n/a")
    lines.append(f"Uptime {_span(vm.get('uptime_s'))}")
    return "\n".join(lines)


_STARTS_KEPT = 50                # the engine keeps its last 50 starts in kv perps_starts (6.21)


def _starts_24h(ctx: SimpleNamespace) -> int | None:
    """Restarts in the last 24 hours: starts with an earlier start on record. The engine's first start
    ever is not a restart; while the list is not full, its oldest entry is that first start."""
    if ctx.store is None:
        return None
    starts = ctx.store.get("perps_starts")
    if not isinstance(starts, list):
        return None
    stamps = sorted(ts for ts in ((_num(item.get("ts")) if isinstance(item, Mapping) else _num(item))
                                  for item in starts[-200:]) if ts is not None)
    if len(starts) < _STARTS_KEPT:
        stamps = stamps[1:]
    return sum(1 for ts in stamps if ctx.now - 86400 <= ts <= ctx.now)


def _parity_line(ctx: SimpleNamespace) -> str:
    path = ctx.root / PARITY_FILE
    data: Any = None
    if path.is_file():
        try:
            with path.open("rb") as fh:
                data = json.loads(fh.read(65536).decode("utf-8"))
        except (OSError, ValueError):
            return "Parity n/a · unreadable result file"
    else:
        stored = ctx.health.get("parity") if isinstance(ctx.health, Mapping) else None
        data = stored if isinstance(stored, Mapping) else None
        if data is None:
            return "Parity n/a · not run yet"
    if not isinstance(data, Mapping):
        return "Parity n/a · unknown result format"
    if data.get("status") == "insufficient_seeds":
        missing = data.get("missing")
        names = [x for x in (_ascii(m, 12) for m in missing[:5]) if x] if isinstance(missing, list) else []
        return "Parity n/a · not enough stored bars yet" + (f" ({html.escape(', '.join(names))})" if names else "")
    agreement = _num(data.get("agreement"))
    if agreement is None or not 0 <= agreement <= 1:
        return "Parity n/a · unknown result format"
    ts = _num(data.get("ts"))
    when = f" · {_stamp(ts, ctx.zone)}" if ts else ""
    return f"Parity {agreement * 100:.1f}%{when}"


def _version_block(ctx: SimpleNamespace) -> str:
    mine = _ascii(os.environ.get("CTMC_VERSION"), 40)
    text = f"Version {html.escape(mine) if mine else 'n/a'}"
    engine = _ascii(ctx.health.get("version"), 40) if isinstance(ctx.health, Mapping) else ""
    if engine and engine != mine:
        text += f" · engine {html.escape(engine)}"
    starts = _starts_24h(ctx)
    if starts is not None:
        text += f" · restarts 24h: {starts}"
    return text + "\n" + _parity_line(ctx)


# --- packing parts --------------------------------------------------------------------------------

def _pre_state(line: str, inside: bool) -> bool:
    for tag in re.findall(r"</?pre>", line):
        inside = tag == "<pre>"
    return inside


def _cut_line(line: str, size: int) -> list[str]:
    """A line longer than a part, cut where no entity or tag is split (lines this long are rare)."""
    out = []
    while len(line) > size:
        cut = size
        amp, semi = line.rfind("&", 0, cut), line.rfind(";", 0, cut)
        if amp > semi and cut - amp <= 10:
            cut = amp
        lt, gt = line.rfind("<", 0, cut), line.rfind(">", 0, cut)
        if lt > gt:
            cut = lt
        if cut <= 0:
            cut = size
        out.append(line[:cut])
        line = line[cut:]
    out.append(line)
    return out


def _split_block(block: str, limit: int, first: int) -> list[str]:
    """An oversize block in pieces at line ends; a table cut in two is closed and reopened."""
    out: list[str] = []
    cur, inside = "", False
    budget = max(first, 64)
    for raw in block.split("\n"):
        for line in _cut_line(raw, max(32, limit - 16)):
            after = _pre_state(line, inside)
            joined = line if not cur else cur + "\n" + line
            if cur and len(joined) + (6 if after else 0) > budget:
                out.append(cur + ("</pre>" if inside else ""))
                cur = ("<pre>" if inside and not line.startswith("<pre>") else "") + line
                budget = limit
            else:
                cur = joined
            inside = after
    if cur:
        out.append(cur + ("</pre>" if inside else ""))
    return out


def _pack(sections: list[list[str]], limit: int | None = None) -> list[str]:
    """Blocks into Telegram parts: every section starts a new part, blocks are joined by a blank line
    while they fit, and only a block longer than a whole part is split (between lines)."""
    limit = _PACK_LIMIT if limit is None else limit
    parts: list[str] = []
    for blocks in sections:
        current = ""
        for block in blocks:
            room = limit - len(current) - 2 if current else limit
            if len(block) <= room:
                current = block if not current else current + "\n\n" + block
                continue
            if len(block) <= limit or room < 120:
                if current:
                    parts.append(current)
                current, room = "", limit
                if len(block) <= limit:
                    current = block
                    continue
            pieces = _split_block(block, limit, room)
            if current and len(current) + 2 + len(pieces[0]) > limit:   # its first line alone overfills the room
                parts.append(current)
                current = ""
                pieces = _split_block(block, limit, limit)
            if current:
                current += "\n\n" + pieces[0]
            else:
                current = pieces[0]
            for piece in pieces[1:]:
                parts.append(current)
                current = piece
        if current:
            parts.append(current)
    return parts


# --- VM -------------------------------------------------------------------------------------------

def _read_small(path: Path, limit: int = 65536) -> str | None:
    try:
        with open(path, "rb") as fh:
            return fh.read(limit).decode("utf-8")
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def _finite_float(text: str) -> float | None:
    try:
        x = float(text)
    except (TypeError, ValueError, OverflowError):
        return None
    return x if math.isfinite(x) else None


def vm_stats(root: Path) -> dict:
    """Load, CPUs, memory and uptime from /proc, and the disk use of the data volume; None for anything
    that cannot be read. Never raises: the health part prints n/a instead."""
    out: dict[str, Any] = dict.fromkeys(("load", "cpus", "mem_total_mb", "mem_used_mb", "swap_total_mb",
                                         "swap_used_mb", "uptime_s", "disk_total_gb", "disk_used_gb", "disk_pct"))
    try:
        proc = Path(_PROC)
        text = _read_small(proc / "loadavg")
        if text:
            loads = [_finite_float(x) for x in text.split()[:3]]
            if len(loads) == 3 and all(x is not None and x >= 0 for x in loads):
                out["load"] = loads
        text = _read_small(proc / "cpuinfo", 1 << 20)
        if text:
            n = sum(1 for line in text.splitlines() if line.split(":", 1)[0].strip() == "processor")
            out["cpus"] = n or None
        text = _read_small(proc / "meminfo")
        if text:
            kb: dict[str, float] = {}
            for line in text.splitlines():
                name, _, rest = line.partition(":")
                words = rest.split()
                value = _finite_float(words[0]) if words else None
                if value is not None and value >= 0:
                    kb[name.strip()] = value
            total = kb.get("MemTotal")
            avail = kb.get("MemAvailable")
            if avail is None and "MemFree" in kb:
                avail = kb["MemFree"] + kb.get("Buffers", 0.0) + kb.get("Cached", 0.0)
            if total and avail is not None and 0 <= avail <= total:
                out["mem_total_mb"], out["mem_used_mb"] = total / 1024.0, (total - avail) / 1024.0
            s_total, s_free = kb.get("SwapTotal"), kb.get("SwapFree")
            if s_total is not None and s_free is not None and 0 <= s_free <= s_total:
                out["swap_total_mb"], out["swap_used_mb"] = s_total / 1024.0, (s_total - s_free) / 1024.0
        text = _read_small(proc / "uptime")
        if text and text.split():
            up = _finite_float(text.split()[0])
            if up is not None and up >= 0:
                out["uptime_s"] = up
    except Exception as exc:                   # a strange /proc must not cost the report
        log.warning("desk: /proc could not be read (%s)", type(exc).__name__)
    try:
        usage = shutil.disk_usage(root)
        total, used = float(usage.total), float(usage.used)
        if total > 0 and 0 <= used <= total:
            gib = 1024.0 ** 3
            out["disk_total_gb"], out["disk_used_gb"], out["disk_pct"] = total / gib, used / gib, used / total * 100
    except Exception:
        pass
    return out


# --- deliver --------------------------------------------------------------------------------------

def _owner(env: Mapping) -> tuple[str, str] | None:
    """(token, owner chat id) when Telegram is set up for the owner only, else None."""
    try:
        token = str(env.get("TELEGRAM_BOT_TOKEN") or "").strip()
        owner = str(env.get("TELEGRAM_OWNER_ID") or "").strip()
        chat = str(env.get("TELEGRAM_CHAT_ID") or "").strip()
    except Exception:
        return None
    if not token or any(ch in token for ch in "/?#% ") or not (owner.isascii() and owner.isdigit()) or owner != chat:
        return None
    return token, owner


def _retry_after(body: Any) -> float | None:
    params = body.get("parameters") if isinstance(body, Mapping) else None
    wait = _num(params.get("retry_after")) if isinstance(params, Mapping) else None
    return wait if wait is not None and 0 <= wait <= _MAX_RETRY_AFTER_S else None


def _post(client: Any, token: str, method: str, **kwargs: Any) -> tuple[dict | None, str]:
    """One Bot API call with at most one honoured retry_after. (reply, "") or (None, why); the why never
    holds the URL, so it never holds the token."""
    url = _API.format(token=token, method=method)
    for attempt in (1, 2):
        try:
            resp = client.post(url, **kwargs)
        except Exception as exc:               # httpx puts the URL in its messages: keep only the type
            return None, type(exc).__name__
        try:
            body = resp.json()
        except Exception:
            body = None
        limited = resp.status_code == 429 or (isinstance(body, Mapping) and body.get("error_code") == 429)
        if limited:
            wait = _retry_after(body)
            if attempt == 1 and wait is not None:
                _sleep(wait)
                continue
            return None, "rate limited"
        if resp.status_code != 200 or not isinstance(body, dict) or body.get("ok") is not True:
            why = f"HTTP {resp.status_code}" if resp.status_code != 200 else "reply not ok"
            # masked before the length cut (no half token survives it) and after the cleaning (a control
            # character inside the token no longer hides it)
            said = _redact(_clean(_redact(str(body.get("description") or ""), token), 120), token) \
                if isinstance(body, Mapping) else ""
            return None, f"{why}: {said}" if said else why
        return body, ""
    return None, "rate limited"


def _confirmed(body: dict | None, owner: str) -> bool:
    result = body.get("result") if isinstance(body, Mapping) else None
    chat = result.get("chat") if isinstance(result, Mapping) else None
    return isinstance(chat, Mapping) and str(chat.get("id")) == owner


def _fit_caption(caption: str) -> str:
    if len(caption) <= CAPTION_LIMIT:
        return caption
    lines = caption.split("\n")
    while len(lines) > 1 and len("\n".join(lines)) > CAPTION_LIMIT:
        lines.pop()
    text = "\n".join(lines)
    return text if len(text) <= CAPTION_LIMIT else f"<b>{TITLE}</b>"


def deliver(report: DeskReport, client: httpx.Client, env=os.environ) -> bool:
    """Send the report to the owner's private chat: the chart with its caption, then each part 1.1 s apart.
    True only when every part is confirmed from the owner's chat id. Failures are logged, never raised."""
    try:
        owner = _owner(env)
        if owner is None:
            log.warning("desk report not sent: Telegram is not set up for the owner only")
            return False
        token, chat = owner
        _HIDE.known.add(token)
        parts = getattr(report, "parts", None)
        if not isinstance(parts, list) or not parts or not all(isinstance(p, str) and p.strip() for p in parts):
            log.warning("desk report not sent: the report has no text parts")
            return False
        reply, why = _post(client, token, "getChat", json={"chat_id": int(chat)})
        result = reply.get("result") if reply else None
        if not (isinstance(result, Mapping) and result.get("type") == "private" and str(result.get("id")) == chat):
            log.warning("desk report not sent: the owner's private chat was not confirmed (%s)",
                        why or "not the owner's private chat")
            return False
        texts = list(parts)
        sent_any = False
        chart = getattr(report, "chart", None)
        if isinstance(chart, (bytes, bytearray)) and chart:
            caption = _fit_caption(str(getattr(report, "caption", "") or ""))
            reply, why = _post(client, token, "sendPhoto",
                               data={"chat_id": chat, "caption": caption, "parse_mode": "HTML"},
                               files={"photo": ("desk.png", bytes(chart), "image/png")})
            sent_any = True
            if reply is None or not _confirmed(reply, chat):
                log.warning("desk chart not confirmed (%s); the text goes out with a note",
                            why or "reply from another chat")
                if len(texts[0]) + 2 + len(_CHART_NOTE) <= PART_LIMIT:
                    texts[0] = texts[0] + "\n\n" + _CHART_NOTE
                else:
                    texts.insert(0, _CHART_NOTE)
        ok = True
        for i, text in enumerate(texts, 1):
            if sent_any:
                _sleep(_SPACING_S)
            reply, why = _post(client, token, "sendMessage",
                               json={"chat_id": int(chat), "text": text, "parse_mode": "HTML",
                                     "disable_web_page_preview": True})
            sent_any = True
            if reply is None or not _confirmed(reply, chat):
                ok = False
                log.warning("desk report part %d of %d not confirmed (%s)", i, len(texts),
                            why or "reply from another chat")
        return ok
    except Exception as exc:                   # deliver never raises; the type is enough to debug
        log.warning("desk report not sent (%s)", type(exc).__name__)
        return False
