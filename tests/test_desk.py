"""ctmc/desk.py: the owner's hourly desk report (docs/PERPS_SPEC.md 6.20, with 6.12, 6.13, 6.15, 6.17, 6.21, 7).

Every file lives under tmp_path and is written through the real APIs: PerpsStore for perps.sqlite,
NewsMonitor and PolymarketWatch (fed by httpx.MockTransport) for the intel file, and small sqlite files in
the meme runner's shapes. No network and no real sleeps: Telegram is an httpx.MockTransport and the
module's sleep is replaced by a recorder. The token mints are the public ones listed in
tests/fixtures/public_addresses.txt; the bot token and the chat id are placeholders.
"""
from __future__ import annotations

import asyncio
import copy
import dataclasses
import html
import inspect
import json
import logging
import math
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from ctmc import desk
from ctmc.desk import DeskReport, build, deliver, vm_stats
from ctmc.forward import init as jupiter_init
from ctmc.perps import charts
from ctmc.perps.config import PERPS_DEFAULTS
from ctmc.perps.models import TF_SECONDS, Bar, ClosedTrade, Decision, FeedStatus, Position, ShadowOutcome
from ctmc.perps.news import NewsMonitor
from ctmc.perps.polymarket import PolymarketWatch
from ctmc.perps.store import PerpsStore

M, H, D = 60, 3600, 86400


def utc(y, mo, d, h=0, mi=0, s=0) -> float:
    return datetime(y, mo, d, h, mi, s, tzinfo=timezone.utc).timestamp()


NOW = utc(2026, 12, 18, 17, 0)              # a Friday, 09:00 PST
WIF = "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm"
FARTCOIN = "9BB6NFEcjBCtnNLFko2FqVQBq8HHM13kCyYcdQbgpump"
WIN = "9QvRgJU4orfQacN2jWQ9jzU4nLHWuVqi8RT1udnepump"
TOKEN = "123456:PLACEHOLDER-bot-token"
OWNER = "424242"
ENV = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_OWNER_ID": OWNER, "TELEGRAM_CHAT_ID": OWNER}
VM = {"load": [0.21, 0.30, 0.25], "cpus": 2, "mem_total_mb": 987.0, "mem_used_mb": 612.0,
      "swap_total_mb": 0.0, "swap_used_mb": 0.0, "uptime_s": 12 * D + 4 * H,
      "disk_total_gb": 29.0, "disk_used_gb": 12.1, "disk_pct": 41.7}
ALLOWED_TAGS = {"b", "i", "pre", "code"}
TITLES = ("CTMC Desk · Paper", "Base", "Open", "Last hour", "Market")


# --- settings and text helpers -------------------------------------------------------------------

def settings(perps=None, **report) -> dict:
    """A loaded config.yaml in miniature: the meme leaders and a perps section."""
    section = {"report": {"chart": True, "meme_watchlist": {"WIF": WIF, "FARTCOIN": FARTCOIN, "WIN": WIN},
                          **report}}
    return {"leaders": {"WIF": WIF, "FARTCOIN": FARTCOIN}, "perps": section if perps is None else perps}


def joined(r: DeskReport) -> str:
    return "\n\n".join(r.parts)


def pre_lines(r: DeskReport) -> list[str]:
    out = []
    for part in r.parts:
        for body in re.findall(r"<pre>(.*?)</pre>", part, re.S):
            out += html.unescape(body).split("\n")
    return out


def section(plain: str, heading: str) -> str:
    """The lines under a heading up to the next blank line."""
    start = plain.index(heading)
    end = plain.find("\n\n", start)
    return plain[start:] if end < 0 else plain[start:end]


def tags_ok(fragment: str) -> bool:
    tags = re.findall(r"<(/?)([a-zA-Z][a-zA-Z0-9]*)[^>]*>", fragment)
    if {name for _, name in tags} - ALLOWED_TAGS:
        return False
    depth: list[str] = []
    for closing_tag, name in tags:
        if closing_tag:
            if not depth or depth.pop() != name:
                return False
        else:
            depth.append(name)
    return not depth


# --- the perps store ------------------------------------------------------------------------------

def make_pos(variant="base", symbol="SOL", side="long", opened_at=NOW - 2 * H, entry=187.42, qty=6.0,
             leverage=10.0, stop=184.90, stop_reason="stop_initial", liq=170.10, r_usd=15.0, **kw) -> Position:
    fields = dict(id=f"{variant}-{symbol}-{int(opened_at)}", variant=variant, symbol=symbol, side=side,
                  opened_at=float(opened_at), entry=entry, qty=qty, leverage=leverage, margin=entry * qty / leverage,
                  stop=stop, initial_stop=stop, liq_price=liq, r_usd=r_usd, r_dist=abs(entry - stop),
                  stop_reason=stop_reason, score=66.0, kind="breakout", trigger_id=f"{symbol}-{side}-{int(opened_at)}",
                  venue="hyperliquid", meta={"r_usd": r_usd})
    fields.update(kw)
    return Position(**fields)


PRICES = {"BTC": 94_000.0, "ETH": 3_500.0, "SOL": 187.0}


def make_trade(pid, variant="base", symbol="BTC", side="long", closed_at=NOW - 20 * M, net=18.0, r_usd=15.0,
               reason="stop_trail", held=2 * H + 10 * M, piece=1, partial=False, fees=1.2, funding=0.3,
               entry=None, exit_=None, qty=None) -> ClosedTrade:
    """Prices default to the symbol's usual level, so a preview chart of this data looks like a real one."""
    entry = PRICES.get(symbol, 100.0) if entry is None else entry
    if exit_ is None:
        exit_ = entry * (1.003 if (net >= 0) == (side == "long") else 0.997)
    qty = 5_640.0 / entry if qty is None else qty
    return ClosedTrade(id=pid, variant=variant, symbol=symbol, side=side, opened_at=float(closed_at - held),
                       closed_at=float(closed_at), entry=entry, exit=exit_, qty=qty, leverage=10.0,
                       margin=entry * qty / 10.0, gross=net + fees + funding, fees=fees, funding=funding, net=net,
                       r_multiple=net / r_usd, reason=reason, score=66.0, kind="breakout", partial=partial,
                       piece=piece, trigger_id=f"{symbol}-{side}-{pid}", meta={"r_usd": r_usd, "cost_usd": 2.0})


