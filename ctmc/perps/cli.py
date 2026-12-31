"""The perps paper desk's command line (docs/PERPS_SPEC.md 6.21): `python -m ctmc perps <command>`.

  perps run [--minutes N] [--data-dir DIR] [--no-alerts]     the 24/7 paper desk (refuses --live)
  perps status [--probe] [--timeout S]                       heartbeat, books, feeds; --probe asks every venue
  perps report [--days N]                                     each book's results from the store, in R first
  perps download --symbols BTC,ETH,SOL --start D --end D --dest DIR
                                                              Binance history for a backtest (data.binance.vision)
  perps backtest --data DIR --start D --end D [--books a,b] [--out DIR] [--check] [--force]
                                                              history through the live code, losers by exit
  perps parity [--days N]                                     replay what the desk stored, diff the journals
  perps compare --mine FILE [--days N] [--tz ZONE]            your exported trades beside the books (terminal only)
  perps journal [--days N] [--book NAME] [--data-dir DIR]     the explained journal: why each paper decision

Paper only: nothing here signs, sends or holds an order or a key, and `run` refuses `--live`. Dates are UTC;
`--end` is exclusive (the midnight after the last day), so `--start 2025-01-01 --end 2025-02-01` is January.
This module never imports the meme stack (ctmc.models, ctmc.storage, ctmc.report, ctmc.strategy, ...): the
perps process loads only ctmc.env, ctmc.alerts and ctmc.perps. Heavy modules are imported inside the command
that needs them, so `perps --help` stays light.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import csv
import json
import logging
import math
import os
import re
import sqlite3
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ctmc.env import _load_dotenv

__all__ = ["main", "build_parser", "runner_lock", "RunnerBusy", "probe", "read_mine", "trade_stats",
           "load_pcfg", "parse_when"]

log = logging.getLogger("ctmc.perps.cli")

REPO = Path(__file__).resolve().parents[2]       # the repository root (the image's /app)
PRIVATE = REPO / "data" / "private"              # git-ignored: the only place in the repo compare reads from
DATA = "data"
STORE_NAME = "perps.sqlite"
INTEL_NAME = "perps-intel.sqlite"
LOCK_NAME = "perps-runner.sqlite"
PARITY_NAME = "perps-parity.json"
DAY = 86400
PROBE_TIMEOUT_S = 15.0
FRESH_S = 45                                      # the desk's own freshness rule for the heartbeat (6.20)
MAX_MINE_BYTES = 50 * 1024 * 1024                 # an export larger than this is not a trade history
MAX_MINE_ROWS = 200_000


class RunnerBusy(RuntimeError):
    """Another `perps run` holds the lock of this data directory."""


class _Refused(Exception):
    """A request the command line will not carry out; the message says why (exit code 2)."""


# --------------------------------------------------------------------------------------------- #
# small shared pieces

def _out(text: str = "") -> None:
    try:
        print(text)
    except UnicodeEncodeError:                    # a console that cannot show a character: never crash on it
        print(text.encode("ascii", "replace").decode("ascii"))


def _setup_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)     # request lines are noise (and carry URLs)


def load_pcfg(path: str | Path) -> dict:
    """The validated perps section of config.yaml (ctmc/perps/config.py). A missing file means the defaults;
    an invalid section raises ValueError with the setting's name."""
    import yaml

    from ctmc.perps.config import perps_config
    p = Path(path)
    try:
        with p.open(encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}
    except FileNotFoundError:
        log.warning("%s not found: the perps defaults apply", p)
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError(f"{p} does not hold a mapping of settings")
    return perps_config(raw)


def parse_when(text: str, what: str = "date") -> float:
    """UTC epoch seconds from "YYYY-MM-DD" (midnight) or "YYYY-MM-DDTHH:MM" (a time zone given wins)."""
    s = str(text).strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            d = date.fromisoformat(s)
            return float(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp())
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        raise _Refused(f"{what} {text!r} is not a date (YYYY-MM-DD, or YYYY-MM-DDTHH:MM in UTC)") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return float(dt.timestamp())


def _span(start: str, end: str) -> tuple[float, float]:
    s, e = parse_when(start, "--start"), parse_when(end, "--end")
    if not e > s:
        raise _Refused("--end must come after --start (--end is exclusive: the midnight after the last day)")
    return s, e


def _days(s: float, e: float) -> tuple[date, date]:
    """The UTC days a [s, e) window touches: first_day = date(s), last_day = date(e - 1)."""
    return (datetime.fromtimestamp(s, tz=timezone.utc).date(),
            datetime.fromtimestamp(e - 1, tz=timezone.utc).date())


def _zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        raise _Refused(f"unknown time zone {name!r}") from None


def _when(ts: Any, tz: ZoneInfo) -> str:
    if not isinstance(ts, (int, float)) or isinstance(ts, bool) or not math.isfinite(ts) or ts <= 0:
        return "n/a"
    return datetime.fromtimestamp(ts, tz=tz).strftime("%a %b %d %H:%M %Z")


def _ago(seconds: Any) -> str:
    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or not math.isfinite(seconds):
        return "n/a"
    if seconds < 0:
        return f"{-seconds:.0f} s in the future (clock fault)"
    if seconds < 120:
        return f"{seconds:.0f} s"
    if seconds < 7200:
        return f"{seconds / 60:.0f} min"
    if seconds < 3 * DAY:
        return f"{seconds / 3600:.1f} h"
    return f"{seconds / DAY:.1f} days"


def _fin(x: Any) -> float | None:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    return float(x) if math.isfinite(x) else None


def _money(x: Any) -> str:
    v = _fin(x)
    return "n/a" if v is None else f"{'+' if v >= 0 else '-'}${abs(v):,.2f}"


def _usd(x: Any) -> str:
    v = _fin(x)
    return "n/a" if v is None else f"${v:,.2f}"


def _pct(x: Any, digits: int = 1) -> str:
    v = _fin(x)
    return "n/a" if v is None else f"{v * 100:+.{digits}f}%"


def _r(x: Any) -> str:
    v = _fin(x)
    return "n/a" if v is None else f"{v:+.2f}R"


def _num(x: Any, fmt: str = ".2f") -> str:
    v = _fin(x)
    return "n/a" if v is None else format(v, fmt)


def _clean(value: Any, limit: int = 120) -> str:
    """Untrusted text (a stored detail, a CSV cell, a venue's error) as one short printable line."""
    text = re.sub(r"[\x00-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069]", " ", str(value)[:limit])
    return " ".join(text.split())


def _table(rows: Sequence[Sequence[str]], header: Sequence[str]) -> list[str]:
    widths = [max(len(str(x)) for x in col) for col in zip(header, *rows)]
    fmt = lambda r: "  ".join(str(x).ljust(w) for x, w in zip(r, widths)).rstrip()   # noqa: E731
    return [fmt(header), fmt(["-" * w for w in widths]), *(fmt(r) for r in rows)]


def _events_path(pcfg: Mapping) -> Path | None:
    """events.file as a path: relative to the working directory, else to the repository (as the engine)."""
    name = (pcfg.get("events") or {}).get("file")
    if not name:
        return None
    path = Path(name)
    if not path.is_absolute() and not path.exists() and (REPO / path).exists():
        return REPO / path
    return path


def _calendar(pcfg: Mapping) -> list[dict]:
    from ctmc.perps.events import load_calendar
    return load_calendar(_events_path(pcfg))


def _open_store(data_dir: Path):
    """The desk's store, read-only. Raises _Refused when it does not exist yet."""
    from ctmc.perps.store import PerpsStore
    path = Path(data_dir) / STORE_NAME
    if not path.exists():
        raise _Refused(f"no perps store at {path} yet: start the desk with `python -m ctmc perps run`")
    return PerpsStore(path, readonly=True)


# --------------------------------------------------------------------------------------------- #
# perps run

@contextlib.contextmanager
def runner_lock(path: str | Path) -> Iterator[None]:
    """One perps runner per data directory: an exclusive SQLite transaction on a lock file of its own, held
    for the whole run, like the meme runner's data/paper-runner.sqlite. The OS releases it if the process
    dies, so a crash never leaves a stale lock. Raises RunnerBusy when another runner holds it."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(p), timeout=0)
    try:
        try:
            db.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError:
            raise RunnerBusy(f"another perps runner holds {p}: only one may run per data directory") from None
        yield
    finally:
        db.close()


def build_engine(pcfg: dict, data_dir: Path, *, alerts_on: bool, env: Mapping = os.environ):
    """The live engine, its feeds and monitors, wired as engine.py expects (6.21). Returns (engine, closers):
    `closers` are awaitables-or-callables to run once the engine has stopped."""
    import httpx

    from ctmc.perps.engine import PerpsEngine
    from ctmc.perps.feeds.hub import FeedHub
    from ctmc.perps.feeds.hyperliquid import HyperliquidSource
    from ctmc.perps.flow_desk import FlowDesk
    from ctmc.perps.fresh import start_fresh
    from ctmc.perps.news import NewsMonitor
    from ctmc.perps.polymarket import PolymarketWatch
    from ctmc.perps.store import PerpsStore

    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    store = PerpsStore(data_dir / STORE_NAME)            # a foreign or other-version file raises StoreError
    intel = data_dir / INTEL_NAME
    http = httpx.AsyncClient(timeout=20, follow_redirects=False)
    tg = httpx.Client(timeout=15, follow_redirects=False)
    closers: list[Callable[[], Any]] = [store.close, tg.close, http.aclose]
    try:
        # A setup that starts from nothing (perps.fresh_start): the record so far is put away here, before
        # any account reads the store. The books and the buyers' account are built from it further down.
        start_fresh(store, data_dir, pcfg.get("fresh_start"), time.time())
        hub = FeedHub(pcfg, http)
        after = max(w[1] for w in pcfg["events"]["windows_min"].values())
        news = NewsMonitor({**pcfg["news"], "stale_after_s": pcfg["stale_after_s"], "after_min": after}, http, intel)
        poly = PolymarketWatch({**pcfg["polymarket"], "stale_after_s": pcfg["stale_after_s"]}, http, intel)
        notify = movers = None
        if alerts_on:
            from ctmc import alerts

            def notify(text: str) -> bool:
                return alerts.deliver_text(text, tg)
            wl = pcfg["report"]["meme_watchlist"]
            movers = (lambda: alerts.fetch_movers(tg, wl)) if wl else None
        flow = FlowDesk(pcfg, store, HyperliquidSource(http), http) if pcfg["flow"]["enabled"] else None
        engine = PerpsEngine(pcfg, store, hub, news, poly, notify=notify, movers=movers, env=env, flow=flow)
    except BaseException:
        store.close()
        tg.close()
        raise
    return engine, closers


async def _drive(engine, minutes: float | None, closers: Sequence[Callable[[], Any]]) -> None:
    loop = asyncio.get_running_loop()
    timer = loop.call_later(minutes * 60.0, engine.stop) if minutes else None
    try:
        await engine.run()            # installs the SIGINT/SIGTERM handlers itself (they call engine.stop())
    finally:
        if timer is not None:
            timer.cancel()
        for close in closers:
            try:
                res = close()
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                log.warning("closing %s failed", getattr(close, "__qualname__", close), exc_info=True)


def cmd_run(a, pcfg: dict) -> int:
    if a.live or a.ack:
        raise _Refused("perps runs on paper only: there is no live mode, and no order is ever sent")
    if a.minutes is not None and not (math.isfinite(a.minutes) and a.minutes > 0):
        raise _Refused("--minutes must be a positive number")
    from ctmc.perps.models import StoreError
    data_dir = Path(a.data_dir)
    _setup_logging()
    try:
        with runner_lock(data_dir / LOCK_NAME):
            try:
                engine, closers = build_engine(pcfg, data_dir, alerts_on=not a.no_alerts)
            except StoreError as exc:
                _out(f"perps: {exc}")
                return 1
            except ValueError as exc:                 # paper only, CTMC_PERPS_LIVE, a monitor's settings
                _out(f"perps: {exc}")
                return 2
            log.info("perps paper desk starting (data in %s%s%s)", data_dir,
                     f", stopping after {a.minutes:g} min" if a.minutes else "",
                     ", alerts off" if a.no_alerts else "")
            try:
                asyncio.run(_drive(engine, a.minutes, closers))
            except StoreError as exc:
                _out(f"perps: {exc}")
                return 1
            except KeyboardInterrupt:
                pass
    except RunnerBusy as exc:
        _out(f"perps: {exc}")
        return 1
    _out("perps: stopped (positions stay open and saved; waiting orders were dropped)")
    return 0


# --------------------------------------------------------------------------------------------- #
# perps status

def _health(store) -> dict | None:
    try:
        h = store.get("perps_health")
    except Exception:
        return None
    if isinstance(h, str):
        try:
            h = json.loads(h)
        except ValueError:
            return None
    return h if isinstance(h, dict) else None


def _some(n: Any, what: str) -> str:
    return f"{n} {what}" if n == 1 else f"{n} {what}s"


def _fresh_line(store, pcfg: Mapping, tz: ZoneInfo) -> list[str]:
    """The clean start the desk made last (perps.fresh_start, fresh.py), or the one the setting asks for and
    that could not be made yet; nothing when there is neither."""
    from ctmc.perps.fresh import KEY, PENDING
    mark, made, owed = pcfg.get("fresh_start"), store.get(KEY), store.get(PENDING)
    done = isinstance(made, dict) and made.get("mark")
    if mark and done != mark and isinstance(owed, dict) and owed.get("mark") == mark:
        return [f"Fresh start {_clean(mark, 32)}: NOT MADE ({_clean(owed.get('why') or 'no reason noted', 200)}, "
                f"tried {_when(owed.get('at'), tz)}). The accounts carry on as they were; the next start tries again"]
    if not done:
        return []
    head = f"Fresh start {_clean(done, 32)}: {_when(made.get('at'), tz)}"
    if not made.get("archive"):
        return [f"{head}, on a new store (there was no record to put away)"]
    return [f"{head}. Every account began again at its starting money; the record before it "
            f"({_some(made.get('trades', 'n/a'), 'closed trade')}, {_some(made.get('open', 'n/a'), 'open position')}) "
            f"is kept in {_clean(made['archive'], 80)}"]


def status_lines(store, pcfg: Mapping, now: float) -> list[str]:
    tz = _zone(pcfg.get("timezone"))
    lines = [f"Perps paper desk · status · {_when(now, tz)} (paper only)", f"Store: {store.path}",
             *_fresh_line(store, pcfg, tz)]
    h = _health(store)
    if h is None:
        lines.append("Heartbeat: none yet (the engine has not written its health)")
    else:
        ts = _fin(h.get("ts"))
        age = now - ts if ts is not None else None
        fresh = h.get("paper") is True and age is not None and 0 <= age <= FRESH_S
        if h.get("disabled"):
            state = "disabled in config.yaml (perps.enabled: false)"
        elif fresh:
            state = "fresh"
        else:
            state = "STALE: the engine is not beating (stopped, crashed or starting)"
        up = now - h["started_at"] if _fin(h.get("started_at")) else None
        lines.append(f"Heartbeat: {_ago(age)} ago, {state}")
        lines.append(f"  version {_clean(h.get('version') or 'n/a', 40)} · up {_ago(up)} · "
                     f"bar venue {_clean(h.get('venue') or 'n/a', 20)} · paper {h.get('paper') is True}")
        if h.get("setup"):
            lines.append(f"  setup {_clean(h['setup'], 40)}, running since {_when(h.get('setup_since'), tz)}")
        books = h.get("books") or {}
        if isinstance(books, dict) and books:
            rows = []
            for name, b in books.items():
                if isinstance(b, dict):
                    held_back = ["off: opens nothing new"] if b.get("opens") is False else []
                    held_back += [str(b["paused"])] if b.get("paused") else []
                    rows.append([_clean(name, 20), _usd(b.get("equity")), str(b.get("open", "n/a")),
                                 _usd(b.get("open_risk")), _money(b.get("day_net")), str(b.get("trades", "n/a")),
                                 _clean("; ".join(held_back) or "-", 84)])
            lines += ["", "Books", *("  " + x for x in _table(rows, ["book", "equity", "open", "open risk",
                                                                      "day net", "trades", "paused"]))]
        flow = h.get("flow")
        if isinstance(flow, dict):
            plan = ("today's trades are LATE, waiting for Binance's numbers" if flow.get("late")
                    else f"next trades {_when(flow.get('next'), tz)}")
            lines += ["", f"Follow the buyers: equity {_usd(flow.get('equity'))} · made {_money(flow.get('made'))} · "
                          f"{flow.get('open', 'n/a')} open · {plan}"]
        market = h.get("market") or {}
        if isinstance(market, dict) and market:
            from ctmc.perps.charts import price_label
            lines += ["", "Market"]
            for sym, m in market.items():
                if not isinstance(m, dict):
                    continue
                ready = m.get("readiness")
                waits = ("ready" if ready == [] else "waits for: " + "; ".join(_clean(x, 32) for x in ready[:4])
                         if isinstance(ready, list) else "readiness n/a")
                lines.append(f"  {_clean(sym, 8)} {price_label(sym, m.get('price'))} · 1h {_pct(m.get('chg_1h'))} · "
                             f"24h {_pct(m.get('chg_24h'))} · funding/8h {_pct(m.get('funding_8h'), 4)} · "
                             f"regime {_clean(m.get('regime') or 'n/a', 12)} · {waits}")
        blocked = h.get("blocked")
        if blocked:
            lines.append("")
            lines.append("Blocked for this run (a region refusal stays off until restart): "
                         + _clean(", ".join(map(str, blocked)) if isinstance(blocked, (list, tuple))
                                  else json.dumps(blocked, default=str), 300))
        limits = h.get("rate_limits")
        if limits:
            lines.append("Rate limits seen: " + _clean(json.dumps(limits, default=str), 300))
        notes = h.get("notes")
        if notes:
            lines.append("Notes: " + _clean(json.dumps(notes, default=str), 300))
        lines.append("")
        lines.append(f"Errors last hour {h.get('errors_1h', 'n/a')} · loop lag {_num(h.get('loop_lag_ms'), '.0f')} ms · "
                     f"decisions last hour {h.get('decisions_1h', 'n/a')} · CPU {_num(h.get('cpu_pct_1h'), '.1f')}% · "
                     f"RSS {_num(h.get('rss_mb'), '.0f')} MB")
        parity = h.get("parity")
        if isinstance(parity, dict) and _fin(parity.get("agreement")) is not None:
            lines.append(f"Parity: {parity['agreement'] * 100:.0f}% agreement ({_when(parity.get('ts'), tz)})")
    feeds = (h or {}).get("feeds") if h else None
    rows = []
    if isinstance(feeds, list) and feeds:
        for f in feeds[:40]:
            if isinstance(f, dict):
                rows.append([_clean(f.get("source", ""), 16), _clean(f.get("kind", ""), 16),
                             _clean(f.get("symbol", "") or "-", 8), "ok" if f.get("ok") else "FAIL",
                             _ago(f.get("age_s")), _clean(f.get("detail", ""), 80)])
    else:
        try:
            stored = store.feed_statuses()
        except Exception:
            stored = []
        for st in stored[:40]:
            age = now - st.last_ts if _fin(st.last_ts) is not None else None
            rows.append([_clean(st.source, 16), _clean(st.kind, 16), _clean(st.symbol or "-", 8),
                         "ok" if st.ok else "FAIL", _ago(age), _clean(st.detail, 80)])
    if rows:
        lines += ["", "Feeds", *("  " + x for x in _table(rows, ["source", "kind", "symbol", "state", "age",
                                                                  "detail"]))]
    try:
        starts = store.get("perps_starts")
        if isinstance(starts, str):
            starts = json.loads(starts)
    except Exception:
        starts = None
    if isinstance(starts, list) and starts:
        last = starts[-1]
        last = last.get("ts") if isinstance(last, dict) else last
        lines.append("")
        lines.append(f"Starts recorded: {len(starts)} (last {_when(last, tz)})")
    try:
        positions = store.positions()
    except Exception:
        positions = []
    if positions:
        lines += ["", "Open positions"]
        for p in positions:
            stop = "no stop" if p.stop is None else f"stop {_num(p.stop, ',.4g')} ({_clean(p.stop_reason, 20)})"
            lines.append(f"  {_clean(p.variant, 20)} {_clean(p.symbol, 8)} {_clean(p.side, 6)} entry "
                         f"{_num(p.entry, ',.4g')} {stop} · {_num(p.leverage, '.0f')}x · opened "
                         f"{_when(p.opened_at, tz)}")
    return lines


def cmd_status(a, pcfg: dict) -> int:
    rc = 0
    try:
        store = _open_store(Path(a.data_dir))
    except _Refused as exc:
        _out(f"perps: {exc}")
        store, rc = None, 1
    if store is not None:
        try:
            for line in status_lines(store, pcfg, time.time()):
                _out(line)
        finally:
            store.close()
    if a.probe:
        _setup_logging()
        rows = asyncio.run(probe(pcfg, timeout=a.timeout))
        for line in probe_lines(rows, pcfg):
            _out(line)
        rc = 0 if any(r["ok"] for r in rows) else 1
    return rc


# --------------------------------------------------------------------------------------------- #
# the probe: which venues answer from this machine (public endpoints only)

class _Tracked:
    """Wraps a websocket connect so the probe knows the handshake went through, and to which host:port."""

    def __init__(self, inner, url: str, state: dict) -> None:
        self._inner, self._url, self._state = inner, url, state

    async def __aenter__(self):
        ws = await self._inner.__aenter__()
        self._state["connected"] = time.monotonic()
        self._state["endpoint"] = _endpoint(self._url)
        return ws

    async def __aexit__(self, *exc):
        return await self._inner.__aexit__(*exc)


def _endpoint(url: str) -> str:
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(url)
        port = parts.port or (443 if parts.scheme in ("wss", "https") else 80)
        return f"{parts.hostname}:{port}"
    except ValueError:
        return "?"


def _tracking(connect: Callable, state: dict) -> Callable:
    def wrapped(url: str):
        state["endpoint"] = _endpoint(url)
        return _Tracked(connect(url), url, state)
    return wrapped


def _why(exc: BaseException) -> tuple[str, str]:
    """(verdict, detail) for a probe failure, through the feeds' own classes."""
    from ctmc.perps.feeds.base import Blocked, RateLimited
    text = _clean(exc, 160) or type(exc).__name__
    if isinstance(exc, Blocked):
        return "blocked", f"refused for this region ({text})"
    if isinstance(exc, RateLimited):
        return "rate_limited", f"rate limited ({text})"
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "timeout", "no answer in time"
    return "error", f"failed ({text})"