class Desk:
    """One data folder under tmp_path: perps.sqlite written through PerpsStore's own API."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.store = PerpsStore(root / "perps.sqlite")
        self.n = 0

    def open(self, **kw) -> Position:
        p = make_pos(**kw)
        self.store.open_position(p, {"id": f"{p.id}:open", "ts": p.opened_at, "variant": p.variant,
                                     "symbol": p.symbol, "side": p.side, "kind": "entry", "px": p.entry,
                                     "qty": p.qty, "fee": 0.5, "reason": ""})
        return p

    def close(self, **kw) -> ClosedTrade:
        self.n += 1
        pid = kw.pop("pid", f"T{self.n}")
        t = make_trade(pid, **kw)
        self.store.close_position(t, {"id": f"{pid}:{t.piece}:exit", "ts": t.closed_at, "variant": t.variant,
                                      "symbol": t.symbol, "side": t.side, "kind": "exit", "px": t.exit,
                                      "qty": t.qty, "fee": t.fees, "reason": t.reason})
        return t

    def health(self, **over) -> dict:
        h = health(**over)
        self.store.put("perps_health", h)
        return h

    def done(self) -> None:
        self.store.close()


def market(price, chg_1h, chg_24h, trends, funding, oi, buy, regime, liq, ready, skew) -> dict:
    return {"price": price, "chg_1h": chg_1h, "chg_24h": chg_24h, "trends": trends, "funding_8h": funding,
            "oi_chg_1h": oi, "buy_ratio_1h": buy, "volume_z": 0.8, "regime": regime, "liq_1h": liq,
            "readiness": ready, "skew_s": skew}


def health(**over) -> dict:
    """perps_health as the engine writes it (6.21), fresh at NOW."""
    h = {"ts": NOW - 4, "version": "abc1234", "started_at": NOW - 5 * H, "paper": True, "disabled": False,
         "venue": "hyperliquid",
         "books": {"base": {"equity": 1012.4, "open": 1, "open_risk": 16.23, "day_net": 3.0, "paused": "",
                            "trades": 3}},
         "market": {
             "BTC": market(94_210.4, 0.004, -0.012, {"4h": 1, "1h": 1, "15m": 0, "5m": -1, "1m": None}, 0.0001,
                           0.012, 0.54, "trend", {"long_usd": 1_250_000, "short_usd": 310_000}, [], 0.2),
             "ETH": market(3_512.4, -0.003, 0.021, {"4h": 1, "1h": 0, "15m": 1, "5m": 1, "1m": 1}, -0.00005,
                           -0.004, 0.47, "range", {"long_usd": 90_000, "short_usd": 40_000}, [], 0.1),
             "SOL": market(189.1, 0.012, 0.054, {"4h": None, "1h": 1, "15m": 1, "5m": 1, "1m": 0}, 0.00012,
                           0.031, 0.61, "trend", None, ["1w"], 0.3)},
         "intel": {"next_event": {"title": "Core PCE Price Index m/m", "ts": NOW + 2 * D + 30 * M, "kind": "PCE",
                                  "source": "forexfactory"},
                   "headline": {"title": "ETH upgrade date set", "first_seen": NOW - 30 * M, "assets": ["ETH"]},
                   "polymarket": [{"question": "Fed rate cut in January?", "price": 0.41, "d24h": -0.03}]},
         "feeds": [{"source": "hyperliquid", "kind": "trades", "symbol": "BTC", "ok": True, "age_s": 2, "detail": ""},
                   {"source": "hyperliquid", "kind": "ctx", "ok": True, "age_s": 5, "detail": ""},
                   {"source": "binance", "kind": "liquidations", "ok": False, "age_s": 900,
                    "detail": "blocked in this region (HTTP 451)"}],
         "errors_1h": 0, "loop_lag_ms": 12, "decisions_1h": 12, "cpu_pct_1h": 3.1, "rss_mb": 142.0,
         "best_skip_1h": {"symbol": "ETH", "side": "short", "score": 61, "reason": "chasing the move"},
         "parity": {"ts": NOW - D, "agreement": 0.95}}
    h.update(over)
    return h


# --- the meme runner's files ----------------------------------------------------------------------

def paper_db(root: Path, now: float, *, age=5.0, paper=True, cash=412.3, open_=2, queue=1) -> None:
    with closing(sqlite3.connect(root / "paper.sqlite")) as db:
        db.executescript("""
            CREATE TABLE kv(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE fills(status TEXT, side TEXT, ts REAL);
            CREATE TABLE positions(status TEXT, pnl_usd REAL, fees_usd REAL, closed_at REAL);
            CREATE TABLE archived_positions(pnl_usd REAL, fees_usd REAL, closed_at REAL);""")
        snap = {"ts": now - age, "paper": paper, "x": False, "smart_wallets": False,
                "leaders_age_s": {"WIF": 3, "FARTCOIN": None}, "queue": queue, "guard": False, "open": open_,
                "cash": cash, "halt": False}
        db.execute("INSERT INTO kv VALUES ('paper_health', ?)", (json.dumps(snap),))
        db.executemany("INSERT INTO fills VALUES (?, ?, ?)",
                       [("confirmed", "buy", now - 600), ("confirmed", "sell", now - 7200), ("pending", "buy", now - 300)])
        db.execute("INSERT INTO positions VALUES ('closed', 3.2, 0.4, ?)", (now - 900,))
        db.execute("INSERT INTO positions VALUES ('open', NULL, NULL, NULL)")
        db.execute("INSERT INTO archived_positions VALUES (-1.0, 0.1, ?)", (now - 7200,))
        db.commit()


def candidates_db(root: Path, now: float) -> None:
    rows = [(now - 100, "trend", "MINT_1", "AAA", "skip", "market.momentum", ""),
            (now - 200, "trend", "MINT_2", "BBB", "skip", "market.momentum", ""),
            (now - 300, "trend", "MINT_3", "CCC", "skip", "market.price", ""),
            (now - 400, "trend", "MINT_4", "DDD", "skip", "market.price", ""),
            (now - 500, "trend", "MINT_5", "EEE", "skip", "jupiter.audit", "missing fresh quote"),
            (now - 600, "trend", "MINT_6", "FFF", "skip", "clusters.linked", "funding history incomplete"),
            (now - 700, "trend", "MINT_7", "GGG", "buy", "", ""),
            (now - 180, "established", WIF, "WIF", "skip", "market.momentum", ""),
            (now - 2 * H, "trend", "MINT_8", "HHH", "skip", "universe.liquidity", "")]
    with closing(sqlite3.connect(root / "paper-candidates.sqlite")) as db:
        db.execute("CREATE TABLE candidates (ts, lane, mint, symbol, decision, gate, reason)")
        db.executemany("INSERT INTO candidates VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
        db.commit()


def jupiter_db(root: Path, now: float, *, complete: bool) -> None:
    with closing(sqlite3.connect(root / "jupiter-study.sqlite")) as db:
        jupiter_init(db)
        db.execute("INSERT INTO observations VALUES ('MINT_J', 'JUP', ?, 1e6, 1e5, 1, 70, 'enter', 'trending')",
                   (now - 2 * D,))
        db.execute("INSERT INTO entries VALUES ('MINT_J', ?, '1', 1.0, 0.1, 40.0)", (now - 2 * D,))
        for h in ((300, 3600, 86400) if complete else (300, 3600)):
            db.execute("INSERT INTO results VALUES ('MINT_J', ?, ?, 41.0, 0.12, 0.01, 'quote')", (h, now - 2 * D + h))
        db.execute("INSERT INTO runs VALUES (?, 'ok')", (now - 30,))
        db.commit()


MOVERS = [{"symbol": "WIF", "mint": WIF, "price": 2.104, "h1": 0.4, "h24": -3.1, "liquidity_usd": 9e6, "url": ""},
          {"symbol": "FARTCOIN", "mint": FARTCOIN, "price": 1.2345, "h1": 10.4, "h24": 18.0, "liquidity_usd": 5e6,
           "url": ""},
          {"symbol": "WIN", "mint": WIN, "price": None, "h1": None, "h24": None, "liquidity_usd": None, "url": None}]


def rich(root: Path, **health_over) -> Desk:
    """The usual hour: a few base and loose trades, one open position each, bars, a journal and the meme files."""
    d = Desk(root)
    d.open()                                                                  # base SOL long 10x, initial stop
    d.open(variant="loose", symbol="BTC", side="short", entry=94_500.0, qty=0.05, leverage=20.0, stop=95_100.0,
           liq=98_900.0, r_usd=30.0)
    d.close(symbol="BTC", side="long", net=18.0, reason="stop_trail", closed_at=NOW - 20 * M, held=2 * H + 10 * M)
    d.close(symbol="ETH", side="short", net=-15.0, reason="stop_initial", closed_at=NOW - 3 * H, held=45 * M)
    d.close(symbol="SOL", side="long", net=-60.0, reason="liquidation", closed_at=NOW - 2 * D, held=4 * H)
    d.close(variant="loose", symbol="ETH", net=9.0, reason="take_profit", closed_at=NOW - 5 * H)
    d.close(variant="loose", symbol="BTC", side="short", net=-30.0, reason="stop_initial", closed_at=NOW - 26 * H,
            r_usd=30.0)
    for i in range(40):
        ts = NOW - 10 * D + i * 6 * H
        d.store.record_equity(ts, "base", 1000.0 + i, i, 0.0, 1)
        d.store.record_equity(ts, "loose", 1000.0 - i, -i, 0.0, 1)
    for sym, px in (("BTC", 94_000.0), ("ETH", 3_500.0), ("SOL", 187.0)):
        d.store.save_bars(sym, "15m", [Bar(t=int(NOW - k * 900), o=px, h=px * 1.002, l=px * 0.998, c=px * 1.001,
                                           v=10.0, src="hyperliquid") for k in range(400, 0, -1)])
    for dec in (Decision(ts=NOW - 10 * M, symbol="SOL", variant="base", action="skip", side="long", kind="breakout",
                         score=68.0, code="funding", reason="funding crowded", trigger_id="SOL-long-a"),
                Decision(ts=NOW - 5 * M, symbol="BTC", variant="base", action="skip", side="long", kind="breakout",
                         score=90.0, code="used", reason="already used", trigger_id="BTC-long-b"),
                Decision(ts=NOW - 2 * H, symbol="ETH", variant="base", action="skip", side="short", kind="pullback",
                         score=95.0, code="chase", reason="too far from the level", trigger_id="ETH-short-c"),
                Decision(ts=NOW - 20 * M, symbol="ETH", variant="base", action="enter", side="long", kind="reclaim",
                         score=99.0, trigger_id="ETH-long-d"),
                Decision(ts=NOW - 15 * M, symbol="SOL", variant="loose", action="skip", side="long", kind="breakout",
                         score=80.0, code="max_open", reason="three positions open", trigger_id="SOL-long-e")):
        d.store.record_decision(dec)
    for i in range(5):
        d.store.record_shadow(shadow(f"S{i}", -1.0, ["funding"], NOW - (i + 1) * H))
    d.store.put("perps_starts", [NOW - 5 * H, NOW - 30 * H])
    d.store.set_feed_status(FeedStatus("hyperliquid", "trades", True, NOW - 3, ""))
    d.health(**health_over)
    d.done()
    paper_db(root, NOW)
    candidates_db(root, NOW)
    jupiter_db(root, NOW, complete=False)
    (root / "perps-parity.json").write_text(json.dumps({"ts": NOW - 20 * H, "agreement": 0.982}), encoding="utf-8")
    return d


def shadow(tid: str, net_r: float, blockers: list[str], ts: float) -> ShadowOutcome:
    return ShadowOutcome(trigger_id=tid, symbol="BTC", side="long", kind="breakout", ts=ts, score=65.0,
                         opened_at=ts, closed_at=ts + H, entry=94_000.0, exit=94_100.0, net_r=net_r,
                         reason="stop_initial", blockers=list(blockers), verdicts={"base": "" if not blockers else "x"})


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    """No real chart unless a test asks for one (drawing is slow), no real sleeps, a fixed version."""
    calls = []

    def fake_chart(bars, trades, positions, profit, now, tz, title, *, hours=None, profit_days=7.0):
        calls.append(SimpleNamespace(bars=bars, trades=list(trades), positions=list(positions), profit=profit,
                                     now=now, tz=tz, title=title, hours=hours, profit_days=profit_days))
        return b"\x89PNG stub"

    monkeypatch.setattr(desk, "desk_chart", fake_chart)
    monkeypatch.setattr(desk, "_sleep", lambda seconds: None)
    monkeypatch.setenv("CTMC_VERSION", "test-sha")
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    return calls


@pytest.fixture
def report_(tmp_path) -> DeskReport:
    rich(tmp_path)
    return build(tmp_path, NOW, settings(), movers=MOVERS, vm=VM)


def detail(root: Path, now: float = NOW, cfg: dict | None = None, movers=MOVERS, vm=VM) -> str:
    """The older long blocks, still built for tests of books, exits, memes and health.
    The hourly Telegram text from build() is the short form."""
    ctx = desk._context(Path(root), now, settings() if cfg is None else cfg, movers, vm)
    try:
        parts = []
        for title, name, fn_name in desk._PARTS:
            parts.append("\n\n".join(desk._part(title, name, fn_name, ctx)))
        return "\n\n".join(desk._plain(p) for p in parts)
    finally:
        for key in ("news", "poly"):
            monitor = ctx.cache.get(key)
            if monitor is not None:
                monitor.close()
        if ctx.store is not None:
            ctx.store.close()


# --- the contract ---------------------------------------------------------------------------------

def test_public_names_have_the_spec_signatures():
    assert [f for f in DeskReport.__dataclass_fields__] == ["parts", "caption", "chart", "plain", "healthy",
                                                            "perps_healthy", "complete"]
    sig = inspect.signature(build)
    assert list(sig.parameters) == ["root", "now", "cfg", "movers", "vm"]
    assert sig.parameters["movers"].kind is inspect.Parameter.KEYWORD_ONLY and sig.parameters["movers"].default is None
    assert sig.parameters["vm"].kind is inspect.Parameter.KEYWORD_ONLY and sig.parameters["vm"].default is None
    sig = inspect.signature(deliver)
    assert list(sig.parameters) == ["report", "client", "env"]
    assert sig.parameters["env"].default is desk.os.environ
    assert list(inspect.signature(vm_stats).parameters) == ["root"]


def test_the_report_runs_header_book_open_closes_and_market_in_order(report_):
    r = report_
    plain = r.plain
    positions = [plain.index(t) for t in TITLES]
    assert positions == sorted(positions)
    assert r.parts[0].startswith("<b>CTMC Desk · Paper</b>")
    assert "Fri Dec 18 · 09:00 PST" in r.parts[0]
    assert "No real orders" in r.parts[-1]
    assert r.chart == b"\x89PNG stub"
    assert r.healthy is True and r.perps_healthy is True and r.complete is False


def test_parts_caption_and_tables_respect_the_phone_limits(report_):
    r = report_
    assert r.parts and all(len(p) <= 4000 for p in r.parts)
    assert len(r.caption) <= 1000 and "CTMC Desk · Paper" in r.caption
    assert all(tags_ok(p) for p in r.parts) and tags_ok(r.caption)
    assert "🐸 Memes" not in r.plain and "🩺 Health" not in r.plain
    assert len(r.parts) <= 2
    assert "\n\n" in r.parts[0]                                   # blocks are spaced out


def test_plain_is_the_tag_free_preview(report_):
    r = report_
    assert not re.search(r"</?(b|i|pre|code)>", r.plain)
    assert "&amp;" not in r.plain and "&lt;" not in r.plain
    for title in TITLES:
        assert title in r.plain


# --- perps ----------------------------------------------------------------------------------------

def test_books_table_puts_r_first_and_says_too_early_to_tell(tmp_path, quiet):
    rich(tmp_path)
    plain = detail(tmp_path)
    r = SimpleNamespace(plain=plain, parts=[plain])
    lines = [line for line in plain.splitlines() if line[:1].isalnum() or line.startswith(" ")]
    header = next(line for line in lines if "Avg R" in line)
    assert header.index("Pos") < header.index("Avg R") < header.index("Net")
    assert any(re.fullmatch(r"base\s+3\s+-1\.3R\s+-\$57", line) for line in lines)
    assert any(re.fullmatch(r"loose\s+2\s+-0\.2R\s+-\$21", line) for line in lines)
    assert "Too early to tell" in r.plain
    assert "Best book" not in r.plain


@pytest.mark.parametrize("n, losses, judged", [(100, 30, True), (99, 30, False), (100, 29, False), (130, 40, True)])
def test_best_book_line_appears_only_past_the_section_7_thresholds(tmp_path, n, losses, judged):
    d = Desk(tmp_path)
    for i in range(n):
        d.close(symbol="BTC", net=-15.0 if i < losses else 15.0, reason="stop_initial" if i < losses else "stop_trail",
                closed_at=NOW - (i + 1) * 3 * H, held=H)
    d.close(variant="loose", net=5.0, closed_at=NOW - 2 * H)
    d.health()
    d.done()
    plain = detail(tmp_path)
    if judged:
        line = next(line for line in plain.splitlines() if line.startswith("Best book"))
        assert "base" in line and "95%" in line and f"{(n - 2 * losses) / n:+.1f}R" in line
        assert f"Too early to tell: base" not in plain
    else:
        assert "Best book" not in plain
        assert "Too early to tell" in plain
        assert f"{n} of 100 positions" in plain and f"{losses} of 30 losses" in plain


def test_the_95_percent_interval_sits_under_the_book_row(tmp_path):
    d = Desk(tmp_path)
    for i in range(24):
        d.close(net=-15.0 if i % 3 == 0 else 15.0, closed_at=NOW - (i + 1) * 5 * H, held=H)
    d.done()
    lines = detail(tmp_path).splitlines()
    row = next(i for i, line in enumerate(lines) if line.startswith("base"))
    assert re.fullmatch(r"\s+95% [+-]?\d+\.\dR to [+-]?\d+\.\dR", lines[row + 1])


def test_base_book_equity_pnl_costs_and_open_risk(tmp_path, quiet):
    rich(tmp_path)
    block = section(detail(tmp_path), "Base book")
    assert "Equity $1,012.40 · realized -$57.00" in block
    assert "Today +$3.00 · 7 days -$57.00" in block
    assert "Fees $3.60 · funding paid $0.90 (7 days)" in block
    assert "Open risk $16.23 · 1 open" in block
    assert "⏸" not in block


@pytest.mark.parametrize("day", [(2025, 3, 9), (2025, 11, 2), (2026, 3, 8), (2026, 11, 1)])
def test_today_starts_at_pacific_midnight_on_dst_days(tmp_path, day):
    y, mo, dd = day
    zone = desk.ZoneInfo("America/Los_Angeles")
    midnight = datetime(y, mo, dd, tzinfo=zone).timestamp()
    now = utc(y, mo, dd, 20, 0)
    d = Desk(tmp_path)
    d.close(net=10.0, closed_at=midnight + 30 * M, held=H)                 # 00:30 local: today
    d.close(net=-7.0, closed_at=midnight - 30 * M, held=H)                 # 23:30 the day before
    d.done()
    plain = detail(tmp_path, now)
    assert "Today +$10.00 · 7 days +$3.00" in plain
    r = build(tmp_path, now, settings(), vm=VM)
    local = datetime.fromtimestamp(now, zone)
    assert f"{local:%a %b} {local.day} · {local:%H:%M %Z}" in r.parts[0]
    assert "today +$10.00" in r.plain


def test_the_risk_gate_line_shows_a_losing_streak_pause(tmp_path):
    d = Desk(tmp_path)
    d.open()
    for k, minutes in enumerate((50, 40, 30)):
        d.close(symbol="ETH", net=-15.0, reason="stop_initial", closed_at=NOW - minutes * M, held=20 * M)
    d.health()
    d.done()
    plain = detail(tmp_path)
    assert "⏸ paused after 3 losses in a row until 10:30 PST" in plain
    assert "⏸ paused after 3 losses" in build(tmp_path, NOW, settings(), vm=VM).plain


def test_the_risk_gate_line_shows_the_daily_loss_limit(tmp_path):
    d = Desk(tmp_path)
    d.open()                                                                # $16.23 at risk
    d.close(symbol="ETH", net=-15.0, reason="stop_initial", closed_at=NOW - 60 * M, held=20 * M)
    d.close(symbol="BTC", net=-15.0, reason="stop_initial", closed_at=NOW - 30 * M, held=20 * M)
    d.health()
    d.done()
    plain = detail(tmp_path)
    assert "⏸ daily loss limit: -$30.00 realized, $16.23 at risk of $45" in plain
    assert "daily loss limit" in build(tmp_path, NOW, settings(), vm=VM).plain


def test_open_positions_show_side_leverage_entry_mark_upnl_stop_kind_and_liquidation(tmp_path):
    d = Desk(tmp_path)
    d.open(stop=188.0, stop_reason="stop_trail")
    d.open(variant="loose", symbol="BTC", side="short", entry=94_500.0, qty=0.05, leverage=20.0, stop=95_100.0,
           liq=98_900.0, r_usd=30.0)
    d.health()
    d.done()
    plain = detail(tmp_path)
    block = section(plain, "Open positions")
    assert "🟢 SOL long 10x · open 2h00m · since 07:00" in block
    assert "Entry 187.42 · mark 189.10" in block
    assert "uPnL +$10.08 · +0.7R" in block
    assert "Stop 188.00 trailing · liq 170.10" in block
    assert "Other books: 1 open (loose 1)" in block
    short = build(tmp_path, NOW, settings(), vm=VM).plain
    assert "SOL long 10x" in short and "stop 188.00" in short and "liq 170.10" in short


@pytest.mark.parametrize("opened_at, text", [(NOW - 35 * M, "open 35m · since 08:25"),
                                             (NOW - 2 * D - 4 * H - 5 * M, "open 52h05m · since Wed 04:55"),
                                             (NOW - 3 * D - 4 * H - 5 * M, "open 3d 4h · since Tue 04:55"),
                                             (NOW - 8 * D, "open 8d 0h · since Thu Dec 10 09:00"),
                                             (NOW + 5 * M, "open n/a")])
def test_open_positions_say_how_long_they_have_been_open_like_the_alerts(tmp_path, opened_at, text):
    """The 2h10m style of the trade alerts, and the one date style of the report (Thu Dec 10)."""
    d = Desk(tmp_path)
    d.open(opened_at=opened_at)
    d.health()
    d.done()
    block = section(detail(tmp_path), "Open positions")
    assert block.splitlines()[1] == f"🟢 SOL long 10x · {text}"


# --- other books in the hourly text ---------------------------------------------------------------

def also(*books: str) -> dict:
    """The usual settings with more books in alerts.trade_books: the books whose trades are sent as they happen."""
    cfg = settings()
    cfg["perps"]["alerts"] = {"trade_books": ["base", *books]}
    return cfg


def swing_books(equity=1085.0) -> dict:
    books = dict(health()["books"])
    books["swing"] = {"equity": equity, "open": 2, "open_risk": 26.0, "day_net": 0.0, "paused": "", "trades": 1}
    return books


def test_the_hourly_text_follows_the_long_hold_books_open_trades(tmp_path):
    d = Desk(tmp_path)
    d.open()                                                                  # base: SOL long 10x
    d.open(variant="swing", symbol="SOL", opened_at=NOW - 5 * D - 3 * H, entry=150.0, qty=2.0, leverage=3.0,
           stop=132.10, liq=101.0, r_usd=20.0, kind="swing")
    d.open(variant="swing", symbol="ETH", side="short", opened_at=NOW - 9 * H - 10 * M, entry=3_600.0, qty=0.05,
           leverage=1.5, stop=3_720.0, liq=5_900.0, r_usd=6.0, kind="swing")
    d.close(variant="swing", symbol="BTC", net=12.4, r_usd=20.0, closed_at=NOW - 3 * D, held=11 * D)
    d.health(books=swing_books())
    d.done()
    short = build(tmp_path, NOW, also("swing"), vm=VM).plain
    assert section(short, "Long holds").splitlines() == [
        "Long holds · equity $1,085.00 · 2 open · closed so far +$12.40",
        "🟢 SOL long 3x · +$78.20 · open 5d 3h · stop 132.10",       # (189.10 - 150.00) x 2
        "🔴 ETH short 1.5x · +$4.38 · open 9h10m · stop 3,720.00"]    # (3,600.00 - 3,512.40) x 0.05
    # the base blocks are still base only, and the new block sits between them and the market
    assert section(short, "Open\n").splitlines()[1:] == ["🟢 SOL long 10x · +$10.08 · stop 184.90 · liq 170.10"]
    assert short.index("Last hour") < short.index("Long holds") < short.index("Market")


def test_a_long_hold_book_with_nothing_open_says_so_in_one_line(tmp_path):
    d = Desk(tmp_path)
    d.open()
    d.health(books=swing_books(equity=1000.0))
    d.done()
    short = build(tmp_path, NOW, also("swing"), vm=VM).plain
    assert section(short, "Long holds") == "Long holds · equity $1,000.00 · none open · closed so far $0.00"


def test_the_hourly_text_has_a_block_only_for_books_whose_trades_are_sent(tmp_path):
    d = Desk(tmp_path)
    d.open()
    d.open(variant="swing", symbol="ETH", entry=3_600.0, qty=0.05, leverage=2.0, stop=3_300.0, liq=1_900.0,
           r_usd=15.0, kind="swing")
    d.health(books=swing_books())
    d.done()
    assert "Long holds" not in build(tmp_path, NOW, settings(), vm=VM).plain          # alerts.trade_books: [base]
    off = also("swing")
    off["perps"]["variants"] = {"swing": False}                                       # the book is switched off
    assert "Perps unavailable" in build(tmp_path, NOW, off, vm=VM).plain              # ... and still listed: refused


def test_the_1h_long_hold_book_has_its_own_block_after_the_4h_one(tmp_path):
    d = Desk(tmp_path)
    d.open()
    d.open(variant="swing", symbol="SOL", opened_at=NOW - 5 * D - 3 * H, entry=150.0, qty=2.0, leverage=3.0,
           stop=132.10, liq=101.0, r_usd=20.0, kind="swing")
    d.open(variant="swing1h", symbol="ETH", opened_at=NOW - 26 * H, entry=3_400.0, qty=0.1, leverage=4.0,
           stop=3_290.0, liq=2_600.0, r_usd=12.0, kind="swing1h")
    d.close(variant="swing1h", symbol="BTC", net=-8.5, r_usd=14.0, closed_at=NOW - 2 * D, held=30 * H)
    books = swing_books()
    books["swing1h"] = {"equity": 1002.74, "open": 1, "open_risk": 12.0, "day_net": 0.0, "paused": "", "trades": 1}
    d.health(books=books)
    d.done()
    short = build(tmp_path, NOW, also("swing", "swing1h"), vm=VM).plain
    assert section(short, "Long holds 1h").splitlines() == [
        "Long holds 1h · equity $1,002.74 · 1 open · closed so far -$8.50",
        "🟢 ETH long 4x · +$11.24 · open 26h00m · stop 3,290.00"]     # (3,512.40 - 3,400.00) x 0.1
    assert section(short, "Long holds ·").splitlines()[0] == "Long holds · equity $1,085.00 · 1 open · closed so far $0.00"
    assert short.index("Last hour") < short.index("Long holds ·") < short.index("Long holds 1h") < short.index("Market")


def test_any_other_sent_book_gets_the_same_block_under_its_own_name(tmp_path):
    rich(tmp_path)                                            # loose: a BTC short open, +$9.00 and -$30.00 closed
    short = build(tmp_path, NOW, also("loose"), vm=VM).plain
    assert section(short, "Loose ·").splitlines() == [
        "Loose · equity n/a · 1 open · closed so far -$21.00",               # the heartbeat names only base here
        "🔴 BTC short 20x · +$14.48 · open 2h00m · stop 95,100"]             # (94,500 - 94,210.4) x 0.05


def test_a_sent_books_paper_refills_are_listed_and_never_called_profit(tmp_path):
    d = Desk(tmp_path)
    for k in range(8):
        d.close(variant="swing", symbol="ETH", net=-20.0, r_usd=20.0, reason="stop_initial",
                closed_at=NOW - (8 - k) * D, held=D)
    d.health(books=swing_books(equity=1840.0))
    d.done()
    cfg = also("swing")
    cfg["perps"]["risk"] = {"refill_below_usd": 850.0, "refill_usd": 1000.0}
    block = section(build(tmp_path, NOW, cfg, vm=VM).plain, "Long holds")
    assert block.splitlines() == ["Long holds · equity $1,840.00 · none open · closed so far -$160.00",
                                  "Paper refills so far: $1,000.00 (not profit)"]


# --- the running setup ----------------------------------------------------------------------------

SINCE = utc(2026, 12, 16, 18, 45)           # Wed Dec 16, 10:45 PST


def long_holds_only(**report) -> dict:
    """Setup 07 in miniature: the short-term books open nothing new, both long-hold books are in the report."""
    cfg = also("swing", "swing1h")
    cfg["perps"].update(setup="07 · Long holds only", open_books=["swing", "swing1h"])
    cfg["perps"]["report"].update(report)
    return cfg


def setup_beat(since=SINCE, **over) -> dict:
    books = swing_books()                                                    # swing: $1,085.00
    books["swing1h"] = {"equity": 975.0, "open": 1, "open_risk": 12.0, "day_net": 0.0, "paused": "", "trades": 1}
    return {"books": books, "setup": "07 · Long holds only", "setup_since": since, "version": "abc1234def567", **over}


def sampled(d: Desk) -> None:
    """Both long-hold books since Wednesday: swing had a sample before the setup started, swing1h is new."""
    for ts, equity in ((SINCE - 300, 990.0), (SINCE + 6 * H, 1000.0), (utc(2026, 12, 18, 7, 50), 1030.0)):
        d.store.record_equity(ts, "swing", equity, 0.0, 0.0, 1)              # Wed +10, Thu +30, today +55
    for ts, equity in ((SINCE + 300, 998.0), (SINCE + 6 * H, 985.0), (utc(2026, 12, 18, 7, 50), 980.0)):
        d.store.record_equity(ts, "swing1h", equity, 0.0, 0.0, 1)            # Wed -15, Thu -5, today -5


def blocks(r: DeskReport) -> list[list[str]]:
    return [block.splitlines() for block in r.plain.split("\n\n")]


def test_the_report_names_the_running_setup_its_start_and_what_it_has_made(tmp_path):
    """The owner could not tell which version ran, nor how many of its days were up: the first block says both."""
    d = Desk(tmp_path)
    sampled(d)
    d.close(net=-400.0, closed_at=SINCE + H)                                 # base is off: not this setup's result
    d.health(**setup_beat())
    d.done()
    assert blocks(build(tmp_path, NOW, long_holds_only(), vm=VM))[1] == [
        "Setup 07 · Long holds only",
        "Since Wed Dec 16 10:45 PST · version abc1234",
        "So far +$70.00 · today +$50.00 · 1 of 2 days up"]                   # Wed -5, Thu +25, today +50


def test_paper_money_added_since_the_setup_started_is_not_what_it_made(tmp_path):
    d = Desk(tmp_path)
    sampled(d)
    d.close(variant="swing", net=-160.0, closed_at=NOW - H, held=D)          # under $850: $1,000 added
    beat = setup_beat()
    beat["books"]["swing"]["equity"] = 1870.0
    d.health(**beat)
    d.done()
    cfg = long_holds_only()
    cfg["perps"]["risk"] = {"refill_below_usd": 850.0, "refill_usd": 1000.0}
    assert blocks(build(tmp_path, NOW, cfg, vm=VM))[1][2] == "So far -$145.00 · today -$165.00 · 1 of 2 days up"


def test_a_setup_that_started_today_has_one_figure(tmp_path):
    d = Desk(tmp_path)
    d.store.record_equity(NOW - 2 * H + 300, "swing", 999.0, 0.0, 0.0, 1)
    d.health(**setup_beat(since=NOW - 2 * H))
    d.done()
    assert blocks(build(tmp_path, NOW, long_holds_only(), vm=VM))[1][1:] == [
        "Since Fri Dec 18 07:00 PST · version abc1234", "So far +$60.00"]    # 1,085 + 975 against 2 x 1,000


def test_with_the_short_term_book_on_the_figure_says_that_it_covers_all_books(tmp_path):
    d = Desk(tmp_path)
    sampled(d)
    d.store.record_equity(SINCE - 60, "base", 1000.0, 0.0, 0.0, 0)           # base: 1,012.40 now
    d.health(**setup_beat())
    d.done()
    cfg = long_holds_only()
    cfg["perps"]["open_books"] = None
    got = blocks(build(tmp_path, NOW, cfg, vm=VM))
    assert got[1][2] == "All books so far +$82.40 · today +$62.40 · 1 of 2 days up"
    assert [b[0].split(" · ")[0] for b in got[2:7]] == ["Base", "Open", "Last hour", "Long holds", "Long holds 1h"]


def test_an_engine_that_names_no_setup_is_known_by_its_version(report_):
    assert blocks(report_)[1] == ["Version abc1234"]


def test_without_a_heartbeat_there_is_no_setup_to_name(tmp_path):
    Desk(tmp_path).done()
    assert [b[0].split(" · ")[0] for b in blocks(build(tmp_path, NOW, long_holds_only(), vm=VM))][:3] == [
        "CTMC Desk", "Long holds", "Long holds 1h"]


def test_with_the_short_term_book_off_the_long_holds_come_first(tmp_path):
    d = Desk(tmp_path)
    d.open(variant="swing1h", symbol="ETH", opened_at=NOW - 26 * H, entry=3_400.0, qty=0.1, leverage=4.0,
           stop=3_290.0, liq=2_600.0, r_usd=12.0, kind="swing1h")
    d.health(**setup_beat())
    d.done()
    got = blocks(build(tmp_path, NOW, long_holds_only(), vm=VM))
    assert [b[0].split(" · ")[0] for b in got] == [
        "CTMC Desk", "Setup 07", "Long holds", "Long holds 1h", "Short-term trades", "Market", "No real orders"]
    assert got[4] == ["Short-term trades · off, no new ones"]
    assert got[3][1] == "🟢 ETH long 4x · +$11.24 · open 26h00m · stop 3,290.00"


def test_short_term_trades_still_open_are_followed_until_they_close(tmp_path):
    d = Desk(tmp_path)
    d.open()                                                                 # base SOL long 10x, from before the switch
    d.close(symbol="BTC", net=18.0, closed_at=NOW - 20 * M)
    d.health(**setup_beat())
    d.done()
    got = blocks(build(tmp_path, NOW, long_holds_only(), vm=VM))
    assert got[4:6] == [["Short-term trades · off, no new ones",
                         "🟢 SOL long 10x · +$10.08 · stop 184.90 · liq 170.10"],
                        ["Last hour", "BTC long +$18.00 · +1.2R · trailing"]]


def test_a_book_that_is_switched_off_says_so_in_its_block(tmp_path):
    d = Desk(tmp_path)
    d.health(**setup_beat())
    d.done()
    cfg = long_holds_only()
    cfg["perps"]["open_books"] = []                                          # the whole desk is paused
    got = blocks(build(tmp_path, NOW, cfg, vm=VM))
    assert got[2] == ["Long holds · off, no new ones · equity $1,085.00 · none open · closed so far $0.00"]
    assert len(got[1]) == 2                                                  # no book trades: nothing to add up


def test_the_picture_and_its_caption_follow_the_long_holds_when_the_short_term_book_is_off(tmp_path, quiet):
    d = Desk(tmp_path)
    sampled(d)
    d.open()                                                                 # base: not in the picture
    d.open(variant="swing", symbol="ETH", opened_at=NOW - 5 * D, entry=3_300.0, qty=0.1, leverage=2.0, stop=3_000.0,
           liq=1_700.0, r_usd=20.0, kind="swing")
    d.open(variant="swing1h", symbol="WIF", opened_at=NOW - 26 * H, entry=2.0, qty=100.0, leverage=2.0, stop=1.7,
           liq=1.1, r_usd=20.0, kind="swing1h")
    d.close(symbol="BTC", net=-9.0)
    d.close(variant="swing1h", symbol="DOGE", net=12.0, closed_at=NOW - D, held=D)
    d.store.record_equity(NOW - H, "base", 671.0, 0.0, 0.0, 1)
    d.health(**setup_beat())
    d.done()
    r = build(tmp_path, NOW, long_holds_only(chart_tf="1h", chart_hours=168), vm=VM)
    call = quiet[0]
    assert list(call.bars)[:3] == ["WIF", "ETH", "BTC"]                      # held coins first, the newest trade first
    assert {t.variant for t in call.trades} == {"swing1h"} and len(call.trades) == 1
    assert {p.variant for p in call.positions} == {"swing", "swing1h"}
    assert call.hours == 168
    assert call.profit == {                                                  # named as in the text, from $1,000 each
        "Long holds": [(SINCE - 300, -10.0), (SINCE + 6 * H, 0.0), (utc(2026, 12, 18, 7, 50), 30.0), (NOW, 85.0)],
        "Long holds 1h": [(SINCE + 300, -2.0), (SINCE + 6 * H, -15.0), (utc(2026, 12, 18, 7, 50), -20.0),
                          (NOW, -25.0)]}
    caption = desk._plain(r.caption).splitlines()
    assert caption[2:] == ["Setup 07 · Long holds only · so far +$70.00 · today +$50.00 · 1 of 2 days up",
                           "1h candles, last 7 days · long-hold entries and exits · 7-day profit by book"]


def test_the_picture_and_its_caption_cover_every_reported_account(tmp_path, quiet):
    """The bottom panel used to draw all 17 books at once, most of them never named anywhere else."""
    d = flow_desk(tmp_path)                                                  # $2,577.40 last night, $2,612.40 now
    sampled(d)
    d.store.record_equity(NOW - 8 * D, "base", 940.0, 0.0, 0.0, 0)           # the last one before these seven days
    d.store.record_equity(NOW - 6 * D, "base", 935.0, 0.0, 0.0, 0)
    d.store.record_equity(NOW - H, "loose", 500.0, 0.0, 0.0, 0)
    d.health(**setup_beat(flow=flow_beat()))
    d.done()
    r = build(tmp_path, NOW, buyers(), vm=VM)
    made = quiet[0].profit
    assert list(made) == ["Base", "Long holds", "Long holds 1h", "Follow the buyers"]
    assert made["Base"] == [(NOW - 7 * D, 0.0), (NOW - 6 * D, -5.0), (NOW, pytest.approx(72.4))]
    assert made["Follow the buyers"] == [(utc(2026, 12, 18, 7, 55), pytest.approx(77.4)), (NOW, pytest.approx(112.4))]
    assert desk._plain(r.caption).splitlines()[2:] == [
        "Setup 07 · Long holds only · all books so far +$259.80 · today +$162.40 · 1 of 2 days up",   # base +$77.40
        "15m candles, last 24h · base entries and exits · 7-day profit by book"]


def test_paper_money_added_is_not_drawn_as_profit(tmp_path, quiet):
    d = Desk(tmp_path)
    d.store.record_equity(NOW - 2 * H, "swing", 990.0, 0.0, 0.0, 1)
    d.close(variant="swing", net=-160.0, closed_at=NOW - H, held=D)          # under $850: $1,000 added
    d.store.record_equity(NOW - H + 60, "swing", 1840.0, 0.0, 0.0, 0)
    beat = setup_beat()
    beat["books"]["swing"]["equity"] = 1870.0
    d.health(**beat)
    d.done()
    cfg = long_holds_only()
    cfg["perps"]["risk"] = {"refill_below_usd": 850.0, "refill_usd": 1000.0}
    build(tmp_path, NOW, cfg, vm=VM)
    assert quiet[0].profit["Long holds"] == [(NOW - 2 * H, -10.0), (NOW - H + 60, -160.0), (NOW, -130.0)]


def test_the_caption_without_a_named_setup_gives_the_base_books_money(report_):
    assert desk._plain(report_.caption).splitlines()[2:] == [
        "Base equity $1,012.40 · today +$3.00", "15m candles, last 24h · base entries and exits · 7-day profit by book"]


# --- the "follow the buyers" account ----------------------------------------------------------------

def buyers(cfg=None) -> dict:
    cfg = also("swing", "swing1h") if cfg is None else cfg
    cfg["perps"]["flow"] = {"enabled": True}
    return cfg


def flow_beat(**over) -> dict:
    """The account in the heartbeat, as flow_desk.FlowDesk.status writes it: it traded this morning at 07:00."""
    return {"equity": 2612.4, "made": 112.4, "open": 3, "marks": {"HYPE": 66.0, "ZEC": 500.0, "WIF": 0.33},
            "ranked": 20_804, "traded": 20_804, "late": False, "next": utc(2026, 12, 19, 15), **over}


def flow_pos(symbol, side, entry, usd, fees=0.12, funding=0.0) -> Position:
    return dataclasses.replace(
        make_pos(variant="flow", symbol=symbol, side=side, entry=entry, qty=usd / entry, leverage=2.5, kind="flow"),
        stop=None, initial_stop=None, stop_reason="", liq_price=None, r_usd=None, r_dist=None, fees_paid=fees,
        funding_paid=funding, meta={"share": 0.1, "max_leverage": 5.0, "day": 20_804, "pieces": 0})


def flow_desk(root: Path) -> Desk:
    d = Desk(root)
    for pos in (flow_pos("HYPE", "long", 60.0, 300.0), flow_pos("ZEC", "long", 520.0, 260.0),
                flow_pos("WIF", "short", 0.30, 240.0, funding=1.5)):
        d.store.open_position(pos, {"id": f"{pos.id}:0", "ts": pos.opened_at, "variant": "flow", "symbol": pos.symbol,
                                    "side": pos.side, "kind": "entry", "px": pos.entry, "qty": pos.qty,
                                    "fee": pos.fees_paid, "reason": "flow"})
    d.store.record_equity(utc(2026, 12, 18, 7, 55), "flow", 2577.4, 0.0, 0.0, 3)      # 23:55 PST the day before
    return d


def test_the_buyers_account_has_a_neat_block_with_every_trade(tmp_path):
    d = flow_desk(tmp_path)
    d.health(**setup_beat(flow=flow_beat()))
    d.done()
    r = build(tmp_path, NOW, buyers(), vm=VM)
    assert section(r.plain, "Follow the buyers").splitlines() == [
        "Follow the buyers · equity $2,612.40",
        "So far +$112.40 · today +$35.00",
        "2 long     +$20  1 short    -$26",                                  # 30 - 10 less the fees; 24 + fee + funding
        "HYPE       +$30  WIF        -$26",
        "ZEC        -$10",
        "Next trades Sat Dec 19 07:00 PST"]
    assert "<pre>2 long " in joined(r) and tags_ok(joined(r))
    assert r.plain.index("Long holds 1h") < r.plain.index("Follow the buyers") < r.plain.index("Market")


def test_the_buyers_table_fits_a_phone_with_ten_trades_a_side_and_long_names(tmp_path):
    d = Desk(tmp_path)
    marks = {}
    for i in range(10):
        for side in ("long", "short"):
            pos = flow_pos(f"kLONGNAME{i}{side}", side, 1.0, 25_000.0)
            d.store.open_position(pos, {"id": f"{pos.id}:0", "ts": pos.opened_at, "variant": "flow", "symbol": pos.symbol,
                                        "side": side, "kind": "entry", "px": 1.0, "qty": pos.qty, "fee": 0.1, "reason": ""})
            marks[pos.symbol] = 1.0 + i / 7
    d.health(**setup_beat(flow=flow_beat(marks=marks)))
    d.done()
    rows = pre_lines(build(tmp_path, NOW, buyers(), vm=VM))
    assert len(rows) == 11 and all(len(row) <= 32 for row in rows)
    assert re.fullmatch(r"10 long +\S+  10 short +\S+", rows[0])
    assert rows[1].startswith("kLONGNAM") and "+$32K" in rows[1]              # the best trade first


def test_the_buyers_account_before_its_first_trades(tmp_path):
    d = Desk(tmp_path)
    d.health(**setup_beat(flow=flow_beat(equity=2500.0, made=0.0, open=0, marks={}, ranked=None, traded=None)))
    d.done()
    assert section(build(tmp_path, NOW, buyers(), vm=VM).plain, "Follow the buyers").splitlines() == [
        "Follow the buyers · equity $2,500.00 · none open",
        "It is reading its data. The first trades follow right after."]


def test_the_buyers_account_says_when_it_cannot_read_its_numbers_at_its_first_start(tmp_path):
    d = Desk(tmp_path)
    d.health(**setup_beat(flow=flow_beat(equity=2500.0, made=0.0, open=0, marks={}, ranked=None, traded=None,
                                         late=True)))
    d.done()
    assert section(build(tmp_path, NOW, buyers(), vm=VM).plain, "Follow the buyers").splitlines() == [
        "Follow the buyers · equity $2,500.00 · none open",
        "It cannot read its numbers yet. The first trades follow once it can."]


def test_the_buyers_account_says_when_the_days_trades_are_late(tmp_path):
    d = flow_desk(tmp_path)
    d.health(**setup_beat(flow=flow_beat(late=True)))
    d.done()
    assert section(build(tmp_path, NOW, buyers(), vm=VM).plain, "Follow the buyers").splitlines()[-1] == (
        "Today's trades are waiting for Binance's numbers")


def test_the_buyers_account_while_the_engine_is_down(tmp_path):
    d = flow_desk(tmp_path)
    d.health(**setup_beat(flow=flow_beat(), ts=NOW - H))
    d.done()
    assert section(build(tmp_path, NOW, buyers(), vm=VM).plain, "Follow the buyers").splitlines() == [
        "Follow the buyers · equity n/a",
        "2 long      n/a  1 short     n/a", "HYPE        n/a  WIF         n/a", "ZEC         n/a"]


def test_the_buyers_accounts_paper_refills_are_never_called_profit(tmp_path):
    d = Desk(tmp_path)
    d.close(variant="flow", symbol="HYPE", net=-1600.0, r_usd=1.0, reason="liquidation", closed_at=NOW - D)
    d.store.put("flow_refills", [[NOW - D + 30, 2500.0]])
    d.store.record_equity(NOW - D + 60, "flow", 3400.0, 0.0, 0.0, 0)
    d.health(**setup_beat(flow=flow_beat(equity=3400.0, made=-1600.0, open=0, marks={})))
    d.done()
    assert section(build(tmp_path, NOW, buyers(), vm=VM).plain, "Follow the buyers").splitlines()[1:] == [
        "So far -$1,600.00 · today $0.00", "Paper refills so far: $2,500.00 (not profit)",
        "Next trades Sat Dec 19 07:00 PST"]


def test_losses_the_buyers_accounts_open_trades_make_up_for_are_no_refill(tmp_path):
    d = flow_desk(tmp_path)
    d.close(variant="flow", symbol="SOL", net=-1600.0, r_usd=1.0, reason="rank_left", closed_at=NOW - D)
    d.health(**setup_beat(flow=flow_beat()))                     # worth $2,612.40 with what is open
    d.done()
    block = section(build(tmp_path, NOW, buyers(), vm=VM).plain, "Follow the buyers")
    assert "So far +$112.40 · today +$35.00" in block and "refill" not in block


def test_what_the_setup_has_made_counts_the_buyers_account(tmp_path):
    d = flow_desk(tmp_path)
    sampled(d)
    d.health(**setup_beat(flow=flow_beat()))
    d.done()
    got = blocks(build(tmp_path, NOW, buyers(long_holds_only()), vm=VM))
    assert got[1][2] == "All books so far +$182.40 · today +$85.00 · 1 of 2 days up"    # +$112.40 and +$35.00 more


def aged(root: Path, days: float, made: float, **settings) -> list[str]:
    """The account's block when its first trade is so many days old and it has made so much."""
    d = flow_desk(root)
    d.close(variant="flow", symbol="SOL", net=-10.0, r_usd=1.0, reason="rank_left", closed_at=NOW - D / 2,
            held=(days - 0.5) * D)
    d.health(**setup_beat(flow=flow_beat(equity=2500.0 + made, made=made)))
    d.done()
    cfg = buyers()
    cfg["perps"]["flow"] |= settings
    return section(build(root, NOW, cfg, vm=VM).plain, "Follow the buyers").splitlines()


def test_the_buyers_account_says_what_is_normal_at_its_age(tmp_path):
    assert aged(tmp_path / "red", 10.4, -87.6)[1:3] == [
        "So far -$87.60 · today -$165.00", "Normal after 10 days: -$190 to +$350"]
    assert aged(tmp_path / "green", 1.0, 40.0)[2] == "Normal after 1 day: -$80 to +$100"


def test_the_buyers_account_says_when_it_does_worse_than_normal(tmp_path):
    assert aged(tmp_path, 10.4, -191.0)[2] == "⚠️ Worse than normal after 10 days (-$190 to +$350)"


def test_what_is_normal_is_said_only_while_the_replay_can_speak_for_the_account(tmp_path):
    def said(name, *args, **settings):
        return [line for line in aged(tmp_path / name, *args, **settings) if "ormal" in line]
    assert said("first_day", 0.9, 5.0) == [] and said("after_a_year", 366.5, 5.0) == []
    assert said("other_settings", 9.4, 5.0, gross=1.0) == []            # not the settings that were replayed
    d = Desk(tmp_path / "refilled")
    d.close(variant="flow", symbol="HYPE", net=-1600.0, r_usd=1.0, reason="liquidation", closed_at=NOW - D, held=8 * D)
    d.store.put("flow_refills", [[NOW - D + 30, 2500.0]])
    d.health(**setup_beat(flow=flow_beat(equity=3400.0, made=-1600.0, open=0, marks={})))
    d.done()
    assert "ormal" not in section(build(tmp_path / "refilled", NOW, buyers(), vm=VM).plain, "Follow the buyers")


def test_no_buyers_block_while_the_account_is_off(tmp_path):
    d = flow_desk(tmp_path)
    d.health(**setup_beat(flow=None))
    d.done()
    assert "Follow the buyers" not in build(tmp_path, NOW, also("swing", "swing1h"), vm=VM).plain


def test_open_position_mark_is_na_when_the_engine_is_stale_and_nothing_fresh_is_stored(tmp_path):
    d = Desk(tmp_path)
    d.open()
    d.health(ts=NOW - 600)
    d.done()
    short = build(tmp_path, NOW, settings(), vm=VM).plain
    assert "SOL long" in short and "n/a" in short


def test_closed_last_hour_lists_exit_reason_r_and_hold(tmp_path, quiet):
    rich(tmp_path)
    block = section(detail(tmp_path), "Closed last hour")
    assert "✅ BTC long +$18.00 · +1.2R" in block
    assert "trailing stop · held 2h10m" in block                    # the trade alert's own hold style
    assert "initial stop" not in block and "ETH" not in block
    short = build(tmp_path, NOW, settings(), vm=VM).plain
    assert "BTC long +$18.00" in short and "trailing" in short


def test_exits_by_reason_separates_stop_outs_from_liquidations(tmp_path, quiet):
    rich(tmp_path)
    plain = detail(tmp_path)
    lines = plain.splitlines()
    assert any(re.fullmatch(r"LIQUIDATED\s+1\s+-4\.0R\s+-\$60", line) for line in lines)
    assert any(re.fullmatch(r"trailing\s+1\s+\+1\.2R\s+\+\$18", line) for line in lines)
    assert any(re.fullmatch(r"initial stop\s+1\s+-1\.0R\s+-\$15", line) for line in lines)
    block = section(plain, "Exits by reason").splitlines()
    assert block[1:3] == ["Losses: 1 stopped out · 1 liquidated", "Wins: 1 trailing stop"]
    assert block[3].startswith("Exit ")
    assert "Stop-outs" not in plain


def test_losses_and_wins_are_split_by_cause_per_position_not_per_piece(tmp_path):
    """The owner asks whether losses come from stops or from liquidation: positions, never raw pieces."""
    d = Desk(tmp_path)
    d.close(pid="P1", symbol="BTC", net=12.0, reason="partial", partial=True, piece=1, closed_at=NOW - 5 * H)
    d.close(pid="P1", symbol="BTC", net=9.0, reason="stop_trail", piece=2, closed_at=NOW - 4 * H)  # one winner
    d.close(symbol="ETH", net=24.0, reason="take_profit", closed_at=NOW - 3 * H)
    d.close(symbol="SOL", net=-15.0, reason="stop_initial", closed_at=NOW - 6 * H)
    d.close(symbol="SOL", side="short", net=-16.0, reason="stop_initial", closed_at=NOW - 7 * H)
    d.close(symbol="ETH", side="short", net=-4.5, reason="time", closed_at=NOW - 8 * H)
    d.close(symbol="BTC", net=-3.0, reason="stop_trail", closed_at=NOW - 9 * H)        # a trailing stop that lost
    d.close(symbol="BTC", net=0.4, reason="stop_breakeven", closed_at=NOW - 10 * H)    # +0.03R: a scratch
    d.close(symbol="ETH", net=-6.0, reason="<odd>", closed_at=NOW - 11 * H)            # a code from a newer engine
    d.health()
    d.done()
    plain = detail(tmp_path)
    block = section(plain, "Exits by reason").splitlines()
    assert block[1:4] == ["Losses: 3 stopped out · 1 time stop · 1 <odd> · 0 liquidated",
                          "Wins: 1 trailing stop · 1 target",
                          "Scratches: 1 breakeven stop"]


def test_the_liquidation_count_shows_even_without_any_loss(tmp_path):
    d = Desk(tmp_path)
    d.close(symbol="BTC", net=18.0, reason="stop_trail")
    d.health()
    d.done()
    block = section(detail(tmp_path), "Exits by reason")
    assert "Losses: none · 0 liquidated\nWins: 1 trailing stop\nExit" in block
    assert "Scratches" not in block


def test_no_wins_yet_says_so(tmp_path):
    d = Desk(tmp_path)
    d.close(symbol="SOL", net=-60.0, reason="liquidation")
    d.health()
    d.done()
    block = section(detail(tmp_path), "Exits by reason")
    assert "Losses: 1 liquidated\nWins: none\nExit" in block


def test_best_skip_of_the_hour_ignores_used_old_entered_and_other_books(tmp_path, quiet):
    rich(tmp_path)
    block = section(detail(tmp_path), "Best skip this hour")
    assert "SOL long · score 68 · funding crowded" in block


def test_best_skip_falls_back_to_the_engine_heartbeat(tmp_path):
    d = Desk(tmp_path)
    d.health()
    d.done()
    block = section(detail(tmp_path), "Best skip this hour")
    assert "ETH short · score 61 · chasing the move" in block


def test_filters_are_not_ranked_before_100_removed_and_30_losses(tmp_path, quiet):
    rich(tmp_path)
    plain = detail(tmp_path)
    assert "Too early to rank filters" in plain
    assert "Best filter" not in plain


def test_too_early_filters_say_how_far_the_largest_filter_has_come(tmp_path):
    d = Desk(tmp_path)
    for i in range(12):                        # funding removed 12 setups so far, 4 of them losers
        d.store.record_shadow(shadow(f"F{i}", -1.0 if i < 4 else 0.5, ["funding"], NOW - 30 * D + i * H))
    for i in range(5):
        d.store.record_shadow(shadow(f"C{i}", -1.0, ["chase"], NOW - 20 * D + i * H))
    d.done()
    plain = detail(tmp_path)
    assert "Too early to rank filters: funding has 12 of 100 removed and 4 of 30 losses." in plain


def test_too_early_filters_without_any_shadow_result(tmp_path):
    d = Desk(tmp_path)
    d.health()
    d.done()
    assert "Too early to rank filters: no shadow results yet." in detail(tmp_path)


def test_filters_are_ranked_once_the_sample_is_large_enough(tmp_path):
    d = Desk(tmp_path)
    t = NOW - 30 * D
    for i in range(120):                       # funding removes losers: 40 losses, mean -0.2R
        d.store.record_shadow(shadow(f"F{i}", -1.0 if i < 40 else 0.2, ["funding"], t + i * H))
    for i in range(110):                       # chase removes winners: 35 losses, mean about +0.36R
        d.store.record_shadow(shadow(f"C{i}", -1.0 if i < 35 else 1.0, ["chase"], t + i * H))
    for i in range(99):                        # regime: big but too few losses to rank
        d.store.record_shadow(shadow(f"R{i}", -1.0, ["regime"], t + i * H))
    d.done()
    plain = detail(tmp_path)
    assert "Best filter: funding · 120 removed · mean -0.2R" in plain
    assert "Worst filter: chase · 110 removed · mean +0.4R" in plain
    assert "regime" not in section(plain, "Filters")
    assert "Too early to rank filters" not in plain


def test_the_chart_uses_stored_chart_tf_bars_and_the_base_book_only(tmp_path, quiet):
    rich(tmp_path)
    r = build(tmp_path, NOW, settings(), vm=VM)
    assert r.chart == b"\x89PNG stub" and len(quiet) == 1
    call = quiet[0]
    since = NOW - 3600 * 24 - 250 * TF_SECONDS["15m"]
    assert {"BTC", "ETH", "SOL"} <= set(call.bars) and len(call.bars) <= 6
    assert all(b.t >= since for bars in call.bars.values() for b in bars)
    assert len(call.bars["BTC"]) == 346
    assert call.trades and {t.variant for t in call.trades} == {"base"}
    assert call.positions and {p.variant for p in call.positions} == {"base"}
    assert call.hours == 24 and call.tz == "America/Los_Angeles" and call.now == NOW
    assert call.title == "CTMC Desk · Paper"           # charts.py stamps the time in the corner: no repeat
    assert set(call.profit) == {"Base"}                # the other books are not in the report
    assert call.profit["Base"][0] == (NOW - 7 * D, 0.0) and call.profit["Base"][-1] == (NOW, pytest.approx(0.4))


def test_the_real_chart_is_a_png(tmp_path, monkeypatch):
    pytest.importorskip("matplotlib")
    monkeypatch.setattr(desk, "desk_chart", charts.desk_chart)
    rich(tmp_path)
    r = build(tmp_path, NOW, settings(), vm=VM)
    assert r.chart is not None and r.chart.startswith(b"\x89PNG")


def test_chart_off_in_settings_sends_no_chart_and_no_warning(tmp_path, quiet):
    rich(tmp_path)
    r = build(tmp_path, NOW, settings(chart=False), vm=VM)
    assert r.chart is None and quiet == []
    assert "chart unavailable" not in r.plain.lower()


def test_a_chart_that_cannot_be_drawn_is_reported(tmp_path, monkeypatch):
    rich(tmp_path)
    monkeypatch.setattr(desk, "desk_chart", lambda *a, **k: None)
    r = build(tmp_path, NOW, settings(), vm=VM)
    assert r.chart is None and "chart unavailable" in r.plain.lower()


# --- switched off, unavailable, failing -----------------------------------------------------------

@pytest.mark.parametrize("perps", [False, {"enabled": False}])
def test_perps_switched_off_renders_disabled_and_no_chart(tmp_path, quiet, perps):
    rich(tmp_path)
    r = build(tmp_path, NOW, settings(perps=perps), movers=MOVERS, vm=VM)
    assert "Perps disabled" in r.plain
    assert r.chart is None and quiet == []
    assert "CTMC Desk · Paper" in r.plain
    assert "Avg R" not in r.plain


def test_no_perps_database_renders_unavailable_and_the_rest_still_sends(tmp_path, quiet):
    paper_db(tmp_path, NOW)
    r = build(tmp_path, NOW, settings(), movers=MOVERS, vm=VM)
    assert "Perps unavailable: there is no perps database" in r.plain
    assert r.chart is None and quiet == [] and r.perps_healthy is False
    assert "CTMC Desk · Paper" in r.plain
    assert "No real orders" in r.parts[-1]
    assert not (tmp_path / "perps.sqlite").exists()                     # read-only: never created


def test_a_foreign_perps_file_is_unavailable_and_left_untouched(tmp_path):
    path = tmp_path / "perps.sqlite"
    path.write_bytes(b"this is not a perps database " * 40)
    before = path.read_bytes()
    r = build(tmp_path, NOW, settings(), vm=VM)
    assert "Perps unavailable:" in r.plain
    assert path.read_bytes() == before


def test_bad_perps_settings_render_unavailable(tmp_path):
    rich(tmp_path)
    r = build(tmp_path, NOW, settings(perps={"no_such_setting": 1}), vm=VM)
    assert "Perps unavailable:" in r.plain and "no_such_setting" in r.plain
    assert r.chart is None
    assert "CTMC Desk · Paper" in r.plain


def test_a_failing_block_says_unavailable_and_everything_else_renders(tmp_path, monkeypatch):
    rich(tmp_path)

    def broken(*args, **kwargs):
        raise RuntimeError("stats exploded")

    monkeypatch.setattr(desk, "summarize", broken)
    r = build(tmp_path, NOW, settings(), vm=VM)
    assert "Base" in r.plain and "Open" in r.plain
    assert "CTMC Desk · Paper" in r.plain


def test_a_failing_part_says_unavailable_and_the_other_parts_render(tmp_path, monkeypatch):
    rich(tmp_path)

    def broken(ctx):
        raise RuntimeError("market table broke")

    monkeypatch.setattr(desk, "_short_market", broken)
    r = build(tmp_path, NOW, settings(), movers=MOVERS, vm=VM)
    assert "Market unavailable: market table broke" in r.plain
    assert "Base" in r.plain and "Open" in r.plain
    assert "No real orders" in r.parts[-1]


@pytest.mark.parametrize("cfg, now", [(None, NOW), ("nonsense", NOW), ({}, float("nan")), ({"perps": 7}, NOW),
                                      ({"leaders": "x", "perps": {"report": "y"}}, None)])
def test_build_never_raises_on_odd_input(tmp_path, cfg, now):
    r = build(tmp_path, now, cfg, movers="not a list", vm="not a dict")
    assert isinstance(r, DeskReport) and r.parts and all(len(p) <= 4000 for p in r.parts)
    assert "No real orders" in r.plain


def test_build_never_uses_the_network(tmp_path, monkeypatch):
    rich(tmp_path)

    def no_network(*args, **kwargs):
        raise AssertionError("build opened a network connection")

    monkeypatch.setattr(httpx.Client, "send", no_network)
    monkeypatch.setattr(httpx.AsyncClient, "send", no_network)
    monkeypatch.setattr("socket.socket.connect", no_network)
    build(tmp_path, NOW, settings(), movers=MOVERS, vm=VM)


# --- market ---------------------------------------------------------------------------------------

def test_market_tables_show_prices_changes_trends_funding_oi_buyers_and_regime(tmp_path, quiet):
    rich(tmp_path)
    lines = detail(tmp_path).splitlines()
    short = build(tmp_path, NOW, settings(), vm=VM).plain
    assert "BTC 94,210" in short and "1h +0.4%" in short and "trend" in short
    assert any(re.fullmatch(r"BTC\s+94,210\s+\+0\.4%\s+-1\.2%", line) for line in lines)
    assert any(re.fullmatch(r"ETH\s+3,512\.40\s+-0\.3%\s+\+2\.1%", line) for line in lines)
    assert any(re.fullmatch(r"SOL\s+189\.10\s+\+1\.2%\s+\+5\.4%", line) for line in lines)
    assert any(re.fullmatch(r"BTC\s+↑\s+↑\s+→\s+↓\s+·\s+trend", line) for line in lines)
    assert any(re.fullmatch(r"SOL\s+·\s+↑\s+↑\s+↑\s+→\s+trend", line) for line in lines)
    assert any(re.fullmatch(r"BTC\s+\+0\.010%\s+\+1\.2%\s+54%", line) for line in lines)
    assert any(re.fullmatch(r"ETH\s+-0\.005%\s+-0\.4%\s+47%", line) for line in lines)


def test_liquidations_or_price_shock_guard_only(tmp_path):
    rich(tmp_path)
    plain = detail(tmp_path)
    assert "BTC longs $1.25M · shorts $310K" in plain
    quiet_market = copy.deepcopy(health()["market"])
    for row in quiet_market.values():
        row["liq_1h"] = None
    d = Desk(tmp_path)
    d.health(market=quiet_market)
    d.done()
    assert "Liquidations: n/a (price-shock guard only)" in detail(tmp_path)


CAL_URL = "https://calendar.example.test/ff.json"
RSS_URL = "https://news.example.test/rss"
PM_URL = "https://markets.example.test/markets"


CPI_WEEK = [{"title": "CPI m/m", "country": "USD", "date": "2026-12-22T08:30:00-05:00", "impact": "High",
             "forecast": "", "previous": ""},
            {"title": "Bank Holiday", "country": "JPY", "date": "2026-12-21T00:00:00-05:00", "impact": "Holiday",
             "forecast": "", "previous": ""}]


def intel(root: Path, headline="Bitcoin & Ether ETFs see inflows", week=CPI_WEEK) -> None:
    """The intel file written by the real NewsMonitor and PolymarketWatch from canned answers."""
    feed = ('<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0"><channel><title>Example</title>'
            "<link>https://news.example.test/</link><item><title><![CDATA[" + headline + "]]></title>"
            "<link>https://news.example.test/a</link><guid isPermaLink=\"false\">item-1</guid>"
            "<pubDate>Fri, 18 Dec 2026 16:30:00 GMT</pubDate></item></channel></rss>")
    markets = [{"id": "1", "question": "Will the Fed cut rates in January?", "slug": "m-1",
                "outcomes": json.dumps(["Yes", "No"]), "outcomePrices": json.dumps(["0.62", "0.38"]),
                "volume24hr": 900_000.0, "volume": "1000000", "liquidity": "25000.5",
                "endDate": "2027-01-28T19:00:00Z", "active": True, "closed": False}]

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url.copy_with(query=None))
        if url == CAL_URL:
            return httpx.Response(200, json=week)
        if url == RSS_URL:
            return httpx.Response(200, text=feed)
        if url == PM_URL:
            return httpx.Response(200, json=markets)
        return httpx.Response(404)

    ncfg = dict(copy.deepcopy(PERPS_DEFAULTS["news"]), calendar_url=CAL_URL, rss=[RSS_URL],
                stale_after_s=dict(PERPS_DEFAULTS["stale_after_s"]))
    pmcfg = dict(copy.deepcopy(PERPS_DEFAULTS["polymarket"]), url=PM_URL,
                 stale_after_s=dict(PERPS_DEFAULTS["stale_after_s"]))

    async def fill():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            news = NewsMonitor(ncfg, http, root / "perps-intel.sqlite", clock=lambda: NOW - 20 * M)
            await news.poll_calendar()
            await news.poll_headlines()
            news.close()
            poly = PolymarketWatch(pmcfg, http, root / "perps-intel.sqlite", clock=lambda: NOW - 5 * M)
            await poly.poll()
            poly.close()

    asyncio.run(fill())


def test_next_event_headline_and_polymarket_come_from_the_intel_file(tmp_path):
    rich(tmp_path)
    intel(tmp_path)
    plain = detail(tmp_path)
    block = section(plain, "🌐 Market")
    r = SimpleNamespace(plain=plain, parts=[plain])
    # short lines for a phone: the label and its source or age first, then the title on a line of its own
    assert "Next event · Forex Factory\nCPI m/m\nTue Dec 22 05:30 PST · in 3d 20h" in plain
    assert "Headline · BTC, ETH · 20m ago\nBitcoin & Ether ETFs see inflows" in plain
    assert "Bitcoin & Ether ETFs see inflows" in plain
    assert "Will the Fed cut rates in January? 62%" in plain
    assert "Core PCE" not in plain and block


def test_next_event_says_so_when_the_fresh_calendar_has_nothing_high_impact(tmp_path):
    """The calendar covers only the New York days it answered for, so "nothing high-impact" is capped at
    their end (Mon Dec 21 is the last day here: midnight after it in New York is 21:00 PST)."""
    rich(tmp_path)
    intel(tmp_path, week=CPI_WEEK[1:])                    # only a foreign bank holiday this week
    plain = detail(tmp_path)
    assert "Next event · Forex Factory\nNothing high-impact\nbefore Mon Dec 21 21:00 PST" in plain
    assert "in the next 7 days" not in plain
    assert "Core PCE" not in plain                        # a fresh empty calendar beats the heartbeat's copy