def _build_sources(pcfg: Mapping, http, states: dict[str, dict]) -> dict[str, Any]:
    import importlib

    from ctmc.perps.feeds.base import default_connect
    from ctmc.perps.feeds.hub import VENUE_CLASSES
    names = dict.fromkeys(list(pcfg["sources"]["bars"]) + list(pcfg["sources"]["liquidations"]))
    out: dict[str, Any] = {}
    for name in names:
        spec = VENUE_CLASSES.get(name)
        if spec is None:
            continue
        cls = getattr(importlib.import_module(spec[0]), spec[1])
        out[name] = cls(http, connect=_tracking(default_connect, states.setdefault(name, {})))
    return out


async def _probe_rest(src, symbol: str, timeout: float, clock) -> tuple[bool, str, str]:
    now = clock()
    try:
        bars = await asyncio.wait_for(src.candles(symbol, "1m", now - 600, now), timeout)
    except Exception as exc:
        verdict, detail = _why(exc)
        return False, verdict, detail
    return True, "ok", f"answers ({len(bars)} 1m bars of {symbol} for the last 10 min)"


async def _probe_stream(src, kind: str, symbols: list[str], state: dict, timeout: float) -> tuple[bool, str, str]:
    got = asyncio.Event()
    first: dict = {}

    def on_item(*_args) -> None:
        if not got.is_set():
            first["t"] = time.monotonic()
            got.set()

    began = time.monotonic()
    if kind == "trades":
        task = asyncio.ensure_future(src.stream_trades(symbols, on_item))
    else:
        task = asyncio.ensure_future(src.stream_liquidations(symbols, on_item))
    waiter = asyncio.ensure_future(got.wait())
    try:
        done, _ = await asyncio.wait({task, waiter}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in (task, waiter):
            if not t.done():
                t.cancel()
        await asyncio.gather(task, waiter, return_exceptions=True)
    where = f" on {state['endpoint']}" if state.get("endpoint") else ""
    if got.is_set():
        return True, "ok", f"streams{where} (first {kind[:-1] if kind == 'trades' else 'liquidation'} after " \
                           f"{first['t'] - began:.1f} s)"
    if task in done and task.exception() is not None:
        verdict, detail = _why(task.exception())
        return False, verdict, detail + where
    if state.get("connected"):
        quiet = " (normal when nothing is being liquidated)" if kind == "liquidations" else ""
        return True, "connected", f"handshake ok{where}; no {kind} message in {timeout:g} s{quiet}"
    return False, "timeout", f"no handshake{where} in {timeout:g} s"


async def probe(pcfg: Mapping, *, sources: Mapping[str, Any] | None = None, http=None,
                timeout: float = PROBE_TIMEOUT_S, clock: Callable[[], float] = time.time) -> list[dict]:
    """Ask every configured venue once, public endpoints only, and say which answer from this machine:
    REST candles for a bar venue (Binance answers HTTP 451 from a US region), and one websocket handshake per
    venue (OKX on port 443, Bybit's refused handshake read through its 403 rule), held until its first
    message or `timeout`. Nothing is sent but reads and subscriptions. `sources` (name -> source) replaces
    the real venue classes (tests). Returns rows {venue, check, ok, verdict, detail}."""
    import httpx
    states: dict[str, dict] = {}
    own_http = None
    if sources is None:
        own_http = http = http or httpx.AsyncClient(timeout=timeout, follow_redirects=False)
        sources = _build_sources(pcfg, http, states)
    else:
        for name, src in sources.items():
            state = states.setdefault(name, {})
            if callable(getattr(src, "connect", None)):
                src.connect = _tracking(src.connect, state)
    bars = list(pcfg["sources"]["bars"])
    liqs = list(pcfg["sources"]["liquidations"])
    symbols = list(pcfg["symbols"])
    sym = symbols[0] if symbols else "BTC"

    async def one(name: str, src) -> list[dict]:
        kinds = set(getattr(src, "kinds", ()) or ())
        rows = []
        if name in bars and "candles" in kinds:
            ok, verdict, detail = await _probe_rest(src, sym, timeout, clock)
            rows.append({"venue": name, "check": "REST", "ok": ok, "verdict": verdict, "detail": detail})
        stream = "trades" if name in bars and "trades" in kinds else \
            "liquidations" if name in liqs and "liquidations" in kinds else None
        if stream:
            ok, verdict, detail = await _probe_stream(src, stream, symbols, states.setdefault(name, {}), timeout)
            rows.append({"venue": name, "check": f"stream ({stream})", "ok": ok, "verdict": verdict,
                         "detail": detail})
        if not rows:
            rows.append({"venue": name, "check": "-", "ok": False, "verdict": "unused",
                         "detail": "serves nothing this desk asks of it"})
        return rows

    try:
        results = await asyncio.gather(*(one(n, s) for n, s in sources.items()))
    finally:
        if own_http is not None:
            await own_http.aclose()
    return [row for rows in results for row in rows]


def probe_lines(rows: list[dict], pcfg: Mapping) -> list[str]:
    lines = ["", "Venue probe from this machine (public endpoints only; nothing but reads)"]
    lines += ["  " + x for x in _table([[r["venue"], r["check"], "yes" if r["ok"] else "NO", r["detail"]]
                                        for r in rows], ["venue", "check", "answers", "detail"])]
    rest_ok = {r["venue"] for r in rows if r["check"] == "REST" and r["ok"]}
    venue = next((v for v in pcfg["sources"]["bars"] if v in rest_ok), None)
    lines.append("")
    lines.append(f"Bar venue from here: {venue} (the first of sources.bars that answers)" if venue
                 else "Bar venue from here: none answers; the desk would beat and retry every 30 s")
    liq_ok = [r["venue"] for r in rows if r["check"].startswith("stream (liq") and r["ok"]]
    if any(r["check"].startswith("stream (liq") for r in rows):
        lines.append("Liquidation streams that connect: " + (", ".join(liq_ok) if liq_ok else "none"))
    if any(r["verdict"] == "blocked" for r in rows):
        lines.append("A blocked venue stays off for the whole run (no blocked_retry_hours since revision 2.5).")
    return lines


# --------------------------------------------------------------------------------------------- #
# perps report

def _account(pcfg: Mapping, book: str) -> Mapping:
    """What a book's paper account starts with and when it is topped up."""
    from ctmc.perps.config import variant_config
    from ctmc.perps.flow import BOOK
    return pcfg["flow"] if book == BOOK else variant_config(dict(pcfg), book)["risk"]


def _day_lines(store, pcfg: Mapping, book: str, trades: list, since: float, end: float | None) -> list[str]:
    """One book's window day by day in the owner's time zone; [] when nothing closed and nothing was sampled."""
    from ctmc.perps.flow import BOOK
    from ctmc.perps.flow_book import flow_refills
    from ctmc.perps.paper import paper_refills
    from ctmc.perps.stats import by_day, equity_at
    risk, tz = _account(pcfg, book), pcfg.get("timezone") or "UTC"
    history = [t for t in store.trades(variant=book, until=end)
               if _fin(t.closed_at) is not None and _fin(t.net) is not None]
    if book == BOOK:
        added = [row for row in flow_refills(store) if end is None or row[0] < end]
    else:
        added = paper_refills(sorted(((t.closed_at, t.net) for t in history), key=lambda row: row[0]),
                              float(risk["starting_equity"]), risk["refill_below_usd"], float(risk["refill_usd"]))
    equity = [row for row in store.equity_series(book, since - 7 * DAY) if end is None or row[0] < end]
    rows = by_day(trades, tz, equity, added, equity_at(since, equity, history, float(risk["starting_equity"]), added))
    if not rows:
        return []
    cell = lambda r: [r["day"].strftime("%a %b %d") if r["day"] else "all", str(r["closed"]),     # noqa: E731
                      str(r["wins"]), _money(r["net"]), _usd(r["equity"]), _money(r["change"])]
    known = [r for r in rows if r["change"] is not None]
    total = {"day": None, "closed": sum(r["closed"] for r in rows), "wins": sum(r["wins"] for r in rows),
             "net": math.fsum(r["net"] for r in rows), "equity": known[-1]["equity"] if known else None,
             "change": math.fsum(r["change"] for r in known) if known else None}
    closed = [r for r in rows if r["closed"]]
    lines = ["", f"{book} day by day ({tz}; closed trades after costs, the account at the end of the day)",
             *("  " + x for x in _table([cell(r) for r in [*rows, total]],
                                        ["day", "closed", "won", "net", "account", "change"])),
             f"  Days up: {sum(r['net'] > 0 for r in closed)} of {len(closed)} by closed trades, "
             f"{sum(r['change'] > 0 for r in known)} of {len(known)} by the account (open trades counted)."]
    new = [f"{_usd(usd)} on {_when(ts, _zone(tz))}" for ts, usd in added if ts >= since]
    if new:
        lines.append("  Paper money added, not a result: " + ", ".join(new) + ".")
    return lines


def _trade_lines(store, tz: ZoneInfo, book: str, closed: list) -> list[str]:
    """A book's trades one by one, closed in the window and open now, so that each can be checked against its rules."""
    size = lambda t: _usd(t.qty * t.entry)                                                       # noqa: E731
    lines = []
    if closed:
        rows = [[_clean(t.symbol, 12), t.side, _when(t.opened_at, tz), _when(t.closed_at, tz), _num(t.entry, ".6g"),
                 _num(t.exit, ".6g"), size(t), _money(t.net), _clean(t.reason, 16)] for t in closed]
        lines += ["", f"{book} trades closed", *("  " + x for x in _table(rows, [
            "coin", "side", "opened", "closed", "entry", "exit", "size", "net", "why"]))]
    held = store.positions(book)
    if held:
        rows = [[_clean(p.symbol, 12), p.side, _when(p.opened_at, tz), _num(p.entry, ".6g"), size(p),
                 _usd(p.fees_paid + p.funding_paid)] for p in held]
        lines += ["", f"{book} trades open", *("  " + x for x in _table(rows, [
            "coin", "side", "opened", "entry", "size", "fees and funding"]))]
    return lines


def report_lines(store, pcfg: Mapping, now: float, days: float, *, start: float | None = None,
                 end: float | None = None) -> list[str]:
    """Each book's results for the last `days` days, or for closes in [start, end) (one setup's live record)."""
    from ctmc.perps import stats
    from ctmc.perps.backtest import format_losers, losers_by_exit
    from ctmc.perps.flow import BOOK as FLOW
    tz_name = pcfg.get("timezone") or "UTC"
    since = now - days * DAY if start is None else start
    period = f"the last {days:g} days"
    if start is not None:
        zone = _zone(tz_name)
        period = f"{_when(start, zone)} to {_when(end, zone) if end is not None else 'now'}"
    lines = [f"Perps paper desk · {period} · paper only",
             "R per position after fees, slippage and funding comes first. A book is judged only with at least "
             "100 positions and 30 losses.", ""]
    trades: dict[str, list] = {}
    rows = []
    books = list(pcfg["variants"])
    if any(end is None or ts < end for ts, _ in store.equity_series(FLOW, since)):       # it ran in this window
        books.append(FLOW)
    for name in books:
        try:
            got = store.trades(variant=name, since=since, until=end)
        except Exception:
            got = []
        trades[name] = got
        start = float(_account(pcfg, name)["starting_equity"])
        try:
            eq = store.equity_series(name, since)
            if end is not None:
                eq = [row for row in eq if row[0] < end]
        except Exception:
            eq = None
        s = stats.summarize(got, start, tz_name, eq or None)
        ci = s.get("expectancy_r_ci")
        interval = f"{_r(ci[0])}..{_r(ci[1])}" if isinstance(ci, (list, tuple)) and len(ci) == 2 else "n/a"
        win = _fin(s.get("win_rate"))
        rows.append([name, str(s["trades"]), f"{s['wins']}/{s['losses']}",
                     "n/a" if win is None else f"{win * 100:.0f}%", _r(s.get("expectancy_r")), interval,
                     _money(s.get("net")), _usd(s.get("max_drawdown")), str(s.get("liquidations", 0)),
                     _clean(s.get("verdict"), 40)])
    lines += _table(rows, ["book", "positions", "W/L", "win", "exp R", "95% interval", "net", "max DD", "liq",
                           "verdict"])
    for name in books:
        if name in ("base", FLOW) or name in pcfg["alerts"]["trade_books"]:         # the books of the Telegram report
            try:
                lines += _day_lines(store, pcfg, name, trades[name], since, end)
                if name == FLOW:
                    lines += _trade_lines(store, _zone(tz_name), name, trades[name])
            except Exception:
                lines += ["", f"{name} day by day: not readable"]
    try:
        open_pos = store.positions()
    except Exception:
        open_pos = []
    if open_pos:
        held = Counter(p.variant for p in open_pos)
        lines += ["", "Open now: " + ", ".join(f"{b} {n}" for b, n in sorted(held.items()))]
    try:
        skips = Counter(d.code for d in store.decisions(since=since, variant="base", limit=None)
                        if d.action == "skip" and (end is None or d.ts < end))
    except Exception:
        skips = Counter()
    if skips:
        lines += ["", "base skips: " + ", ".join(f"{_clean(c, 20)} {n}" for c, n in skips.most_common(8))]
    lines += ["", format_losers(losers_by_exit({b: t for b, t in trades.items() if t}))
              if any(trades.values()) else "No closed positions in this window yet."]
    return lines


def cmd_report(a, pcfg: dict) -> int:
    if not (math.isfinite(a.days) and a.days > 0):
        raise _Refused("--days must be a positive number")
    if a.end and not a.start:
        raise _Refused("--end needs --start")
    start = parse_when(a.start, "--start") if a.start else None
    end = parse_when(a.end, "--end") if a.end else None
    if start is not None and end is not None and not end > start:
        raise _Refused("--end must come after --start")
    store = _open_store(Path(a.data_dir))
    try:
        for line in report_lines(store, pcfg, time.time(), a.days, start=start, end=end):
            _out(line)
    finally:
        store.close()
    return 0


# --------------------------------------------------------------------------------------------- #
# perps download

def cmd_download(a, pcfg: dict, *, http=None) -> int:
    import httpx

    from ctmc.perps import history
    s, e = _span(a.start, a.end)
    first, last = _days(s, e)
    warmup = a.warmup_days if a.warmup_days is not None else int(pcfg["backtest"]["warmup_days"])
    if warmup < 0:
        raise _Refused("--warmup-days cannot be negative")
    symbols = _symbols(a.symbols, pcfg)
    files: list[tuple[str, str]] = []
    for sym in symbols:
        files += history.backtest_files(sym, first, last, warmup)
    dest = Path(a.dest)
    _setup_logging()
    _out(f"Downloading Binance USD-M history for {', '.join(symbols)}: {first} to {last} (UTC, both included), "
         f"{warmup} warm-up days, {len(files)} files into {dest}")

    async def go():
        client = http or httpx.AsyncClient(timeout=60, follow_redirects=False)
        try:
            return await history.download(files, dest, client, verify=not a.no_verify)
        finally:
            if http is None:
                await client.aclose()
    try:
        res = asyncio.run(go())
    except history.HistoryError as exc:
        _out(f"perps download: {exc}")
        return 1
    _out(f"Ready: {len(res)} files ({len(res.fetched)} downloaded now, {len(res.present)} already there and "
         f"verified). Not published (HTTP 404: not out yet, or before the listing): {len(res.missing)}. "
         f"Failed their checksum: {len(res.failed)}.")
    for rel in res.failed[:20]:
        _out(f"  checksum failed (run again to retry): {rel}")
    if res.failed:
        return 1
    _out(f"Next: python -m ctmc perps backtest --data {dest} --start {a.start} --end {a.end}")
    return 0


def _symbols(text: str | None, pcfg: Mapping) -> list[str]:
    from ctmc.perps.models import SYMBOLS
    if not text:
        return list(pcfg["symbols"])
    from ctmc.perps.models import canonical_symbol
    parsed = [canonical_symbol(s) for s in text.split(",") if s.strip()]
    bad = [s.strip() for s, canon in zip((p for p in text.split(",") if p.strip()), parsed) if canon is None]
    out = list(dict.fromkeys(s for s in parsed if s is not None))
    if bad or not out:
        raise _Refused(f"--symbols takes {', '.join(SYMBOLS)}; got {', '.join(bad) or 'nothing'}")
    return out


# --------------------------------------------------------------------------------------------- #
# perps backtest

def _mem_total_gib() -> float | None:
    """MemTotal of this machine in GiB, from /proc/meminfo; None where that file does not exist."""
    try:
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) / (1024 * 1024)
    except (OSError, ValueError, IndexError):
        return None
    return None