def test_next_event_says_seven_days_when_the_calendar_reaches_past_them(tmp_path):
    rich(tmp_path)
    late_holiday = dict(CPI_WEEK[1], date="2026-12-26T00:00:00-05:00")     # covered until Sun Dec 27 NY
    intel(tmp_path, week=CPI_WEEK[1:] + [late_holiday])
    plain = detail(tmp_path)
    assert "Next event · Forex Factory\nNothing high-impact in the next 7 days" in plain


LAST_WEEK = [{"title": "Retail Sales m/m", "country": "USD", "date": "2026-12-15T08:30:00-05:00",
              "impact": "High", "forecast": "", "previous": ""},
             {"title": "Bank Holiday", "country": "JPY", "date": "2026-12-17T00:00:00-05:00", "impact": "Holiday",
              "forecast": "", "previous": ""}]


def test_next_event_past_the_calendar_says_the_new_week_is_not_published(tmp_path):
    """A fresh answer about days that are over says nothing about the next ones: with no heartbeat event
    and no event file the block says the new week's calendar is not out yet, never n/a or "nothing"."""
    d = Desk(tmp_path)
    d.health(intel=None)
    d.done()
    intel(tmp_path, week=LAST_WEEK)                       # covered until Fri Dec 18 00:00 New York
    cfg = settings()
    cfg["perps"]["events"] = {"file": str(tmp_path / "no-such-events.csv")}
    plain = detail(tmp_path, cfg=cfg)
    assert "Next event · Forex Factory\nNew week's calendar not published yet" in plain
    assert "Nothing high-impact" not in plain and "Next event · n/a" not in plain


def test_next_event_past_the_calendar_still_uses_the_heartbeat(tmp_path):
    rich(tmp_path)
    intel(tmp_path, week=LAST_WEEK)
    plain = detail(tmp_path)
    assert "Next event · Forex Factory\nCore PCE Price Index m/m\nSun Dec 20 09:30 PST · in 2d 0h" in plain
    assert "not published" not in plain


def test_market_intel_falls_back_to_the_engine_heartbeat(tmp_path, quiet):
    rich(tmp_path)
    plain = detail(tmp_path)
    assert "Next event · Forex Factory\nCore PCE Price Index m/m\nSun Dec 20 09:30 PST · in 2d 0h" in plain
    assert "Headline · ETH · 30m ago\nETH upgrade date set" in plain
    # no-break spaces keep the odds and their change together when a phone wraps a long question
    assert "Fed rate cut in January? 41%\u00a0·\u00a024h\u00a0-3.0\u00a0pts" in plain


def test_market_intel_without_any_source_prints_na(tmp_path):
    d = Desk(tmp_path)
    d.health(intel=None)
    d.done()
    cfg = settings()
    cfg["perps"]["events"] = {"file": str(tmp_path / "no-such-events.csv")}
    plain = detail(tmp_path, cfg=cfg)
    assert "Next event · n/a" in plain and "Headline · n/a" in plain