def _be_nice() -> None:
    try:
        os.nice(max(0, 19 - os.nice(0)))
    except (AttributeError, OSError):
        log.warning("could not lower this process's priority (nice 19)")


def cmd_backtest(a, pcfg: dict) -> int:
    from ctmc.perps.backtest import Backtester, format_losers, load_data, losers_by_exit, write_report
    s, e = _span(a.start, a.end)
    need = float(pcfg["backtest"]["min_mem_gib"])
    have = _mem_total_gib()
    if have is not None and have < need:
        if not a.force:
            raise _Refused(f"this machine has {have:.2f} GiB of memory, under backtest.min_mem_gib ({need:g}): "
                           "backtests run off the VM. Pass --force to run anyway at the lowest priority")
        _be_nice()
    elif a.force:
        _be_nice()
    books = [b.strip() for b in a.books.split(",") if b.strip()] if a.books else None
    if books:
        unknown = [b for b in books if b not in pcfg["variants"]]
        if unknown:
            raise _Refused(f"unknown book(s): {', '.join(unknown)} (configured: {', '.join(pcfg['variants'])})")
    symbols = _symbols(a.symbols, pcfg)
    pcfg = dict(pcfg, symbols=symbols)
    out = Path(a.out) if a.out else Path(DATA) / "private" / f"backtest-{a.start}-{a.end}".replace(":", "")
    _setup_logging()
    try:
        data = load_data(Path(a.data), symbols, s, e, int(pcfg["backtest"]["warmup_days"]))
        cal = _calendar(pcfg) or None
        t0 = time.monotonic()
        res = Backtester(pcfg, data, books=books, calendar=cal, check=a.check, journal=True).run()
    except ValueError as exc:
        _out(f"perps backtest: {exc}")
        return 1
    paths = write_report(res, out)
    _out(f"Backtest done in {time.monotonic() - t0:.0f} s (paper only). Report: "
         + ", ".join(str(p) for p in paths))
    rows = []
    for name, summ in res.summary.items():
        rows.append([name, str(summ.get("trades")), _r(summ.get("expectancy_r")), _money(summ.get("net")),
                     str(summ.get("liquidations", 0)), _clean(summ.get("verdict"), 40)])
    for line in _table(rows, ["book", "positions", "exp R", "net", "liq", "verdict"]):
        _out(line)
    _out("")
    _out(format_losers(losers_by_exit(res.trades)))
    return 0


# --------------------------------------------------------------------------------------------- #
# perps parity

def cmd_parity(a, pcfg: dict) -> int:
    from ctmc.perps.backtest import parity
    from ctmc.perps.models import StoreError
    if not (math.isfinite(a.days) and a.days > 0):
        raise _Refused("--days must be a positive number")
    data_dir = Path(a.data_dir)
    path = data_dir / STORE_NAME
    if not path.exists():
        raise _Refused(f"no perps store at {path} yet: parity replays what the running desk stored")
    now = time.time()
    try:
        res = parity(pcfg, path, now - a.days * DAY, now, out=data_dir / PARITY_NAME, calendar=_calendar(pcfg))
    except (StoreError, ValueError) as exc:
        _out(f"perps parity: {exc}")
        return 1
    _out(f"Parity over the last {a.days:g} days, written to {data_dir / PARITY_NAME}")
    if res.get("status") == "insufficient_seeds":
        _out("Not enough stored history to seed the replay: missing " + ", ".join(map(str, res.get("missing", [])))
             + ". Let the desk run longer (the 1w trend needs about 105 daily bars from the venue).")
        return 0
    agreement = _fin(res.get("agreement"))
    _out(f"status {res.get('status')} · venue {res.get('venue')} · agreement "
         f"{'n/a' if agreement is None else f'{agreement * 100:.1f}%'} · compared {res.get('compared')} · "
         f"agreed {res.get('agreed')} · disagreements {res.get('disagreements')}")
    diffs = res.get("differences") or {}
    if diffs:
        _out("Normalized differences: " + ", ".join(f"{k} {v}" for k, v in diffs.items()))
    if res.get("positions_open_at_start"):
        _out("Open when the window began (the replay starts flat): "
             + ", ".join(f"{k} {v}" for k, v in res["positions_open_at_start"].items()))
    for m in (res.get("mismatches") or [])[:5]:
        _out("  mismatch: " + _clean(json.dumps(m, default=str), 200))
    return 0