def test_a_stale_heartbeat_is_flagged_and_not_healthy(tmp_path):
    rich(tmp_path, ts=NOW - 600)
    r = build(tmp_path, NOW, settings(), vm=VM)
    assert r.perps_healthy is False and r.healthy is False
    assert "OFFLINE or stale" in r.plain or "stale" in r.plain.lower()
    assert "Snapshot 10m old · engine offline or stale" in detail(tmp_path)


def test_unknown_or_broken_numbers_print_na(tmp_path):
    broken = {"BTC": market(None, float("nan"), float("inf"), {"1w": "up", "1d": True, "4h": 7, "1h": None},
                            "0.01", None, float("-inf"), None, {"long_usd": float("nan"), "short_usd": None},
                            None, None),
              "ETH": "not a mapping", "SOL": None}
    d = Desk(tmp_path)
    d.open()
    d.health(market=broken, books={"base": {"equity": float("nan")}}, cpu_pct_1h=float("inf"), rss_mb=True)
    d.done()
    r = build(tmp_path, NOW, settings(), vm={"load": [float("nan"), "x"], "mem_total_mb": -1})
    text = r.plain.lower()
    assert "n/a" in text
    for word in ("nan", "inf", "true", "none"):
        assert not re.search(rf"\b{word}\b", text), word
    lines = detail(tmp_path).splitlines()
    assert any(re.fullmatch(r"BTC\s+n/a\s+n/a\s+n/a", line) for line in lines)
    assert any(re.fullmatch(r"BTC\s+·\s+·\s+·\s+·\s+·\s+n/a", line) for line in lines)


def test_huge_values_never_break_the_32_column_tables(tmp_path):
    wide = copy.deepcopy(health()["market"])
    wide["BTC"].update(price=123_456_789_012.0, chg_1h=12.34, chg_24h=-99.0, funding_8h=0.5, oi_chg_1h=1e6,
                       buy_ratio_1h=1.0, regime="x" * 80)
    d = Desk(tmp_path)
    for i in range(3):
        d.close(net=1e9 * (i + 1), closed_at=NOW - (i + 1) * H)
    d.health(market=wide)
    d.done()
    lines = [line for line in detail(tmp_path).splitlines() if line.startswith(("BTC", "ETH", "SOL", "base", "LIQ"))]
    assert lines and max(len(line) for line in lines) <= 40
    assert all(len(part) <= 4000 for part in build(tmp_path, NOW, settings(), vm=VM).parts)


# --- memes ----------------------------------------------------------------------------------------

def test_memes_list_movers_first_marked_then_the_rest_of_the_watchlist(tmp_path, quiet):
    rich(tmp_path)
    block = section(detail(tmp_path), "🐸 Memes")
    lines = block.splitlines()[1:]
    assert lines[0] == "Watchlist · 1 mover"
    assert lines[1].startswith("🚀 FARTCOIN $1.23") and "1h +10.4%" in lines[1]
    assert lines[2].startswith("▫️ WIF $2.10") and "1h +0.4%" in lines[2]
    assert lines[3] == "▫️ WIN · price n/a"
    assert "Watchlist · 1 mover" in block


@pytest.mark.parametrize("h1, h24, mover", [(5.0, 0.0, "🚀"), (4.99, 14.99, ""), (-5.0, 0.0, "🔻"), (0.0, 15.0, "🚀"),
                                            (1.0, -15.0, "🔻"), (None, 20.0, "🚀"), (None, None, "")])
def test_mover_thresholds_are_inclusive_and_marked_by_direction(tmp_path, h1, h24, mover):
    movers = [{"symbol": "WIF", "mint": WIF, "price": 2.0, "h1": h1, "h24": h24, "liquidity_usd": 1e6, "url": ""}]
    lines = section(detail(tmp_path, movers=movers), "🐸 Memes").splitlines()
    wif = next(line for line in lines if "WIF" in line)
    assert wif.startswith(mover + " WIF") if mover else wif.startswith("▫️ WIF")
    assert lines[1] == ("Watchlist · 1 mover" if mover else "Watchlist · no movers")


def test_the_watchlist_heading_counts_movers_in_plain_english(tmp_path):
    movers = [{"symbol": name, "mint": mint, "price": 1.0, "h1": 9.0, "h24": 0.0}
              for name, mint in (("WIF", WIF), ("FARTCOIN", FARTCOIN))]
    plain = detail(tmp_path, movers=movers)
    assert "Watchlist · 2 movers\n🚀 WIF $1.00" in plain


def test_memes_without_movers_still_lists_the_watchlist(tmp_path):
    rich(tmp_path)
    block = section(detail(tmp_path, movers=None), "🐸 Memes")
    assert "Watchlist prices n/a: WIF, FARTCOIN, WIN" in block


def test_memes_run_watchlist_then_candidates_then_the_runner(tmp_path, quiet):
    rich(tmp_path)
    plain = detail(tmp_path)
    order = [plain.index(text) for text in ("🐸 Memes", "🚀 FARTCOIN", "WIN · price n/a", "Candidates · last hour",
                                             "Paper meme runner", "Separate Jupiter study", "🩺 Health")]
    assert order == sorted(order)


def test_memes_keep_the_old_check_in_lines_compacted(tmp_path, quiet):
    rich(tmp_path)
    plain = detail(tmp_path)
    assert "Entries enabled · 1 queued" in plain
    assert "Cash $412.30 · 2 open" in plain
    assert "Last hour: 1 buy · 0 sales · 1 closed" in plain
    assert "Closed net +$3.20 · $0.40 network fees included" in plain
    assert "8 candidate records · 7 skips" in plain
    assert "• 3 waiting for stronger activity" in plain
    assert "• 3 price missing, stale or divergent" in plain
    assert "• 1 holder funding history incomplete" in plain
    assert "WIF · skip waiting for stronger activity (3m ago)" in plain
    assert "Separate Jupiter study · collecting" in plain
    assert "trending 5m · +0.12 USDC · 0 pending" in plain
    assert "trending 24h · no quotes yet · 1 pending" in plain


def test_jupiter_study_complete_sets_the_flag(tmp_path):
    jupiter_db(tmp_path, NOW, complete=True)
    r = build(tmp_path, NOW, settings(), vm=VM)
    assert r.complete is True
    assert "Separate Jupiter study · 24h complete" in detail(tmp_path)


def test_meme_signal_flags_say_which_one_is_on(tmp_path):
    paper_db(tmp_path, NOW)
    with closing(sqlite3.connect(tmp_path / "paper.sqlite")) as db:
        health = json.loads(db.execute("SELECT value FROM kv WHERE key='paper_health'").fetchone()[0])
        health["x"] = True
        health.pop("smart_wallets", None)
        db.execute("UPDATE kv SET value=? WHERE key='paper_health'", (json.dumps(health),))
        db.commit()
    plain = detail(tmp_path)
    assert "X signals ON · smart-wallet signals n/a" in plain
    assert "X and smart-wallet signals off" not in plain


def test_meme_files_missing_say_so(tmp_path):
    r = build(tmp_path, NOW, settings(), vm=VM)
    plain = detail(tmp_path)
    assert "Runner status unavailable. Check the paper process." in plain
    assert "Candidate journal unavailable" in plain
    assert "Jupiter research unavailable" in plain
    assert r.healthy is False and r.complete is False
    assert "🐸 Memes" not in r.plain


def test_the_spot_runner_heartbeat_does_not_decide_healthy(tmp_path):
    paper_db(tmp_path, NOW, age=0, paper=True)
    assert build(tmp_path, NOW, settings(), vm=VM).healthy is False


@pytest.mark.parametrize("over, ok", [({"ts": NOW - 45}, True), ({"ts": NOW - 46}, False), ({"ts": NOW + 1}, False),
                                      ({"paper": False}, False), ({"paper": 1}, False), ({"ts": float("nan")}, False),
                                      ({"ts": True}, False), ({"ts": "now"}, False)])
def test_perps_heartbeat_decides_perps_healthy(tmp_path, over, ok):
    d = Desk(tmp_path)
    d.health(**over)
    d.done()
    assert build(tmp_path, NOW, settings(), vm=VM).perps_healthy is ok


# --- health ---------------------------------------------------------------------------------------

def test_health_part_lists_heartbeats_feeds_vm_process_version_restarts_parity(tmp_path, quiet):
    rich(tmp_path)
    plain = detail(tmp_path)
    block = plain[plain.index("🩺 Health"):]
    for line in ("Perps engine · running · beat 4s ago",
                 "Meme runner · running · beat 5s ago",
                 "Leader quotes · WIF 3s · FARTCOIN missing",
                 "Bar venue hyperliquid · clock skew 0.3s",
                 "Ready · BTC ✓ · ETH ✓ · SOL waiting: 1w",
                 "Errors 1h 0 · loop lag 12 ms · decisions 1h 12",
                 "Load 0.21 · 0.30 · 0.25 · 2 CPUs",
                 "Memory 612 / 987 MB (62%) · swap 0 / 0 MB",
                 "Disk 12.1 / 29.0 GB (42%)",
                 "Uptime 12d 4h",
                 "Engine CPU 3.1% · RSS 142 MB",
                 "Version test-sha · engine abc1234 · restarts 24h: 1",
                 "Parity 98.2% · Thu Dec 17 13:00 PST"):            # the report's one date style
        assert line in block, line
    feeds = section(plain, "Feeds ·").splitlines()
    assert feeds == ["Feeds · 1 of 3 down",
                     "binance ✗ liq down 15m · blocked in this region (HTTP 451)",    # a problem comes first
                     "hyperliquid ✓ trades BTC · ctx"]                                # all fine: one line


# the usual set of the engine's feeds (6.14 to 6.16), every one of them working
FEEDS_14 = ([{"source": "hyperliquid", "kind": "candles", "ok": True, "age_s": 1}]
            + [{"source": "hyperliquid", "kind": "trades", "symbol": s, "ok": True, "age_s": 1} for s in ("BTC", "ETH", "SOL")]
            + [{"source": "hyperliquid", "kind": k, "ok": True, "age_s": a} for k, a in (("ctx", 4), ("book", 2), ("funding", 840))]
            + [{"source": "binance", "kind": k, "ok": True, "age_s": 3} for k in ("candles", "liquidations")]
            + [{"source": s, "kind": "liquidations", "ok": True, "age_s": 9} for s in ("bybit", "okx")]
            + [{"source": "forexfactory", "kind": "calendar", "ok": True, "age_s": 2 * H},
               {"source": "rss", "kind": "headlines", "ok": True, "age_s": 120},
               {"source": "polymarket", "kind": "polymarket", "ok": True, "age_s": 240}])


def test_a_source_whose_feeds_all_work_is_one_line_and_the_block_stays_short(tmp_path):
    rich(tmp_path, feeds=FEEDS_14)
    feeds = section(detail(tmp_path), "Feeds ·").splitlines()
    assert feeds == ["Feeds · all 14 ok",
                     "hyperliquid ✓ candles · trades BTC ETH SOL · ctx · book · funding",
                     "binance ✓ candles · liq",
                     "bybit ✓ liq",
                     "okx ✓ liq",
                     "forexfactory ✓ calendar",
                     "rss ✓ headlines",
                     "polymarket ✓"]                       # the kind that only repeats the source is left out


def test_the_usual_geo_blocks_keep_the_feeds_block_to_eight_lines(tmp_path):
    feeds = copy.deepcopy(FEEDS_14)
    for f in feeds:
        if f["source"] in ("binance", "bybit"):
            code = 451 if f["source"] == "binance" else 403
            f.update(ok=False, age_s=6 * H + 120, detail=f"blocked in this region (HTTP {code})")
    rich(tmp_path, feeds=feeds)
    plain = detail(tmp_path)
    assert section(plain, "Feeds ·").splitlines() == [
        "Feeds · 3 of 14 down",
        "binance ✗ candles, liq down 6h · blocked in this region (HTTP 451)",
        "bybit ✗ liq down 6h · blocked in this region (HTTP 403)",
        "hyperliquid ✓ candles · trades BTC ETH SOL · ctx · book · funding",
        "okx ✓ liq",
        "forexfactory ✓ calendar",
        "rss ✓ headlines",
        "polymarket ✓"]
    assert "Feeds ·" in plain


def test_feeds_list_problems_first_and_print_a_shared_detail_once(tmp_path):
    blocked = "blocked in this region (HTTP 451)"
    rich(tmp_path, feeds=[
        {"source": "hyperliquid", "kind": "trades", "symbol": "BTC", "ok": True, "age_s": 2, "detail": ""},
        {"source": "binance", "kind": "candles", "ok": True, "age_s": 3, "detail": ""},
        {"source": "binance", "kind": "liquidations", "ok": False, "age_s": 900, "detail": blocked},
        {"source": "okx", "kind": "liquidations", "ok": True, "age_s": 9, "detail": ""},
        {"source": "bybit", "kind": "liquidations", "ok": False, "age_s": 60, "detail": "rate limited"},
        {"source": "binance", "kind": "trades", "symbol": "BTC", "ok": False, "age_s": 900, "detail": blocked},
        {"source": "binance", "kind": "trades", "symbol": "ETH", "ok": False, "age_s": 300, "detail": blocked},
        {"source": "binance", "kind": "ctx", "ok": False, "age_s": 30, "detail": ""}])
    feeds = section(detail(tmp_path), "Feeds ·").splitlines()
    assert feeds == ["Feeds · 5 of 8 down",
                     "binance ✗ liq, trades BTC down 15m · trades ETH down 5m · blocked in this region (HTTP 451)",
                     "binance ✗ ctx down 30s",
                     "binance ✓ candles",                    # the rest of a source with a problem, on one line
                     "bybit ✗ liq down 1m · rate limited",
                     "hyperliquid ✓ trades BTC",
                     "okx ✓ liq"]


def test_feeds_say_all_ok_when_nothing_is_down(tmp_path):
    rich(tmp_path, feeds=[{"source": "hyperliquid", "kind": "trades", "symbol": "BTC", "ok": True, "age_s": 2},
                          {"source": "okx", "kind": "liquidations", "ok": True, "age_s": 9}])
    feeds = section(detail(tmp_path), "Feeds ·").splitlines()
    assert feeds == ["Feeds · all 2 ok", "hyperliquid ✓ trades BTC", "okx ✓ liq"]


def test_feed_ages_from_a_stale_heartbeat_are_counted_to_now(tmp_path):
    """A feed 2 s old at a beat two hours ago is two hours old now: the block must not call it fresh."""
    rich(tmp_path, ts=NOW - 2 * H)
    feeds = section(detail(tmp_path), "Feeds ·").splitlines()
    assert feeds == ["Feeds · 1 of 3 down · as of the last beat, 2h 0m ago",
                     "binance ✗ liq down 2h · blocked in this region (HTTP 451)",
                     "hyperliquid ✓ trades BTC · ctx · 2h old"]        # fine two hours ago, not now


@pytest.mark.parametrize("starts, restarts", [([NOW - 5 * H], 0), ([NOW - 5 * H, NOW - 30 * H], 1),
                                              ([NOW - 3 * H, NOW - 2 * H, NOW - H], 2),
                                              ([{"ts": NOW - H}, {"ts": NOW - 2 * D}], 1)])
def test_the_first_start_ever_is_not_a_restart(tmp_path, starts, restarts):
    d = Desk(tmp_path)
    d.store.put("perps_starts", starts)
    d.health()
    d.done()
    assert f"restarts 24h: {restarts}" in detail(tmp_path)


def test_a_long_feed_detail_is_cut_at_a_word_and_ends_with_dots(tmp_path):
    rich(tmp_path, feeds=[{"source": "okx", "kind": "trades", "symbol": "ETH", "ok": False, "age_s": 70.0,
                           "detail": "connection refused by the remote end after three retries, giving up for now"}])
    feeds = section(detail(tmp_path), "Feeds ·").splitlines()
    assert feeds[1] == "okx ✗ trades ETH down 1m · connection refused by the remote end after three retries..."


def test_feed_rows_from_the_store_and_intel_file_when_the_heartbeat_has_none(tmp_path, monkeypatch):
    d = Desk(tmp_path)
    d.store.set_feed_status(FeedStatus("hyperliquid", "trades", True, NOW - 3, "", "BTC"))
    d.store.set_feed_status(FeedStatus("hyperliquid", "trades", True, NOW - 4, "", "ETH"))
    d.health(feeds=None)
    d.done()
    older = SimpleNamespace(source="okx", kind="ctx", ok=False, last_ts=NOW - 2 * H, detail="no answer")
    real = PerpsStore.feed_statuses
    monkeypatch.setattr(PerpsStore, "feed_statuses", lambda self: real(self) + [older])   # a row without .symbol
    feeds = section(detail(tmp_path), "Feeds ·").splitlines()
    assert feeds == ["Feeds · 1 of 3 down", "okx ✗ ctx down 2h · no answer", "hyperliquid ✓ trades BTC ETH"]


def test_stored_feed_rows_say_their_age_while_the_engine_is_not_beating(tmp_path):
    """Without a fresh heartbeat nothing proves the stored ✓ is current, so the line says how old it is."""
    d = Desk(tmp_path)
    d.store.set_feed_status(FeedStatus("hyperliquid", "trades", True, NOW - 11 * M, "", "BTC"))
    d.health(feeds=None, ts=NOW - 10 * M)
    d.done()
    feeds = section(detail(tmp_path), "Feeds ·").splitlines()
    assert feeds == ["Feeds · all 1 ok", "hyperliquid ✓ trades BTC · 11m old"]


def test_a_stored_ok_line_carries_the_age_of_its_stalest_feed(tmp_path):
    """One ✓ line vouches for every feed on it, so it may not look fresher than the oldest of them."""
    d = Desk(tmp_path)
    d.store.set_feed_status(FeedStatus("hyperliquid", "trades", True, NOW - 3 * M, "", "BTC"))
    d.store.set_feed_status(FeedStatus("hyperliquid", "trades", True, NOW - 11 * M, "", "ETH"))
    d.health(feeds=None, ts=NOW - 10 * M)
    d.done()
    feeds = section(detail(tmp_path), "Feeds ·").splitlines()
    assert feeds == ["Feeds · all 2 ok", "hyperliquid ✓ trades BTC ETH · 11m old"]


def test_parity_insufficient_seeds_and_missing(tmp_path):
    d = Desk(tmp_path)
    d.health(parity=None)
    d.done()
    (tmp_path / "perps-parity.json").write_text(json.dumps({"status": "insufficient_seeds", "missing": ["1w"]}))
    assert "Parity n/a · not enough stored bars yet (1w)" in detail(tmp_path)
    (tmp_path / "perps-parity.json").unlink()
    assert "Parity n/a · not run yet" in detail(tmp_path)
    (tmp_path / "perps-parity.json").write_text("{broken json")
    assert "Parity n/a" in detail(tmp_path)


def test_perps_engine_states(tmp_path):
    assert "Perps unavailable: there is no perps database" in build(tmp_path, NOW, settings(), vm=VM).plain
    assert "Perps disabled" in build(tmp_path, NOW, settings(perps=False), vm=VM).plain


def test_vm_stats_reads_proc_load_memory_uptime_and_the_data_disk(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "loadavg").write_text("0.21 0.30 0.25 1/123 4567\n")
    (proc / "meminfo").write_text("MemTotal:        1010688 kB\nMemFree:          100000 kB\n"
                                  "MemAvailable:     384000 kB\nSwapTotal:        2048 kB\nSwapFree:         1024 kB\n")
    (proc / "uptime").write_text("1051200.50 2000000.00\n")
    (proc / "cpuinfo").write_text("processor\t: 0\nmodel name\t: x\n\nprocessor\t: 1\nmodel name\t: x\n")
    monkeypatch.setattr(desk, "_PROC", proc)
    usage = SimpleNamespace(total=29 * 1024 ** 3, used=12 * 1024 ** 3, free=17 * 1024 ** 3)
    seen = []
    monkeypatch.setattr(desk.shutil, "disk_usage", lambda path: seen.append(Path(path)) or usage)
    data = tmp_path / "data"
    data.mkdir()
    vm = vm_stats(data)
    assert vm["load"] == [0.21, 0.30, 0.25] and vm["cpus"] == 2
    assert vm["mem_total_mb"] == pytest.approx(987.0) and vm["mem_used_mb"] == pytest.approx(612.0)
    assert vm["swap_total_mb"] == pytest.approx(2.0) and vm["swap_used_mb"] == pytest.approx(1.0)
    assert vm["uptime_s"] == pytest.approx(1051200.5)
    assert vm["disk_total_gb"] == pytest.approx(29.0) and vm["disk_used_gb"] == pytest.approx(12.0)
    assert vm["disk_pct"] == pytest.approx(12 / 29 * 100)
    assert seen == [data]


def test_vm_stats_never_raises_on_missing_or_malformed_proc(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "loadavg").write_text("nan garbage\n")
    (proc / "meminfo").write_text("MemTotal: lots\n")
    (proc / "uptime").write_bytes(b"\xff\xfe")
    monkeypatch.setattr(desk, "_PROC", proc)
    vm = vm_stats(tmp_path / "missing-data-folder")
    assert vm["load"] is None and vm["mem_total_mb"] is None and vm["uptime_s"] is None
    assert vm["cpus"] is None and vm["disk_total_gb"] is None and vm["disk_pct"] is None