# --------------------------------------------------------------------------------------------- #
# perps compare: the owner's exported trades beside the books, in the terminal only

ALIASES: dict[str, tuple[str, ...]] = {
    "open_time": ("open_time", "opened", "opened_at", "open", "open_date", "entry_time", "time_opened",
                  "open_timestamp", "start_time", "created_time", "created_at", "opening_time"),
    "close_time": ("close_time", "closed", "closed_at", "close", "close_date", "exit_time", "time_closed",
                   "close_timestamp", "end_time", "updated_time", "closing_time", "time", "date"),
    "symbol": ("symbol", "coin", "market", "pair", "instrument", "contract", "asset", "ticker", "contracts"),
    "side": ("side", "direction", "position_side", "dir", "long_short", "position"),
    "entry": ("entry", "entry_price", "open_price", "avg_entry_price", "average_entry_price", "avg_open_price",
              "entry_px", "open_avg_price", "avg_entry"),
    "exit": ("exit", "exit_price", "close_price", "avg_close_price", "average_close_price", "avg_exit_price",
             "exit_px", "close_avg_price", "avg_exit"),
    "size": ("size", "qty", "quantity", "amount", "sz", "contracts_size", "position_size", "closed_size",
             "base_size", "volume"),
    "notional": ("notional", "value", "position_value", "size_usd", "notional_value", "usd_value", "cost"),
    "leverage": ("leverage", "lev", "leverage_x"),
    "pnl": ("realized_pnl", "realised_pnl", "pnl", "closed_pnl", "profit", "net_pnl", "realized_profit",
            "realized", "profit_loss", "p_l", "pl", "closing_pnl"),
    "fees": ("fee", "fees", "commission", "trading_fee", "trading_fees", "total_fee", "total_fees",
             "fee_paid"),
    "reason": ("close_type", "exit_reason", "reason", "close_reason", "exit_type", "order_type", "type",
               "close_by", "exit_by"),
}
_STOP_WORDS = re.compile(r"\b(?:stop|stopped|stop[_ -]?loss|sl|trigger(?:ed)?)\b", re.IGNORECASE)
_LIQ_WORDS = re.compile(r"liquidat|\bliq\b|\badl\b|forced", re.IGNORECASE)


def _norm(name: str) -> str:
    s = re.sub(r"\(.*?\)|\[.*?\]", "", str(name)).strip().lower()
    s = re.sub(r"[^a-z0-9]+", "_", s).strip("_")
    return s


def _columns(header: Sequence[str]) -> dict[str, int]:
    norm = [_norm(h) for h in header]
    out: dict[str, int] = {}
    for field, names in ALIASES.items():
        for alias in names:
            hits = [i for i, n in enumerate(norm) if n == alias and i not in out.values()]
            if hits:
                out[field] = hits[0]
                break
    return out


def _parse_time(raw: str, tz: ZoneInfo) -> float | None:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        x = float(s.replace(",", ""))
    except ValueError:
        x = None
    if x is not None and math.isfinite(x) and x > 0:
        for scale in (1.0, 1e3, 1e6, 1e9):
            if x / scale < 1e11:
                return x / scale
        return None
    t = s.replace("Z", "+00:00").replace("/", "-")
    for fmt in (None, "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%m-%d-%Y %H:%M:%S", "%m-%d-%Y %H:%M",
                "%d-%m-%Y %H:%M:%S"):
        try:
            dt = datetime.fromisoformat(t) if fmt is None else datetime.strptime(t, fmt)
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        return dt.timestamp()
    return None


def _parse_num(raw: str | None) -> float | None:
    if raw is None:
        return None
    s = re.sub(r"[\s$€£,]|usdt|usdc|usd|x$", "", str(raw).strip().lower())
    if s.startswith("(") and s.endswith(")"):
        s = "-" + s[1:-1]
    try:
        v = float(s)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def _parse_side(raw: str | None) -> str | None:
    s = (raw or "").strip().lower()
    if not s:
        return None
    if any(w in s for w in ("short", "sell")):
        return "short"
    if any(w in s for w in ("long", "buy")):
        return "long"
    return None


def _symbol_of(raw: str | None) -> str:
    s = re.sub(r"[^A-Z0-9]", "", (raw or "").upper())
    for suffixes in (("PERP", "SWAP"), ("USDT", "USDC", "USD")):     # BTC-USDT-SWAP, BTCUSDT, ETH-PERP
        for suffix in suffixes:
            if s.endswith(suffix) and len(s) > len(suffix):
                s = s[: -len(suffix)]
                break
    return s[:12] or "?"


def _check_mine_path(path: Path) -> Path:
    """The export must stay out of the repository, or sit under data/private/ (git-ignored)."""
    real = path.resolve()
    inside = real == REPO or REPO in real.parents
    private = PRIVATE.resolve()
    if inside and not (private in real.parents):
        raise _Refused(f"{path} is inside the repository: keep your exported trades outside it, or under "
                       f"{PRIVATE.relative_to(REPO)}/ (git-ignored). The file is never copied anywhere")
    if not real.is_file():
        raise _Refused(f"{path} is not a file")
    if real.stat().st_size > MAX_MINE_BYTES:
        raise _Refused(f"{path} is larger than {MAX_MINE_BYTES >> 20} MB: not a trade export")
    return real


def read_mine(path: Path, tz: ZoneInfo) -> tuple[list[dict], dict]:
    """The owner's exported trades, read in place (never copied): one dict per closed trade with open/close
    times (epoch s), symbol, side, net (realized PnL as exported, else computed from entry, exit and size,
    fees off), fees, leverage, notional and how it ended ("stop", "liquidation" or None when the file does
    not say). Returns (rows, info) where info lists the columns matched and the rows skipped."""
    with open(path, encoding="utf-8-sig", errors="replace", newline="") as fh:
        sample = fh.read(8192)
        fh.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        reader = csv.reader(fh, dialect)
        header = next(reader, None)
        if not header:
            raise _Refused(f"{path.name} is empty")
        cols = _columns(header)
        if "close_time" not in cols and "open_time" not in cols:
            raise _Refused("no time column found (looked for open/close time and their usual names)")
        if "pnl" not in cols and not {"entry", "exit", "side"} <= set(cols):
            raise _Refused("no realized PnL column, and not enough to compute one (entry, exit, size and side)")
        rows, skipped = [], 0
        for n, rec in enumerate(reader):
            if n >= MAX_MINE_ROWS:
                break
            get = lambda f: rec[cols[f]] if f in cols and cols[f] < len(rec) else None   # noqa: E731
            closed = _parse_time(get("close_time") or "", tz) if "close_time" in cols else None
            opened = _parse_time(get("open_time") or "", tz) if "open_time" in cols else None
            if closed is None:
                closed = opened
            fees = _parse_num(get("fees"))
            pnl = _parse_num(get("pnl"))
            side = _parse_side(get("side"))
            entry, exit_, size = _parse_num(get("entry")), _parse_num(get("exit")), _parse_num(get("size"))
            notional = _parse_num(get("notional"))
            if pnl is None and None not in (entry, exit_, size, side):
                pnl = (exit_ - entry) * abs(size) * (1 if side == "long" else -1) - abs(fees or 0.0)
            if closed is None or pnl is None:
                skipped += 1
                continue
            if notional is None and entry is not None and size is not None:
                notional = abs(entry * size)
            reason_text = get("reason") or ""
            ended = "liquidation" if _LIQ_WORDS.search(reason_text) else \
                "stop" if _STOP_WORDS.search(reason_text) else None
            rows.append({"opened_at": opened, "closed_at": closed, "symbol": _symbol_of(get("symbol")),
                         "side": side, "net": pnl, "fees": fees, "leverage": _parse_num(get("leverage")),
                         "notional": notional, "ended": ended})
    info = {"columns": {f: _clean(header[i], 40) for f, i in cols.items()}, "skipped": skipped,
            "reason_column": "reason" in cols}
    return rows, info


def trade_stats(rows: Sequence[dict], tz: ZoneInfo, *, reason_known: bool = True) -> dict:
    """Trades, win rate, average win and loss, profit factor, average hold, losses by how they ended, and
    P&L by local hour of the open (the close when the open is unknown) for {net, opened_at, closed_at, ended}
    rows."""
    nets = [r["net"] for r in rows]
    wins = [x for x in nets if x > 0]
    losses = [x for x in nets if x < 0]
    holds = [r["closed_at"] - r["opened_at"] for r in rows
             if r.get("opened_at") is not None and r.get("closed_at") is not None and r["closed_at"] >= r["opened_at"]]
    lost = -math.fsum(losses)
    losers = [r for r in rows if r["net"] < 0]
    by_hour: dict[int, float] = {}
    for r in rows:
        at = r["opened_at"] if r.get("opened_at") is not None else r["closed_at"]
        h = datetime.fromtimestamp(at, tz=tz).hour
        by_hour[h] = by_hour.get(h, 0.0) + r["net"]
    return {"trades": len(rows), "wins": len(wins), "losses": len(losses),
            "win_rate": len(wins) / (len(wins) + len(losses)) if wins or losses else None,
            "net": math.fsum(nets), "avg_win": math.fsum(wins) / len(wins) if wins else None,
            "avg_loss": math.fsum(losses) / len(losses) if losses else None,
            "profit_factor": math.fsum(wins) / lost if losses and lost > 0 else None,
            "avg_hold_h": math.fsum(holds) / len(holds) / 3600 if holds else None,
            "stop_outs": sum(1 for r in losers if r.get("ended") == "stop"),
            "liquidations": sum(1 for r in losers if r.get("ended") == "liquidation"),
            "other_losses": sum(1 for r in losers if r.get("ended") not in ("stop", "liquidation")),
            "reason_known": reason_known, "by_hour": dict(sorted(by_hour.items()))}


def _book_rows(trades: Sequence) -> list[dict]:
    from ctmc.perps import stats
    from ctmc.perps.models import STOP_REASONS
    out = []
    for p in stats.positions_from_pieces(list(trades)):
        ended = "liquidation" if p.reason == "liquidation" else "stop" if p.reason in STOP_REASONS else None
        out.append({"opened_at": p.opened_at, "closed_at": p.closed_at, "net": p.net, "ended": ended,
                    "symbol": p.symbol, "side": p.side})
    return out