def test_build_reads_vm_stats_when_none_are_passed(tmp_path, monkeypatch):
    monkeypatch.setattr(desk, "vm_stats", lambda root: dict(VM, uptime_s=3 * H))
    rich(tmp_path)
    assert "Uptime 3h 0m" in detail(tmp_path, vm=None)

    def broken(root):
        raise OSError("proc gone")

    monkeypatch.setattr(desk, "vm_stats", broken)
    assert "VM stats unavailable: proc gone" in detail(tmp_path, vm=None)
    assert "No real orders" in build(tmp_path, NOW, settings()).plain


# --- untrusted text -------------------------------------------------------------------------------

def test_every_dynamic_string_is_escaped_and_cleaned(tmp_path):
    evil = "<script>alert(1)</script> & <b>bold</b>\x1b[31m\u202e"
    d = Desk(tmp_path)
    d.store.record_decision(Decision(ts=NOW - 5 * M, symbol="SOL", variant="base", action="skip", side="long",
                                     kind="breakout", score=70.0, code="funding", reason=evil, trigger_id="X-1"))
    d.health(intel={"next_event": {"title": evil, "ts": NOW + H, "kind": "CPI", "source": evil},
                    "headline": {"title": evil * 50, "first_seen": NOW - M, "assets": [evil]},
                    "polymarket": [{"question": evil, "price": 0.5, "d24h": 0.0}]},
             feeds=[{"source": evil, "kind": evil, "symbol": evil, "ok": False, "age_s": 1, "detail": evil}],
             venue=evil, version=evil)
    d.done()
    movers = [{"symbol": evil, "mint": "MINT_X", "price": 1.0, "h1": 50.0, "h24": 1.0}]
    r = build(tmp_path, NOW, settings(), movers=movers, vm=VM)
    text = joined(r)
    assert "<script>" not in text and "<b>bold</b>" not in text
    assert "&lt;script&gt;" in text
    assert "\x1b" not in text and "\u202e" not in text and "\x1b" not in r.plain
    assert all(tags_ok(p) for p in r.parts) and tags_ok(r.caption)
    assert max(len(line) for line in r.plain.splitlines()) <= 400
    assert all(len(p) <= 4000 for p in r.parts)


def entities_ok(fragment: str) -> bool:
    """Telegram refuses a message whose '&' does not start an entity (400: can't parse entities)."""
    return not re.search(r"&(?!(?:amp|lt|gt|quot|#\d+|#x[0-9a-fA-F]+);)", fragment)


def test_readiness_names_from_the_heartbeat_are_escaped(tmp_path):
    """The heartbeat is a database row, so its readiness names are untrusted text like any other."""
    d = Desk(tmp_path)
    h = health()
    h["market"]["BTC"]["readiness"] = ["<b>", "a&b"]
    d.store.put("perps_health", h)
    d.done()
    r = build(tmp_path, NOW, settings(), movers=MOVERS, vm=VM)
    assert all(tags_ok(p) and entities_ok(p) for p in r.parts)
    assert "BTC waiting: <b>, a&b" in detail(tmp_path)


def test_readiness_names_are_shown_up_to_32_characters(tmp_path):
    """The owner reads which history is still short: 'volume baseline 3/5 days', not 'volume b'."""
    d = Desk(tmp_path)
    h = health()
    h["market"]["SOL"]["readiness"] = ["volume baseline 3/5 days", "room check 180/200 1h bars",
                                       "x" * 40, "liquidations", "fifth item is not shown"]
    d.store.put("perps_health", h)
    d.done()
    plain = detail(tmp_path)
    (line,) = [x for x in plain.splitlines() if x.startswith("Ready · ")]
    assert "SOL waiting: volume baseline 3/5 days, room check 180/200 1h bars, " + "x" * 32 + ", liquidations" in line


# --- packing ---------------------------------------------------------------------------------------

def test_parts_split_between_blocks_and_never_cut_a_table_open():
    table = "<pre>" + "\n".join(f"row {i:03d} " + "x" * 20 for i in range(120)) + "</pre>"
    sections = [["<b>A</b>\nfirst block", table], ["<b>B</b>\n" + "y" * 300, "z" * 200]]
    parts = desk._pack(sections, limit=1000)
    assert len(parts) > 3
    assert all(len(p) <= 1000 for p in parts) and all(tags_ok(p) for p in parts)
    rows = [line for p in parts for line in html.unescape(re.sub(r"</?pre>", "", p)).splitlines()
            if line.startswith("row ")]
    assert rows == [f"row {i:03d} " + "x" * 20 for i in range(120)]
    assert parts[0].startswith("<b>A</b>")
    assert any(p.startswith("<b>B</b>") for p in parts)


def test_a_split_block_whose_first_line_does_not_fit_the_room_left_starts_a_new_part():
    sections = [["x" * 600, "y" * 900 + "\n" + "z" * 900]]
    parts = desk._pack(sections, limit=1000)
    assert all(len(p) <= 1000 for p in parts)
    assert "".join(parts).replace("\n", "") == "x" * 600 + "y" * 900 + "z" * 900


def test_a_long_report_splits_into_several_parts_under_4000(tmp_path, monkeypatch):
    rich(tmp_path)
    monkeypatch.setattr(desk, "_PACK_LIMIT", 900)
    r = build(tmp_path, NOW, settings(), movers=MOVERS, vm=VM)
    assert len(r.parts) >= 1 and all(len(p) <= 900 for p in r.parts)
    assert all(len(p) <= 900 for p in r.parts) and all(tags_ok(p) for p in r.parts)
    positions = [r.plain.index(t) for t in TITLES]
    assert positions == sorted(positions)


# --- deliver ---------------------------------------------------------------------------------------

class Telegram:
    """A fake Bot API: answers by method name and records every request. Never the network."""

    def __init__(self, chat_id: str = OWNER, chat_type: str = "private", reply_chat: str = OWNER) -> None:
        self.calls: list[tuple[str, httpx.Request]] = []
        self.script: dict[str, list] = {}
        self.chat_id, self.chat_type, self.reply_chat = chat_id, chat_type, reply_chat

    def on(self, method: str, *answers) -> "Telegram":
        self.script.setdefault(method, []).extend(answers)
        return self

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        self.calls.append((method, request))
        queue = self.script.get(method)
        if queue:
            answer = queue.pop(0)
            if callable(answer):
                return answer(request)
            status, body = answer
            if isinstance(body, (str, bytes)):
                return httpx.Response(status, content=body)
            return httpx.Response(status, json=body)
        if method == "getChat":
            return httpx.Response(200, json={"ok": True, "result": {"id": int(self.chat_id), "type": self.chat_type}})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(self.calls),
                                                                "chat": {"id": int(self.reply_chat)}}})

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))

    def methods(self) -> list[str]:
        return [m for m, _ in self.calls]

    def messages(self) -> list[dict]:
        return [json.loads(r.content) for m, r in self.calls if m == "sendMessage"]


def sample(chart: bytes | None = b"\x89PNG stub") -> DeskReport:
    return DeskReport(parts=["<b>CTMC Desk · Paper</b>\nFri Dec 18 · 09:00 PST", "<b>🩺 Health</b>\nNo real orders"],
                      caption="<b>CTMC Desk · Paper</b> · 09:00 PST", chart=chart, plain="x", healthy=True,
                      perps_healthy=True, complete=False)


@pytest.fixture
def sleeps(monkeypatch):
    got: list[float] = []
    monkeypatch.setattr(desk, "_sleep", got.append)
    return got


def test_deliver_sends_the_chart_then_every_part_spaced_and_confirmed(sleeps):
    tg = Telegram()
    with tg.client() as client:
        assert deliver(sample(), client, env=ENV) is True
    assert tg.methods() == ["getChat", "sendPhoto", "sendMessage", "sendMessage"]
    photo = tg.calls[1][1]
    assert photo.headers["content-type"].startswith("multipart/form-data")
    body = photo.content
    assert b'name="photo"' in body and b"\x89PNG stub" in body and b'filename="desk.png"' in body
    assert b'name="caption"' in body and "<b>CTMC Desk · Paper</b> · 09:00 PST".encode() in body
    assert b'name="parse_mode"' in body and b"HTML" in body
    assert b'name="chat_id"' in body and OWNER.encode() in body
    messages = tg.messages()
    assert [m["text"] for m in messages] == sample().parts
    assert all(m["parse_mode"] == "HTML" and m["disable_web_page_preview"] is True and str(m["chat_id"]) == OWNER
               for m in messages)
    assert sleeps == [1.1, 1.1]


def test_deliver_without_a_chart_sends_only_the_parts(sleeps):
    tg = Telegram()
    with tg.client() as client:
        assert deliver(sample(chart=None), client, env=ENV) is True
    assert tg.methods() == ["getChat", "sendMessage", "sendMessage"]
    assert sleeps == [1.1]
    assert "chart unavailable" not in tg.messages()[0]["text"].lower()


@pytest.mark.parametrize("env", [{}, dict(ENV, TELEGRAM_BOT_TOKEN=""), dict(ENV, TELEGRAM_OWNER_ID="owner"),
                                 dict(ENV, TELEGRAM_CHAT_ID="434343"), dict(ENV, TELEGRAM_OWNER_ID="-424242",
                                                                            TELEGRAM_CHAT_ID="-424242")])
def test_deliver_refuses_without_the_owner_settings_and_never_calls_telegram(env, sleeps):
    tg = Telegram()
    with tg.client() as client:
        assert deliver(sample(), client, env=env) is False
    assert tg.calls == []


@pytest.mark.parametrize("tg", [Telegram(chat_type="group"), Telegram(chat_id="434343"),
                                Telegram().on("getChat", (401, {"ok": False, "error_code": 401})),
                                Telegram().on("getChat", (200, "not json")),
                                Telegram().on("getChat", (200, {"ok": True, "result": "odd"}))])
def test_deliver_sends_nothing_unless_getchat_proves_the_private_owner_chat(tg, sleeps):
    with tg.client() as client:
        assert deliver(sample(), client, env=ENV) is False
    assert tg.methods() == ["getChat"]


def test_deliver_honours_one_retry_after_of_at_most_30_seconds(sleeps):
    limited = (429, {"ok": False, "error_code": 429, "description": "Too Many Requests: retry after 3",
                     "parameters": {"retry_after": 3}})
    tg = Telegram().on("sendMessage", limited)
    with tg.client() as client:
        assert deliver(sample(chart=None), client, env=ENV) is True
    assert tg.methods() == ["getChat", "sendMessage", "sendMessage", "sendMessage"]
    assert 3 in sleeps


def test_deliver_does_not_wait_longer_than_30_seconds_or_retry_twice(sleeps):
    too_long = (429, {"ok": False, "error_code": 429, "parameters": {"retry_after": 31}})
    again = (429, {"ok": False, "error_code": 429, "parameters": {"retry_after": 2}})
    tg = Telegram().on("sendMessage", too_long, again, again)
    with tg.client() as client:
        assert deliver(sample(chart=None), client, env=ENV) is False
    assert 31 not in sleeps and sleeps.count(2) == 1
    assert tg.methods() == ["getChat", "sendMessage", "sendMessage", "sendMessage"]   # the second part was tried


def test_a_failed_chart_still_sends_the_text_with_a_note(sleeps):
    tg = Telegram().on("sendPhoto", (400, {"ok": False, "error_code": 400, "description": "bad photo"}))
    with tg.client() as client:
        assert deliver(sample(), client, env=ENV) is True
    first = tg.messages()[0]["text"]
    assert "chart unavailable" in first.lower() and len(first) <= 4000 and tags_ok(first)
    assert first.startswith(sample().parts[0])


@pytest.mark.parametrize("answer", [(200, {"ok": True, "result": {"chat": {"id": 434343}}}),
                                    (200, {"ok": False}), (200, "not json"), (500, {"ok": False}),
                                    (200, {"ok": True, "result": None})])
def test_a_part_counts_only_when_confirmed_from_the_owner_chat(answer, sleeps):
    tg = Telegram().on("sendMessage", answer)
    with tg.client() as client:
        assert deliver(sample(chart=None), client, env=ENV) is False
    assert tg.methods().count("sendMessage") == 2                       # the other part still went


def test_a_failing_part_is_logged_never_raised_and_the_token_never_leaks(caplog, sleeps):
    caplog.set_level(logging.DEBUG)

    def unreachable(request):
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    tg = Telegram().on("sendMessage", unreachable, unreachable).on("sendPhoto", unreachable)
    with tg.client() as client:
        result = deliver(sample(), client, env=ENV)
    assert result is False
    assert TOKEN not in caplog.text
    assert "not confirmed" in caplog.text


def test_telegrams_own_reason_is_logged_cleaned_and_without_the_token(caplog, sleeps):
    caplog.set_level(logging.DEBUG)
    said = {"ok": False, "error_code": 400,
            "description": f"Bad Request: can't parse entities\x1b[31m at bot{TOKEN}"}
    tg = Telegram().on("sendMessage", (400, said))
    with tg.client() as client:
        assert deliver(sample(chart=None), client, env=ENV) is False
    assert "HTTP 400: Bad Request: can't parse entities" in caplog.text
    assert TOKEN not in caplog.text and "\x1b" not in caplog.text


@pytest.mark.parametrize("description", [f"Unauthorized: token {TOKEN} was rejected",
                                         "Bad Request: " + "x" * 95 + TOKEN])
def test_a_token_given_only_in_env_never_reaches_the_log(caplog, sleeps, description):
    """The token lives in the env passed to deliver (not in os.environ here): a reply that echoes it, bare
    or cut short by the length limit, must still be logged without it."""
    caplog.set_level(logging.DEBUG)
    tg = Telegram().on("sendMessage", (400, {"ok": False, "error_code": 400, "description": description}))
    with tg.client() as client:
        assert deliver(sample(chart=None), client, env=ENV) is False
    assert "HTTP 400" in caplog.text
    assert TOKEN[:10] not in caplog.text


def test_deliver_with_a_broken_client_returns_false():
    assert deliver(sample(), None, env=ENV) is False
    assert deliver("not a report", None, env=ENV) is False