def compare_lines(mine: dict, books: Mapping[str, dict], tz: ZoneInfo) -> list[str]:
    who = ["you", *books]
    allstats = {"you": mine, **books}
    rows = []
    for name in who:
        s = allstats[name]
        win = _fin(s["win_rate"])
        losses = (f"{s['stop_outs']} stop / {s['liquidations']} liq / {s['other_losses']} other"
                  if s.get("reason_known", True) else f"{s['losses']} (the export does not say how they ended)")
        rows.append([name, str(s["trades"]), "n/a" if win is None else f"{win * 100:.0f}%", _money(s["avg_win"]),
                     _money(s["avg_loss"]), _num(s["profit_factor"]), _num(s["avg_hold_h"], ".1f"),
                     _money(s["net"]), losses])
    lines = _table(rows, ["who", "trades", "win", "avg win", "avg loss", "PF", "hold h", "net", "losses"])
    lines += ["", f"P&L by hour the trade opened ({tz.key})"]
    hours = sorted({h for s in allstats.values() for h in s["by_hour"]})
    hrows = [[f"{h:02d}", *(_money(allstats[n]["by_hour"].get(h)) if h in allstats[n]["by_hour"] else "-"
                            for n in who)] for h in hours]
    lines += _table(hrows, ["hour", *who]) if hrows else ["(no trades)"]
    return lines


def cmd_compare(a, pcfg: dict) -> int:
    if not (math.isfinite(a.days) and a.days > 0):
        raise _Refused("--days must be a positive number")
    path = _check_mine_path(Path(a.mine).expanduser())
    file_tz = _zone(a.tz)
    desk_tz = _zone(pcfg.get("timezone"))
    rows, info = read_mine(path, file_tz)
    now = time.time()
    since = now - a.days * DAY
    rows = [r for r in rows if r["closed_at"] >= since]
    mine = trade_stats(rows, desk_tz, reason_known=info["reason_column"])
    books: dict[str, dict] = {}
    try:
        store = _open_store(Path(a.data_dir))
    except _Refused as exc:
        _out(f"(books: {exc})")
        store = None
    if store is not None:
        try:
            for name in pcfg["variants"]:
                books[name] = trade_stats(_book_rows(store.trades(variant=name, since=since)), desk_tz)
        finally:
            store.close()
    _out(f"Your trades beside the paper books · the last {a.days:g} days · read in place, never copied or saved")
    _out("Columns matched: " + ", ".join(f"{k}={v}" for k, v in info["columns"].items())
         + (f" · rows skipped (no time or P&L): {info['skipped']}" if info["skipped"] else ""))
    _out("Your P&L is the export's realized PnL as written (exchanges differ on whether fees are already off); "
         "the books' is after fees, slippage and funding.")
    _out("")
    for line in compare_lines(mine, books, desk_tz):
        _out(line)
    return 0


# --------------------------------------------------------------------------------------------- #
# the parser and main

# --------------------------------------------------------------------------------------------- #
# perps journal

def cmd_journal(a, pcfg: dict) -> int:
    """Print the recent explained journal (6.22) from <data-dir>/perps-journal/YYYY-MM-DD.md."""
    from ctmc.perps.journal import JOURNAL_DIR, read_journal
    if not (a.days > 0) or a.days > 400:
        raise _Refused("--days must be above 0 and at most 400")
    if a.book is not None and a.book not in pcfg["variants"]:
        raise _Refused(f"unknown book {a.book!r} (configured: {', '.join(pcfg['variants'])})")
    folder = Path(a.data_dir) / JOURNAL_DIR
    if not folder.is_dir():
        _out(f"No journal yet under {folder}: the desk writes it while it runs (perps run).")
        return 1
    lines = read_journal(folder, time.time(), pcfg.get("timezone"), a.days, a.book)
    if not lines:
        _out(f"The journal under {folder} has nothing for the last {a.days:g} day(s)"
             + (f" for book {a.book}" if a.book else "") + ".")
        return 0
    for line in lines:
        _out(line)
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m ctmc perps",
                                 description="BTC, ETH and SOL perpetuals paper desk. Paper only: no order is ever "
                                             "sent and no key is read.")
    ap.add_argument("--config", default="config.yaml", help="settings file (its perps: section); default config.yaml")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="command")

    def data_dir(p):
        p.add_argument("--data-dir", default=DATA, help="where the desk keeps its files (default data)")

    def config_too(p):          # --config also works after the command; given there, it wins
        p.add_argument("--config", default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    r = sub.add_parser("run", help="the 24/7 paper desk")
    data_dir(r)
    r.add_argument("--minutes", type=float, help="stop after this many minutes (a smoke run)")
    r.add_argument("--no-alerts", action="store_true", help="send no Telegram alerts")
    r.add_argument("--live", action="store_true", help=argparse.SUPPRESS)
    r.add_argument("--i-understand-the-risk", dest="ack", action="store_true", help=argparse.SUPPRESS)

    s = sub.add_parser("status", help="heartbeat, books, feeds; --probe asks every venue from this machine")
    data_dir(s)
    s.add_argument("--probe", action="store_true", help="ask every configured venue once (public endpoints)")
    s.add_argument("--timeout", type=float, default=PROBE_TIMEOUT_S, help="seconds per probe (default 15)")

    rp = sub.add_parser("report", help="each book's results from the store")
    data_dir(rp)
    rp.add_argument("--days", type=float, default=30.0)
    rp.add_argument("--start", help="only trades closed from this UTC time (YYYY-MM-DD or YYYY-MM-DDTHH:MM): one "
                                    "setup's live record")
    rp.add_argument("--end", help="... and before this one")

    d = sub.add_parser("download", help="Binance history for a backtest (data.binance.vision)")
    d.add_argument("--symbols", default="BTC,ETH,SOL")
    d.add_argument("--start", required=True, help="first day, YYYY-MM-DD (UTC)")
    d.add_argument("--end", required=True, help="the day after the last, YYYY-MM-DD (exclusive)")
    d.add_argument("--dest", required=True, help="download folder (keep it outside the repository)")
    d.add_argument("--warmup-days", type=int, help="default backtest.warmup_days")
    d.add_argument("--no-verify", action="store_true", help="skip the published checksums (not advised)")

    b = sub.add_parser("backtest", help="history through the live code (off the VM)")
    b.add_argument("--data", required=True, help="the folder perps download filled")
    b.add_argument("--start", required=True, help="YYYY-MM-DD or YYYY-MM-DDTHH:MM (UTC)")
    b.add_argument("--end", required=True, help="exclusive: the midnight after the last day")
    b.add_argument("--books", help="comma-separated books (default every configured book)")
    b.add_argument("--symbols", help="comma-separated symbols (default the configured ones)")
    b.add_argument("--out", help="report folder (default data/private/backtest-START-END)")
    b.add_argument("--check", action="store_true", help="assert the no-look-ahead rule at every decision")
    b.add_argument("--force", action="store_true", help="run below backtest.min_mem_gib, at nice 19")

    p = sub.add_parser("parity", help="replay what the desk stored and diff the journals")
    data_dir(p)
    p.add_argument("--days", type=float, default=7.0)

    c = sub.add_parser("compare", help="your exported trades beside the books (terminal only)")
    data_dir(c)
    c.add_argument("--mine", required=True, help="your CSV export (outside the repo, or under data/private/)")
    c.add_argument("--days", type=float, default=30.0)
    c.add_argument("--tz", default="UTC", help="time zone of times in the file that carry none (default UTC)")
    j = sub.add_parser("journal", help="the explained journal: why each paper entry, exit and skip happened")
    data_dir(j)
    j.add_argument("--days", type=float, default=1.0, help="days to show, today counting as one (default 1)")
    j.add_argument("--book", help="only this book's entries, exits and the skip lines that name it")
    for each in (r, s, rp, d, b, p, c, j):
        config_too(each)
    return ap


COMMANDS: dict[str, Callable[[Any, dict], int]] = {
    "run": cmd_run, "status": cmd_status, "report": cmd_report, "download": cmd_download,
    "backtest": cmd_backtest, "parity": cmd_parity, "compare": cmd_compare, "journal": cmd_journal,
}


def main(argv: Sequence[str] | None = None) -> int:
    a = build_parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    _load_dotenv()
    try:
        pcfg = load_pcfg(a.config)
    except (ValueError, OSError) as exc:
        _out(f"perps: config: {exc}")
        return 2
    try:
        return COMMANDS[a.cmd](a, pcfg)
    except _Refused as exc:
        _out(f"perps {a.cmd}: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
