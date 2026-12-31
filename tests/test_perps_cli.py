"""The perps command line (docs/PERPS_SPEC.md 6.21: CLI, entry point, compare), offline and deterministic.

Every file goes under tmp_path; nothing is written under the repository's data/. The network is replaced:
the engine by a fake, the venues by fake sources with a fake websocket connect, data.binance.vision by an
httpx.MockTransport. The synthetic history is the same smooth made-up path the backtester tests write (its
helpers are copied here, since test files stand alone). Every number is made up.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
import yaml

import ctmc.env
from ctmc.perps import cli, history
from ctmc.perps.config import PERPS_DEFAULTS
from ctmc.perps.feeds.base import Blocked, FeedError
from ctmc.perps.flow_book import FlowBook
from ctmc.perps.models import TF_SECONDS, Bar, ClosedTrade, FeedStatus
from ctmc.perps.store import PerpsStore

REPO = Path(__file__).resolve().parents[1]


def _utc(y: int, mo: int, d: int, h: int = 0, mi: int = 0) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp())


@pytest.fixture
def cfg(tmp_path) -> Path:
    """A config.yaml with a short warm-up and two books, so a backtest stays small."""
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"perps": {"symbols": ["BTC", "ETH", "SOL"],
                                              "backtest": {"warmup_days": WARMUP}}}))
    return path


@pytest.fixture(autouse=True)
def _no_dotenv(monkeypatch):
    monkeypatch.setattr(cli, "_load_dotenv", lambda *a, **k: None)


def _main(cfg: Path, *args: str) -> int:
    return cli.main(["--config", str(cfg), *args])


# --------------------------------------------------------------------------------------------- #
# parsing

@pytest.mark.parametrize("argv,checks", [
    (["run"], {"cmd": "run", "minutes": None, "data_dir": "data", "no_alerts": False, "live": False}),
    (["run", "--minutes", "10", "--data-dir", "/tmp/x", "--no-alerts"],
     {"minutes": 10.0, "data_dir": "/tmp/x", "no_alerts": True}),
    (["status"], {"cmd": "status", "probe": False, "timeout": 15.0}),
    (["status", "--probe", "--timeout", "3"], {"probe": True, "timeout": 3.0}),
    (["report", "--days", "7"], {"cmd": "report", "days": 7.0}),
    (["report"], {"days": 30.0}),
    (["download", "--symbols", "BTC,ETH", "--start", "2025-01-01", "--end", "2025-02-01", "--dest", "d"],
     {"cmd": "download", "symbols": "BTC,ETH", "start": "2025-01-01", "end": "2025-02-01", "dest": "d",
      "warmup_days": None, "no_verify": False}),
    (["backtest", "--data", "d", "--start", "2025-01-01", "--end", "2025-02-01", "--books", "base,loose",
      "--out", "o", "--check", "--force"],
     {"cmd": "backtest", "books": "base,loose", "out": "o", "check": True, "force": True}),
    (["parity"], {"cmd": "parity", "days": 7.0}),
    (["parity", "--days", "3"], {"days": 3.0}),
    (["compare", "--mine", "x.csv", "--days", "14", "--tz", "America/New_York"],
     {"cmd": "compare", "mine": "x.csv", "days": 14.0, "tz": "America/New_York"}),
])
def test_every_subcommand_parses(argv, checks):
    a = cli.build_parser().parse_args(argv)
    for key, value in checks.items():
        assert getattr(a, key) == value, key


@pytest.mark.parametrize("argv", [["download", "--start", "2025-01-01"], ["backtest", "--data", "d"],
                                  ["compare"], ["nope"], []])
def test_missing_arguments_are_usage_errors(argv):
    with pytest.raises(SystemExit) as e:
        cli.build_parser().parse_args(argv)
    assert e.value.code == 2


def test_dates_are_utc_and_the_end_is_exclusive():
    assert cli.parse_when("2025-03-05") == _utc(2025, 3, 5)
    assert cli.parse_when("2025-03-05T23:00") == _utc(2025, 3, 5, 23)
    assert cli.parse_when("2025-03-05T23:00+01:00") == _utc(2025, 3, 5, 22)
    s, e = cli._span("2025-01-01", "2025-02-01")
    assert [d.isoformat() for d in cli._days(s, e)] == ["2025-01-01", "2025-01-31"]
    with pytest.raises(cli._Refused):
        cli._span("2025-02-01", "2025-02-01")
    with pytest.raises(cli._Refused):
        cli.parse_when("tomorrow")


def test_an_invalid_config_is_refused_with_the_setting_name(tmp_path, capsys):
    bad = tmp_path / "bad.yaml"
    bad.write_text(yaml.safe_dump({"perps": {"stale_after_s": {"liquidations": 60}}}))
    assert _main(bad, "status", "--data-dir", str(tmp_path)) == 2
    assert "stale_after_s.liquidations is unknown" in capsys.readouterr().out
    bad.write_text(yaml.safe_dump({"perps": {"blocked_retry_hours": 6}}))
    assert _main(bad, "status", "--data-dir", str(tmp_path)) == 2
    assert "blocked_retry_hours is unknown" in capsys.readouterr().out


def test_the_shipped_config_validates_and_keeps_the_desk_paper_and_on():
    pcfg = cli.load_pcfg(REPO / "config.yaml")
    assert pcfg["enabled"] is True and pcfg["symbols"] == ["BTC", "ETH", "SOL", "DOGE", "kPEPE", "WIF",
                                                            "FARTCOIN", "TRUMP", "HYPE", "ZEC", "XRP", "NEAR",
                                                            "PUMP", "ENA", "ONDO", "WLD"]
    assert "liquidations" not in pcfg["stale_after_s"] and "blocked_retry_hours" not in pcfg
    assert pcfg["sources"]["bars"][-1] == "hyperliquid"          # the venue a US region can reach
    text = (REPO / "config.yaml").read_text()
    perps = text[text.index("\nperps:"):]
    assert not re.search(r"(?i)(token|secret|api_key|password)\s*:", perps)


# --------------------------------------------------------------------------------------------- #
# perps run

class FakeEngine:
    def __init__(self):
        self.stopped = False
        self.ran = False

    def stop(self):
        self.stopped = True

    async def run(self):
        self.ran = True
        while not self.stopped:
            await asyncio.sleep(0.005)


def test_run_refuses_live_before_building_anything(cfg, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "build_engine", lambda *a, **k: pytest.fail("built an engine"))
    for flag in ("--live", "--i-understand-the-risk"):
        assert _main(cfg, "run", flag, "--data-dir", str(tmp_path / "d")) == 2
        assert "paper only" in capsys.readouterr().out
    assert not (tmp_path / "d").exists()


def test_run_drives_the_engine_stops_after_minutes_and_closes_everything(cfg, tmp_path, monkeypatch, capsys):
    engine, closed, seen = FakeEngine(), [], {}

    async def aclose():
        closed.append("http")

    def build(pcfg, data_dir, *, alerts_on, env=os.environ):
        seen.update(data_dir=Path(data_dir), alerts_on=alerts_on, symbols=pcfg["symbols"])
        return engine, [lambda: closed.append("store"), aclose]

    monkeypatch.setattr(cli, "build_engine", build)
    data = tmp_path / "smoke"
    t0 = time.monotonic()
    assert _main(cfg, "run", "--minutes", "0.001", "--data-dir", str(data), "--no-alerts") == 0
    assert time.monotonic() - t0 < 5
    assert engine.ran and engine.stopped and closed == ["store", "http"]
    assert seen == {"data_dir": data, "alerts_on": False, "symbols": ["BTC", "ETH", "SOL"]}
    assert (data / "perps-runner.sqlite").exists()
    assert "stopped" in capsys.readouterr().out
    for bad in ("0", "-1", "nan"):
        assert _main(cfg, "run", "--minutes", bad, "--data-dir", str(data)) == 2


def test_a_disabled_desk_runs_for_real_writes_its_heartbeat_and_stops_on_time(tmp_path, capsys):
    """The real build_engine and PerpsEngine, offline: with perps off the engine never starts the hub."""
    off = tmp_path / "off.yaml"
    off.write_text("perps: false\n")
    data = tmp_path / "d"
    t0 = time.monotonic()
    assert cli.main(["--config", str(off), "run", "--minutes", "0.001", "--data-dir", str(data), "--no-alerts"]) == 0
    assert time.monotonic() - t0 < 10
    st = PerpsStore(data / "perps.sqlite", readonly=True)
    try:
        health = st.get("perps_health")
    finally:
        st.close()
    assert health["disabled"] is True and health["paper"] is True
    assert "stopped" in capsys.readouterr().out


def test_a_second_runner_on_the_same_data_dir_is_refused(cfg, tmp_path, monkeypatch, capsys):
    lock = tmp_path / "d" / "perps-runner.sqlite"
    monkeypatch.setattr(cli, "build_engine", lambda *a, **k: pytest.fail("a second runner started"))
    with cli.runner_lock(lock):
        with pytest.raises(cli.RunnerBusy):
            with cli.runner_lock(lock):
                pass
        assert _main(cfg, "run", "--data-dir", str(tmp_path / "d")) == 1
        assert "another perps runner" in capsys.readouterr().out
    with cli.runner_lock(lock):                    # released when the first one ended
        pass


def test_a_store_error_stops_the_run_with_its_message(cfg, tmp_path, monkeypatch, capsys):
    from ctmc.perps.models import StoreError

    def build(*a, **k):
        raise StoreError("data/perps.sqlite was written by another schema version; nothing was changed")
    monkeypatch.setattr(cli, "build_engine", build)
    assert _main(cfg, "run", "--data-dir", str(tmp_path)) == 1
    assert "another schema version" in capsys.readouterr().out


def test_the_real_engine_is_wired_paper_only_and_refuses_ctmc_perps_live(tmp_path):
    pcfg = cli.load_pcfg(REPO / "config.yaml")
    engine, closers = cli.build_engine(pcfg, tmp_path, alerts_on=False, env={})
    try:
        assert engine.hub is not None and engine.news is not None and engine.poly is not None
        assert engine.notify is None and engine.movers is None and engine.alerts_on is False
        assert Path(engine.store.path).parent == tmp_path and engine.parity_path == tmp_path.resolve() / "perps-parity.json"
    finally:
        for close in closers:
            res = close()
            if asyncio.iscoroutine(res):
                asyncio.run(res)
    engine, closers = cli.build_engine(pcfg, tmp_path, alerts_on=True,
                                       env={"TELEGRAM_BOT_TOKEN": "1:x", "TELEGRAM_OWNER_ID": "1",
                                            "TELEGRAM_CHAT_ID": "1"})
    try:
        assert engine.alerts_on is True and callable(engine.notify) and callable(engine.movers)
    finally:
        for close in closers:
            res = close()
            if asyncio.iscoroutine(res):
                asyncio.run(res)
    with pytest.raises(ValueError, match="paper only"):
        cli.build_engine(pcfg, tmp_path, alerts_on=False, env={"CTMC_PERPS_LIVE": "1"})


def test_the_flow_account_is_built_only_when_it_is_switched_on(tmp_path):
    from ctmc.perps.config import perps_section_config
    for on in (False, True):
        engine, closers = cli.build_engine(perps_section_config({"flow": {"enabled": on}}), tmp_path / str(on),
                                           alerts_on=False, env={})
        try:
            assert (engine.flow is not None) is on
            if on:
                assert engine.flow.store is engine.store and engine.flow.source.name == "hyperliquid"
                assert engine.flow.source.http is engine.hub.http and engine.flow.book.equity({}) == 2500.0
        finally:
            for close in closers:
                res = close()
                if asyncio.iscoroutine(res):
                    asyncio.run(res)


# --------------------------------------------------------------------------------------------- #
# status and report on a store under tmp_path

NOW = time.time()


def _trade(book, pid, sym, reason, net, r, closed, opened=None, piece=0):
    return ClosedTrade(id=pid, variant=book, symbol=sym, side="long", opened_at=opened or closed - 3600,
                       closed_at=closed, entry=100.0, exit=101.0, qty=1.0, leverage=10, margin=100.0,
                       gross=net + 1.0, fees=1.0, funding=0.0, net=net, r_multiple=r, reason=reason, piece=piece,
                       meta={"r_usd": 15.0, "cost_usd": 1.0, "notional": 1000.0})


def _desk_store(path: Path, *, health: bool = True) -> None:
    st = PerpsStore(path)
    if health:
        st.put("perps_health", {
            "ts": time.time() - 5, "version": "abc1234", "started_at": NOW - 7200, "paper": True, "disabled": False,
            "venue": "hyperliquid",
            "books": {"base": {"equity": 1012.5, "open": 1, "open_risk": 15.0, "day_net": 12.5, "paused": "",
                               "trades": 3}},
            "market": {"BTC": {"price": 90000.0, "chg_1h": 0.004, "chg_24h": -0.012, "funding_8h": 0.0001,
                               "regime": "trend", "readiness": ["1w trend 98/105 bars"]}},
            "feeds": [{"source": "hyperliquid", "kind": "trades", "symbol": "BTC", "ok": True, "age_s": 2,
                       "detail": ""},
                      {"source": "binance", "kind": "candles", "symbol": "", "ok": False, "age_s": None,
                       "detail": "binance: blocked in this region (HTTP 451)"}],
            "blocked": ["binance"], "errors_1h": 0, "loop_lag_ms": 3, "decisions_1h": 36, "cpu_pct_1h": 2.5,
            "rss_mb": 120, "parity": {"ts": NOW - 3600, "agreement": 0.97}})
    st.put("perps_starts", [NOW - 86400, NOW - 7200])
    st.set_feed_status(FeedStatus("okx", "liquidations", True, NOW - 30, ""))
    rows = [_trade("base", "p1", "BTC", "stop_initial", -15.0, -1.0, NOW - 5000),
            _trade("base", "p2", "ETH", "take_profit", 30.0, 2.0, NOW - 4000),
            _trade("base", "p3", "SOL", "liquidation", -14.0, -0.93, NOW - 3000),
            _trade("loose", "p4", "BTC", "stop_trail", 5.0, 0.33, NOW - 2000),
            _trade("base", "old", "BTC", "stop_initial", -15.0, -1.0, NOW - 40 * 86400)]
    for t in rows:
        st.close_position(t, {"id": f"f-{t.id}", "ts": t.closed_at, "variant": t.variant, "symbol": t.symbol,
                              "side": "short", "kind": "close", "px": t.exit, "qty": t.qty, "fee": 0.5,
                              "reason": t.reason})
    st.close()


def test_status_reads_the_heartbeat_books_feeds_and_starts(cfg, tmp_path, capsys):
    _desk_store(tmp_path / "perps.sqlite")
    assert _main(cfg, "status", "--data-dir", str(tmp_path)) == 0
    out = capsys.readouterr().out
    assert "fresh" in out and "abc1234" in out and "hyperliquid" in out
    assert "$1,012.50" in out and "+$12.50" in out
    assert "1w trend 98/105 bars" in out and "+0.4%" in out
    assert "blocked in this region (HTTP 451)" in out and "Blocked for this run" in out and "binance" in out
    assert "Parity: 97%" in out and "Starts recorded: 2" in out
    assert "(paper only)" in out


def test_status_names_the_setup_and_the_books_that_open_nothing_new(cfg, tmp_path, capsys):
    path = tmp_path / "perps.sqlite"
    st = PerpsStore(path)
    book = {"equity": 1000.0, "open": 0, "open_risk": 0.0, "day_net": 0.0, "paused": "", "trades": 0}
    st.put("perps_health", {"ts": time.time() - 5, "version": "abc1234", "paper": True, "started_at": NOW - 60,
                            "setup": "07 Long holds only", "setup_since": _utc(2026, 12, 27, 18, 45),
                            "books": {"base": {**book, "opens": False}, "swing": {**book, "opens": True},
                                      "night": {**book, "opens": False, "paused": "daily loss limit"}}})
    st.close()
    assert _main(cfg, "status", "--data-dir", str(tmp_path)) == 0
    lines = [x.strip() for x in capsys.readouterr().out.splitlines()]
    assert "setup 07 Long holds only, running since Sun Dec 27 10:45 PST" in lines
    ends = {x.split()[0]: re.split(r"\s{2,}", x)[-1] for x in lines if x.split()[:1] and x.split()[0] in
            ("base", "swing", "night")}
    assert ends == {"base": "off: opens nothing new", "swing": "-",
                    "night": "off: opens nothing new; daily loss limit"}


def test_status_says_when_the_heartbeat_is_stale_or_missing(cfg, tmp_path, capsys):
    path = tmp_path / "perps.sqlite"
    _desk_store(path, health=False)
    assert _main(cfg, "status", "--data-dir", str(tmp_path)) == 0
    out = capsys.readouterr().out
    assert "Heartbeat: none yet" in out and "okx" in out          # the stored feed rows are the fallback
    st = PerpsStore(path)
    st.put("perps_health", {"ts": NOW - 600, "paper": True})
    st.close()
    assert _main(cfg, "status", "--data-dir", str(tmp_path)) == 0
    assert "STALE" in capsys.readouterr().out


def test_status_without_a_store_explains_and_fails(cfg, tmp_path, capsys):
    assert _main(cfg, "status", "--data-dir", str(tmp_path / "nothing")) == 1
    assert "no perps store" in capsys.readouterr().out
    assert not (tmp_path / "nothing").exists()


def test_report_shows_each_book_in_r_and_how_the_losers_ended(cfg, tmp_path, capsys):
    _desk_store(tmp_path / "perps.sqlite")
    assert _main(cfg, "report", "--days", "7", "--data-dir", str(tmp_path)) == 0
    out = capsys.readouterr().out
    base = next(line for line in out.splitlines() if line.startswith("base "))
    assert " 3 " in base and "1/2" in base                         # the 40-day-old trade is outside the window
    assert "too early" in base.lower()
    assert "How the losers ended" in out
    assert "base: 2 losers of 3 positions · stop hit 1" in out and "liquidated 1" in out
    assert _main(cfg, "report", "--days", "0", "--data-dir", str(tmp_path)) == 2


def test_report_can_cover_exactly_one_setups_dates(cfg, tmp_path, capsys):
    from datetime import datetime, timezone
    _desk_store(tmp_path / "perps.sqlite")
    utc = lambda ts: datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    where = ("--data-dir", str(tmp_path))
    assert _main(cfg, "report", "--start", utc(NOW - 4500), "--end", utc(NOW - 3500), *where) == 0
    out = capsys.readouterr().out
    base = next(line for line in out.splitlines() if line.startswith("base "))
    assert " 1 " in base and "1/0" in base and "the last" not in out.splitlines()[0]     # only p2 closed in between
    assert _main(cfg, "report", "--end", utc(NOW), *where) == 2
    assert _main(cfg, "report", "--start", utc(NOW), "--end", utc(NOW - 60), *where) == 2


def test_report_shows_the_books_of_the_telegram_report_day_by_day(tmp_path, capsys):
    """What each day really did, in the owner's time zone: closed trades, and the account with open trades counted
    and added paper money kept apart. Only for the books whose trades Telegram gets."""
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"perps": {"symbols": ["BTC", "ETH", "SOL"], "risk": {"refill_below_usd": 850.0},
                                             "alerts": {"trade_books": ["base", "swing"]}}}))
    mid = _utc(2026, 12, 23, 8)                                            # midnight in Los Angeles
    st = PerpsStore(tmp_path / "perps.sqlite")
    for t in (_trade("base", "old", "BTC", "stop_initial", -5.0, -0.3, mid - 7200),        # before the window
              _trade("base", "p1", "BTC", "stop_initial", -30.0, -1.0, mid + 3600),
              _trade("base", "p2", "ETH", "take_profit", 10.0, 0.5, mid + 82800),
              _trade("base", "p3", "SOL", "liquidation", -140.0, -1.0, mid + 86400 + 60),  # under 850: refilled
              _trade("loose", "p4", "BTC", "stop_trail", 5.0, 0.3, mid + 7200)):
        st.close_position(t, {"id": f"f-{t.id}", "ts": t.closed_at, "variant": t.variant, "symbol": t.symbol,
                              "side": "short", "kind": "close", "px": t.exit, "qty": t.qty, "fee": 0.5,
                              "reason": t.reason})
    for ts, equity in ((mid - 300, 995.0), (mid + 80000, 965.0), (mid + 86400 + 300, 1840.0), (mid + 5 * 86400, 1.0)):
        st.record_equity(ts, "base", equity, 0.0, 0.0, 0)
    st.close()
    where = ("--data-dir", str(tmp_path))
    assert _main(cfg, "report", "--start", "2026-12-23T08:00", "--end", "2026-12-25T08:00", *where) == 0
    out = capsys.readouterr().out
    lines = [x.strip() for x in out.splitlines()]
    at = lines.index("base day by day (America/Los_Angeles; closed trades after costs, the account at the end of the day)")
    assert [re.split(r"\s{2,}", x) for x in lines[at + 1:at + 6]] == [
        ["day", "closed", "won", "net", "account", "change"], ["-" * n for n in (10, 6, 3, 8, 9, 8)],
        ["Wed Dec 23", "2", "1", "-$20.00", "$965.00", "-$30.00"],
        ["Thu Dec 24", "1", "0", "-$140.00", "$1,840.00", "-$125.00"],     # 1840 - 965 - 1000 of paper money
        ["all", "3", "1", "-$160.00", "$1,840.00", "-$155.00"]]
    assert lines[at + 6:at + 8] == [
        "Days up: 0 of 2 by closed trades, 0 of 2 by the account (open trades counted).",
        "Paper money added, not a result: $1,000.00 on Thu Dec 24 00:01 PST."]
    assert "swing day by day" not in out and "loose day by day" not in out     # nothing happened / not in Telegram


def _buyers_account(path: Path, mid: float) -> None:
    """Two days of the "follow the buyers" account: four trades opened on the first morning, one closed and one cut
    back on the second."""
    st = PerpsStore(path)
    book = FlowBook(st, PERPS_DEFAULTS["flow"], fee_rate=0.00045)
    st.record_equity(mid + 6 * 3600, "flow", 2500.0, 0.0, 0.0, 0)
    for coin, side, usd, px in (("HYPE", "long", 300.0, 60.0), ("ZEC", "long", 260.0, 520.0),
                                ("WIF", "short", 240.0, 0.30), ("kPEPE", "short", 200.0, 0.01)):
        book.open(coin, side, usd, px, mid + 7 * 3600, share=0.1, max_leverage=5.0, score=0.95, day=20_809)
    st.record_equity(mid + 20 * 3600, "flow", 2512.0, 0.0, 12.0, 4)
    book.close("ZEC", 540.0, mid + 86400 + 7 * 3600, "rank_left")
    book.cut("WIF", 120.0, 0.24, mid + 86400 + 9 * 3600, "cut_back")
    st.record_equity(mid + 86400 + 20 * 3600, "flow", 2530.0, 0.0, 30.0, 3)
    st.close()


def test_report_lists_the_buyers_account_day_by_day_and_trade_by_trade(cfg, tmp_path, capsys):
    """The deploy log is the only look at the VM: with its trades listed they can be checked against the rules."""
    mid = _utc(2026, 12, 23, 8)                                            # midnight in Los Angeles
    _buyers_account(tmp_path / "perps.sqlite", mid)
    where = ("--data-dir", str(tmp_path))
    assert _main(cfg, "report", "--start", "2026-12-23T08:00", "--end", "2026-12-25T08:00", *where) == 0
    out = capsys.readouterr().out
    lines = [x.strip() for x in out.splitlines()]
    row = next(re.split(r"\s{2,}", x) for x in lines if x.startswith("flow "))
    assert row[:3] == ["flow", "1", "1/0"] and row[6] == "+$9.76"                           # ZEC: 260 x 20/520 less fees
    at = next(i for i, x in enumerate(lines) if x.startswith("flow day by day"))
    assert [re.split(r"\s{2,}", x)[-2:] for x in lines[at + 3:at + 6]] == [
        ["$2,512.00", "+$12.00"], ["$2,530.00", "+$18.00"], ["$2,530.00", "+$30.00"]]
    at = lines.index("flow trades closed")
    assert [re.split(r"\s{2,}", x) for x in (lines[at + 1], *lines[at + 3:at + 5])] == [
        ["coin", "side", "opened", "closed", "entry", "exit", "size", "net", "why"],
        ["ZEC", "long", "Wed Dec 23 07:00 PST", "Thu Dec 24 07:00 PST", "520", "540", "$260.00", "+$9.76", "rank_left"],
        ["WIF", "short", "Wed Dec 23 07:00 PST", "Thu Dec 24 09:00 PST", "0.3", "0.24", "$150.00", "+$29.88",
         "cut_back"]]
    at = lines.index("flow trades open")
    assert [re.split(r"\s{2,}", x) for x in (lines[at + 1], *lines[at + 3:at + 6])] == [
        ["coin", "side", "opened", "entry", "size", "fees and funding"],
        ["HYPE", "long", "Wed Dec 23 07:00 PST", "60", "$300.00", "$0.14"],
        ["WIF", "short", "Wed Dec 23 07:00 PST", "0.3", "$90.00", "$0.04"],
        ["kPEPE", "short", "Wed Dec 23 07:00 PST", "0.01", "$200.00", "$0.09"]]


def test_report_tells_the_buyers_accounts_new_paper_money_from_its_result(cfg, tmp_path, capsys):
    mid = _utc(2026, 12, 23, 8)
    _buyers_account(tmp_path / "perps.sqlite", mid)
    st = PerpsStore(tmp_path / "perps.sqlite")
    st.put("flow_refills", [[mid + 86400 + 21 * 3600, 2500.0]])
    st.record_equity(mid + 86400 + 22 * 3600, "flow", 3400.0, 0.0, -1600.0, 3)
    st.close()
    assert _main(cfg, "report", "--start", "2026-12-23T08:00", "--end", "2026-12-25T08:00",
                 "--data-dir", str(tmp_path)) == 0
    lines = [x.strip() for x in capsys.readouterr().out.splitlines()]
    at = next(i for i, x in enumerate(lines) if x.startswith("flow day by day"))
    assert [re.split(r"\s{2,}", x)[-2:] for x in lines[at + 3:at + 6]] == [
        ["$2,512.00", "+$12.00"], ["$3,400.00", "-$1,612.00"], ["$3,400.00", "-$1,600.00"]]
    assert "Paper money added, not a result: $2,500.00 on Thu Dec 24 21:00 PST." in lines


def test_report_leaves_the_buyers_account_out_of_a_time_it_did_not_run(cfg, tmp_path, capsys):
    mid = _utc(2026, 12, 23, 8)
    _buyers_account(tmp_path / "perps.sqlite", mid)
    assert _main(cfg, "report", "--start", "2026-12-20T08:00", "--end", "2026-12-23T08:00",
                 "--data-dir", str(tmp_path)) == 0
    assert "flow" not in capsys.readouterr().out.replace("Open now: flow 3", "")


def test_status_shows_the_buyers_account_under_the_books(cfg, tmp_path, capsys):
    path = tmp_path / "perps.sqlite"
    _buyers_account(path, NOW - 2 * 86400)
    st = PerpsStore(path)
    beat = {"ts": time.time() - 5, "version": "abc1234", "paper": True, "started_at": NOW - 60,
            "books": {"base": {"equity": 1000.0, "open": 0, "open_risk": 0.0, "day_net": 0.0, "trades": 0}},
            "market": {"BTC": {"price": 90000.0}},
            "flow": {"equity": 2612.4, "made": 112.4, "open": 3, "marks": {}, "ranked": 20_813, "traded": 20_813,
                     "late": False, "next": _utc(2026, 12, 29, 15)}}
    st.put("perps_health", beat)
    st.close()
    where = ("--data-dir", str(tmp_path))
    assert _main(cfg, "status", *where) == 0
    out = capsys.readouterr().out
    line = "Follow the buyers: equity $2,612.40 · made +$112.40 · 3 open · next trades Tue Dec 29 07:00 PST"
    assert line in out.splitlines() and out.index("Books") < out.index(line) < out.index("Market")
    assert "flow HYPE long entry 60 no stop · 3x" in out and "n/a ()" not in out
    st = PerpsStore(path)
    st.put("perps_health", beat | {"flow": beat["flow"] | {"late": True}})
    st.close()
    assert _main(cfg, "status", *where) == 0
    assert "3 open · today's trades are LATE, waiting for Binance's numbers" in capsys.readouterr().out


# --------------------------------------------------------------------------------------------- #
# a setup that starts from nothing (perps.fresh_start)

def _close_all(closers) -> None:
    for close in closers:
        res = close()
        if asyncio.iscoroutine(res):
            asyncio.run(res)


def _used_desk(data_dir: Path) -> tuple[int, int]:
    """A desk some days in: the short-term book is down $14, the buyers' account holds three trades. Returns how
    many closed trades and open positions its store holds."""
    _desk_store(data_dir / "perps.sqlite")
    _buyers_account(data_dir / "perps.sqlite", NOW - 2 * 86400)
    st = PerpsStore(data_dir / "perps.sqlite")
    try:
        st.put_many({"flow_state": {"traded": 20_818, "told": 20_818},                       # the desk's own note
                     "flow_usd": {"HYPE": [[20_818, 4e8]]}, "perps_venue": "hyperliquid"})    # the market's
        st.save_bars("BTC", "1m", [Bar(int(NOW) // 60 * 60 - 120, 9e4, 9e4, 9e4, 9e4, 1.0, src="hyperliquid")])
        return len(st.trades()), len(st.positions())
    finally:
        st.close()


def _accounts(engine, pcfg) -> tuple[float, float | None, int]:
    """The short-term book's closed result, and the buyers' account with its open trades at their entry prices,
    as the engine's own books read them from its store."""
    from ctmc.perps.book import Book
    from ctmc.perps.config import variant_config
    base = Book(variant_config(pcfg, "base"), pcfg, store=engine.store, clock=time.time)
    flow = engine.flow.book
    return base.broker.realized, flow.equity({c: pos.entry for c, pos in flow.positions.items()}), len(flow.positions)


def test_without_a_fresh_start_the_accounts_carry_their_record_into_the_next_start(tmp_path):
    from ctmc.perps.config import perps_section_config
    counts = _used_desk(tmp_path)
    pcfg = perps_section_config({"flow": {"enabled": True}})
    engine, closers = cli.build_engine(pcfg, tmp_path, alerts_on=False, env={})
    try:
        realized, flow_equity, flow_open = _accounts(engine, pcfg)
        assert realized == pytest.approx(-14.0) and flow_open == 3 and flow_equity != 2500.0
        assert engine.flow.state == {"traded": 20_818, "told": 20_818}
        assert (len(engine.store.trades()), len(engine.store.positions())) == counts
        assert engine.store.get("perps_fresh_start") is None and not (tmp_path / "perps-archive").exists()
    finally:
        _close_all(closers)


def test_a_new_fresh_start_puts_the_record_away_before_any_account_reads_it(tmp_path):
    from ctmc.perps.config import perps_section_config
    counts = _used_desk(tmp_path)
    pcfg = perps_section_config({"fresh_start": "08", "flow": {"enabled": True}})
    engine, closers = cli.build_engine(pcfg, tmp_path, alerts_on=False, env={})
    try:
        store = engine.store
        assert _accounts(engine, pcfg) == (0.0, 2500.0, 0)             # no gain, no loss, nothing open
        assert store.trades() == [] and store.positions() == [] and store.get("perps_starts") is None
        assert engine.flow.state == {"traded": None, "told": None}     # the buyers' desk is at its first day again
        # what the market left is still there: the candles, their venue, the dollars each coin traded
        assert len(store.bars("BTC", "1m")) == 1 and store.get("perps_venue") == "hyperliquid"
        assert engine.flow.usd == {"HYPE": [[20_818, 4e8]]}
        made = store.get("perps_fresh_start")
        assert (made["mark"], made["archive"]) == ("08", "perps-archive/before-08")
        assert (made["trades"], made["open"]) == counts and abs(made["at"] - time.time()) < 60
        # a trade of the new setup, then a restart under the same mark: it carries on
        t = _trade("base", "new", "BTC", "take_profit", 30.0, 2.0, time.time())
        store.close_position(t, {"id": "f-new", "ts": t.closed_at, "variant": "base", "symbol": "BTC",
                                 "side": "short", "kind": "close", "px": t.exit, "qty": t.qty, "fee": 0.5,
                                 "reason": t.reason})
    finally:
        _close_all(closers)
    old = PerpsStore(tmp_path / "perps-archive" / "before-08" / "perps.sqlite", readonly=True)
    try:
        assert (len(old.trades()), len(old.positions())) == counts and old.realized("base") == pytest.approx(-14.0)
    finally:
        old.close()
    engine, closers = cli.build_engine(pcfg, tmp_path, alerts_on=False, env={})
    try:
        assert _accounts(engine, pcfg) == (30.0, 2500.0, 0)
        assert sorted(x.name for x in (tmp_path / "perps-archive").iterdir()) == ["before-08"]
    finally:
        _close_all(closers)


def test_the_record_put_away_reads_with_the_ordinary_commands(cfg, tmp_path, capsys):
    from ctmc.perps.config import perps_section_config
    _used_desk(tmp_path)
    engine, closers = cli.build_engine(perps_section_config({"fresh_start": "08"}), tmp_path, alerts_on=False, env={})
    _close_all(closers)
    assert _main(cfg, "report", "--days", "7", "--data-dir", str(tmp_path / "perps-archive" / "before-08")) == 0
    out = capsys.readouterr().out
    base = next(line for line in out.splitlines() if line.startswith("base "))
    assert " 3 " in base and "1/2" in base and "base: 2 losers of 3 positions" in out
    assert _main(cfg, "report", "--days", "7", "--data-dir", str(tmp_path)) == 0
    assert "base: 2 losers" not in capsys.readouterr().out                      # the store itself holds none of it


def test_status_says_when_the_desk_started_fresh_and_where_the_record_went(cfg, tmp_path, capsys):
    st = PerpsStore(tmp_path / "perps.sqlite")
    st.put("perps_fresh_start", {"mark": "08", "at": _utc(2026, 12, 31, 23, 5), "archive": "perps-archive/before-08",
                                 "trades": 212, "open": 9})
    st.close()
    assert _main(cfg, "status", "--data-dir", str(tmp_path)) == 0
    lines = capsys.readouterr().out.splitlines()
    assert ("Fresh start 08: Thu Dec 31 15:05 PST. Every account began again at its starting money; the record "
            "before it (212 closed trades, 9 open positions) is kept in perps-archive/before-08") in lines
    assert lines.index(next(x for x in lines if x.startswith("Fresh start"))) < lines.index(
        next(x for x in lines if x.startswith("Heartbeat")))
    st = PerpsStore(tmp_path / "perps.sqlite")
    st.put("perps_fresh_start", {"mark": "08", "at": _utc(2026, 12, 31, 23, 5), "archive": None, "trades": 0,
                                 "open": 0})
    st.close()
    assert _main(cfg, "status", "--data-dir", str(tmp_path)) == 0
    assert "Fresh start 08: Thu Dec 31 15:05 PST, on a new store (there was no record to put away)" in \
        capsys.readouterr().out.splitlines()


def test_status_says_when_a_fresh_start_is_still_owed(tmp_path, capsys):
    """The setting asks for a start that could not be made: the status says so and why, until it is made."""
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"perps": {"fresh_start": "08"}}))
    st = PerpsStore(tmp_path / "perps.sqlite")
    st.put("perps_fresh_pending", {"mark": "08", "at": _utc(2026, 12, 31, 23, 5),
                                   "why": "too little disk for a copy of the record: 12 MB free, 310 MB needed"})
    st.close()
    assert _main(cfg, "status", "--data-dir", str(tmp_path)) == 0
    assert ("Fresh start 08: NOT MADE (too little disk for a copy of the record: 12 MB free, 310 MB needed, tried "
            "Thu Dec 31 15:05 PST). The accounts carry on as they were; the next start tries again"
            ) in capsys.readouterr().out.splitlines()
    cfg.write_text(yaml.safe_dump({"perps": {"fresh_start": "09"}}))            # another mark: that note is stale
    assert _main(cfg, "status", "--data-dir", str(tmp_path)) == 0
    assert "Fresh start" not in capsys.readouterr().out
    cfg.write_text(yaml.safe_dump({"perps": {}}))                               # no fresh start asked for
    assert _main(cfg, "status", "--data-dir", str(tmp_path)) == 0
    assert "Fresh start" not in capsys.readouterr().out


# --------------------------------------------------------------------------------------------- #
# download with a fake HTTP layer

def test_download_fetches_the_backtest_files_verifies_them_and_lists_the_missing(cfg, tmp_path, monkeypatch,
                                                                                 capsys):
    asked: list[str] = []
    real = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        asked.append(url)
        assert url.startswith(history.BASE)
        name = url.rsplit("/", 1)[-1]
        if "fundingRate" in url:                                   # say funding is not published yet
            return httpx.Response(404)
        body = f"zip of {name.removesuffix('.CHECKSUM')}".encode()
        if name.endswith(".CHECKSUM"):
            return httpx.Response(200, content=f"{hashlib.sha256(body).hexdigest()}  "
                                                f"{name.removesuffix('.CHECKSUM')}\n".encode())
        return httpx.Response(200, content=body)

    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    dest = tmp_path / "hist"
    rc = _main(cfg, "download", "--symbols", "btc", "--start", "2025-03-05", "--end", "2025-03-07",
               "--dest", str(dest), "--warmup-days", "2")
    assert rc == 0
    out = capsys.readouterr().out
    want = history.backtest_files("BTC", datetime(2025, 3, 5).date(), datetime(2025, 3, 6).date(), 2)
    funding = [rel for _, rel in want if "fundingRate" in rel]
    assert f"Not published (HTTP 404: not out yet, or before the listing): {len(funding)}" in out
    for _, rel in want:
        if "fundingRate" not in rel:
            assert (dest / rel).is_file() and (dest / (rel + ".sha256ok")).is_file()
    assert (dest / "daily/klines/BTCUSDT/1m/BTCUSDT-1m-2025-03-06.zip").is_file()
    assert not (dest / "daily/klines/BTCUSDT/1m/BTCUSDT-1m-2025-03-07.zip").exists()
    assert "perps backtest --data" in out
    n = len(asked)
    assert _main(cfg, "download", "--symbols", "BTC", "--start", "2025-03-05", "--end", "2025-03-07",
                 "--dest", str(dest), "--warmup-days", "2") == 0
    assert len(asked) - n == len(funding)          # verified files are not asked for again; a 404 checksum is
    assert _main(cfg, "download", "--symbols", "XYZ", "--start", "2025-03-05", "--end", "2025-03-07",
                 "--dest", str(dest)) == 2


def test_a_download_failure_is_reported_not_raised(cfg, tmp_path, monkeypatch, capsys):
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(lambda r: httpx.Response(403)), **kw))
    assert _main(cfg, "download", "--symbols", "BTC", "--start", "2025-03-05", "--end", "2025-03-06",
                 "--dest", str(tmp_path / "h"), "--warmup-days", "0") == 1
    assert "HTTP 403" in capsys.readouterr().out


# --------------------------------------------------------------------------------------------- #
# backtest on a tiny synthetic data dir (helpers copied from tests/test_perps_backtest.py)

SYMS = ("BTC", "ETH", "SOL")
WARMUP = 3
DAY0 = _utc(2025, 3, 5)
START = DAY0 + 23 * 3600
END = DAY0 + 25 * 3600
BASE_PX = {"BTC": 80000.0, "ETH": 2500.0, "SOL": 140.0}
RATE = 0.0001


def _price(sym: str, t: float) -> float:
    k = SYMS.index(sym)
    x = t / 60.0
    return BASE_PX[sym] * (1.0 + 0.03 * math.sin(x / 2900.0 + k) + 0.004 * math.sin(x / 37.0 + 2 * k)
                           + 0.0012 * math.sin(x / 5.3 + k))


def _bar(sym: str, t: int, step: int) -> Bar:
    pts = [_price(sym, t + step * i / 4.0) for i in range(5)]
    o, c = round(pts[0], 2), round(pts[-1], 2)
    h, lo = round(max(pts) * 1.0004, 2), round(min(pts) * 0.9996, 2)
    v = round(step / 60.0 * (20.0 + 8.0 * math.sin(t / 3600.0)), 4)
    buy = round(v * (0.5 + 0.1 * math.sin(t / 1800.0 + SYMS.index(sym))), 4)
    return Bar(t, o, h, lo, c, v, buy, int(step / 60) * 7, True, "binance")


def _row(b: Bar, step: int) -> str:
    return (f"{b.t * 1000},{b.o},{b.h},{b.l},{b.c},{b.v},{(b.t + step) * 1000 - 1},{round(b.v * b.c, 2)},"
            f"{b.n},{b.buy_v},{round(b.buy_v * b.c, 2)},0")


def _write_zip(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(path.name[:-4] + ".csv", "\n".join(lines) + "\n")
    path.with_name(path.name + ".sha256ok").write_text(hashlib.sha256(path.read_bytes()).hexdigest() + "\n")


def _period(rel: str) -> tuple[int, int]:
    parts = rel.rsplit("/", 1)[-1][:-4].split("-")
    if len(parts[-1]) == 2 and len(parts[-2]) == 4:
        y, m = int(parts[-2]), int(parts[-1])
        first = datetime(y, m, 1, tzinfo=timezone.utc)
        nxt = datetime(y + (m == 12), m % 12 + 1, 1, tzinfo=timezone.utc)
        return int(first.timestamp()), int(nxt.timestamp())
    y, m, d = int(parts[-3]), int(parts[-2]), int(parts[-1])
    first = int(datetime(y, m, d, tzinfo=timezone.utc).timestamp())
    return first, first + 86400


def write_history(root: Path, start: int = START, end: int = END, warmup: int = WARMUP) -> None:
    first_day = datetime.fromtimestamp(start, tz=timezone.utc).date()
    last_day = datetime.fromtimestamp(end - 1, tz=timezone.utc).date()
    for sym in SYMS:
        for _, rel in history.backtest_files(sym, first_day, last_day, warmup):
            lo, hi = _period(rel)
            parts = rel.split("/")
            if parts[1] == "klines":
                step = TF_SECONDS[parts[3]]
                _write_zip(root / rel, [_row(_bar(sym, t, step), step) for t in range(lo, hi, step)])
            elif parts[1] == "metrics":
                lines = ["create_time,symbol,sum_open_interest,sum_open_interest_value"]
                for t in range(lo, hi, 300):
                    stamp = datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                    oi = 1000.0 * (1 + SYMS.index(sym)) * (1 + 0.01 * math.sin(t / 7200.0))
                    lines.append(f"{stamp},{history.pair(sym)},{oi:.3f},{oi * BASE_PX[sym]:.2f}")
                _write_zip(root / rel, lines)
            elif parts[1] == "fundingRate":
                lines = ["calc_time,funding_interval_hours,last_funding_rate"]
                lines += [f"{t * 1000 + 3},8,{RATE}" for t in range(lo, hi, 8 * 3600)]
                _write_zip(root / rel, lines)


@pytest.fixture(scope="module")
def hist(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("history")
    write_history(root)
    return root


def test_backtest_writes_the_report_and_prints_the_losers_table(cfg, tmp_path, hist, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_mem_total_gib", lambda: 64.0)
    monkeypatch.setattr(cli, "_be_nice", lambda: pytest.fail("reniced without --force"))
    out = tmp_path / "report"
    rc = _main(cfg, "backtest", "--data", str(hist), "--start", "2025-03-05T23:00", "--end", "2025-03-06T01:00",
               "--books", "base,loose", "--out", str(out), "--check")
    assert rc == 0
    text = capsys.readouterr().out
    assert {p.name for p in out.iterdir()} >= {"summary.json", "report.md"}
    assert "How the losers ended" in text and "base:" in text and "loose:" in text
    summary = json.loads((out / "summary.json").read_text())
    assert set(summary["books"]) == {"base", "loose"} and summary["meta"]["check"]
    assert summary["meta"]["period"]["start_utc"].startswith("2025-03-05 23:00")


def test_backtest_refuses_a_small_machine_unless_forced_then_runs_at_nice_19(cfg, tmp_path, hist, monkeypatch,
                                                                             capsys):
    niced = []
    monkeypatch.setattr(cli, "_mem_total_gib", lambda: 0.95)
    monkeypatch.setattr(cli, "_be_nice", lambda: niced.append(19))
    args = ["backtest", "--data", str(hist), "--start", "2025-03-05T23:00", "--end", "2025-03-06T00:00",
            "--books", "base", "--out", str(tmp_path / "o")]
    assert _main(cfg, *args) == 2
    assert "0.95 GiB" in capsys.readouterr().out and not niced and not (tmp_path / "o").exists()
    assert _main(cfg, *args, "--force") == 0
    assert niced == [19] and (tmp_path / "o" / "report.md").exists()


def test_backtest_refuses_unknown_books_and_missing_data(cfg, tmp_path, hist, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_mem_total_gib", lambda: 64.0)
    assert _main(cfg, "backtest", "--data", str(hist), "--start", "2025-03-05", "--end", "2025-03-06",
                 "--books", "base,bogus") == 2
    assert "bogus" in capsys.readouterr().out
    assert _main(cfg, "backtest", "--data", str(tmp_path / "empty"), "--start", "2025-03-05T23:00",
                 "--end", "2025-03-06T00:00", "--books", "base", "--out", str(tmp_path / "o")) == 1
    assert "perps download" in capsys.readouterr().out


def test_mem_total_reads_proc_meminfo_or_is_unknown():
    got = cli._mem_total_gib()
    assert got is None or got > 0


# --------------------------------------------------------------------------------------------- #
# parity

def test_parity_on_an_empty_store_reports_insufficient_seeds_and_writes_the_file(cfg, tmp_path, capsys):
    PerpsStore(tmp_path / "perps.sqlite").close()
    assert _main(cfg, "parity", "--days", "2", "--data-dir", str(tmp_path)) == 0
    out = capsys.readouterr().out
    assert "Not enough stored history" in out and "1m" in out
    written = json.loads((tmp_path / "perps-parity.json").read_text())
    assert written["status"] == "insufficient_seeds" and written["missing"] == ["1m"]


def test_parity_without_a_store_is_refused(cfg, tmp_path, capsys):
    assert _main(cfg, "parity", "--data-dir", str(tmp_path)) == 2
    assert "no perps store" in capsys.readouterr().out
    assert not (tmp_path / "perps-parity.json").exists()


# --------------------------------------------------------------------------------------------- #
# compare: the owner's export, read in place

MINE = """Open Time,Close Time,Symbol,Side,Entry Price,Exit Price,Size,Leverage,Realized PnL (USDT),Fee,Close Type
2025-03-01 08:15:00,2025-03-01 09:00:00,BTC-USDT-SWAP,Long,80000,80800,0.01,20x,8.0,0.4,Take profit
2025-03-01 10:15:00,2025-03-01 10:40:00,BTCUSDT,Short,81000,81500,0.01,20x,-5.0,0.4,Stop loss
2025-03-02 10:05:00,2025-03-02 11:00:00,ETH-PERP,Long,2500,2400,0.5,50x,-50.0,0.6,Liquidation
2025-03-02 10:30:00,2025-03-02 12:00:00,SOLUSDT,Long,140,141,10,10,10.0,0.3,Manual
nonsense,,,,,,,,,,
"""


def test_compare_reads_aliases_and_prints_stats_beside_the_books(cfg, tmp_path, monkeypatch, capsys):
    data = tmp_path / "desk"
    data.mkdir()
    _desk_store(data / "perps.sqlite")
    mine = tmp_path / "export" / "my-trades.csv"
    mine.parent.mkdir()
    mine.write_text(MINE)
    def files():        # SQLite's own -wal/-shm beside a store opened read-only are not copies of the export
        return {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.rglob("*")
                if p.is_file() and not p.name.endswith(("-wal", "-shm"))}
    before = files()
    monkeypatch.setattr(cli.time, "time", lambda: _utc(2025, 3, 3))
    rc = _main(cfg, "compare", "--mine", str(mine), "--days", "30", "--data-dir", str(data))
    assert rc == 0
    out = capsys.readouterr().out
    you = next(line for line in out.splitlines() if line.startswith("you "))
    assert " 4 " in you and "50%" in you and "1 stop / 1 liq / 0 other" in you
    assert "+$9.00" in you and "-$27.50" in you                    # average win and loss
    assert "close_time=Close Time" in out and "pnl=Realized PnL (USDT)" in out and "skipped" in out
    assert "P&L by hour the trade opened (America/Los_Angeles)" in out
    assert re.search(r"^00\s+\+\$8\.00", out, re.M)                # 08:15 UTC opened at 00:15 Pacific
    assert files() == before                                         # nothing copied, nothing written
    assert b"my-trades" not in (data / "perps.sqlite").read_bytes()


def test_compare_refuses_a_path_inside_the_repository_unless_under_data_private(cfg, tmp_path, capsys):
    assert _main(cfg, "compare", "--mine", str(REPO / "tests" / "mine.csv"), "--data-dir", str(tmp_path)) == 2
    assert "inside the repository" in capsys.readouterr().out
    assert _main(cfg, "compare", "--mine", str(REPO / "config.yaml"), "--data-dir", str(tmp_path)) == 2
    assert "inside the repository" in capsys.readouterr().out
    assert _main(cfg, "compare", "--mine", str(REPO / "data" / "private" / "nope.csv"),
                 "--data-dir", str(tmp_path)) == 2
    out = capsys.readouterr().out
    assert "inside the repository" not in out and "is not a file" in out


def test_compare_follows_a_link_into_the_repository_and_refuses_it(cfg, tmp_path, capsys):
    link = tmp_path / "innocent.csv"
    try:
        link.symlink_to(REPO / "config.yaml")
    except OSError:
        pytest.skip("symlinks are not available here")
    assert _main(cfg, "compare", "--mine", str(link), "--data-dir", str(tmp_path)) == 2
    assert "inside the repository" in capsys.readouterr().out


def test_compare_computes_pnl_when_the_export_has_none_and_needs_a_time(tmp_path):
    p = tmp_path / "x.csv"
    p.write_text("closed_at;coin;direction;avg_entry_price;avg_close_price;qty;commission\n"
                 "1741000000000;SOL;sell;150;140;2;0.5\n")
    rows, info = cli.read_mine(p, cli._zone("UTC"))
    assert rows[0]["net"] == pytest.approx(19.5) and rows[0]["side"] == "short" and rows[0]["symbol"] == "SOL"
    assert rows[0]["closed_at"] == 1741000000.0 and info["reason_column"] is False
    st = cli.trade_stats(rows, cli._zone("UTC"), reason_known=False)
    assert st["trades"] == 1 and st["win_rate"] == 1.0 and st["profit_factor"] is None
    p.write_text("coin,pnl\nBTC,5\n")
    with pytest.raises(cli._Refused, match="time column"):
        cli.read_mine(p, cli._zone("UTC"))


# --------------------------------------------------------------------------------------------- #
# --probe, with fake venues only

class FakeWS:
    async def send(self, msg):
        pass

    async def recv(self):
        await asyncio.sleep(3600)


class FakeConnect:
    """An async context manager that answers like websockets.connect, or raises at the handshake."""

    def __init__(self, url, error=None):
        self.url, self.error = url, error

    async def __aenter__(self):
        await asyncio.sleep(0)
        if self.error:
            raise self.error
        return FakeWS()

    async def __aexit__(self, *exc):
        return False


class FakeSource:
    def __init__(self, name, kinds, *, candles=None, stream=None, url="wss://example.invalid/ws", error=None):
        self.name, self.kinds = name, frozenset(kinds)
        self._candles, self._stream, self._url, self._error = candles, stream, url, error
        self.connect = lambda url: FakeConnect(url, self._error)

    async def candles(self, symbol, tf, start, end):
        if isinstance(self._candles, Exception):
            raise self._candles
        return self._candles

    async def _run(self, deliver):
        if isinstance(self._stream, Exception):
            raise self._stream
        async with self.connect(self._url):
            if self._stream == "message":
                await asyncio.sleep(0.01)
                deliver("BTC", object())
            await asyncio.sleep(3600)

    async def stream_trades(self, symbols, on_trade):
        await self._run(on_trade)

    async def stream_liquidations(self, symbols, on_liq):
        await self._run(lambda *a: on_liq(a[-1]))


def test_probe_reports_which_venues_answer_from_this_machine(cfg):
    pcfg = cli.load_pcfg(cfg)
    bars = [_bar("BTC", _utc(2025, 3, 5) + 60 * i, 60) for i in range(3)]
    blocked = Blocked("binance: blocked in this region (HTTP 451)")
    sources = {
        "binance": FakeSource("binance", {"candles", "trades", "liquidations"}, candles=blocked, stream=blocked),
        "hyperliquid": FakeSource("hyperliquid", {"candles", "trades"}, candles=bars, stream="message",
                                  url="wss://api.example.invalid/ws"),
        "bybit": FakeSource("bybit", {"liquidations"}, stream="quiet", url="wss://stream.example.invalid/v5"),
        "okx": FakeSource("okx", {"liquidations"}, stream="quiet", url="wss://ws.example.invalid:443/ws",
                          error=FeedError("okx: HTTP 403")),
    }
    rows = asyncio.run(cli.probe(pcfg, sources=sources, timeout=0.3, clock=lambda: float(_utc(2025, 3, 5, 0, 5))))
    by = {(r["venue"], r["check"]): r for r in rows}
    assert by[("binance", "REST")]["verdict"] == "blocked" and "HTTP 451" in by[("binance", "REST")]["detail"]
    assert by[("binance", "stream (trades)")]["ok"] is False
    assert by[("hyperliquid", "REST")]["ok"] and "3 1m bars" in by[("hyperliquid", "REST")]["detail"]
    hl = by[("hyperliquid", "stream (trades)")]
    assert hl["ok"] and "streams on api.example.invalid:443" in hl["detail"]
    bb = by[("bybit", "stream (liquidations)")]
    assert bb["ok"] and bb["verdict"] == "connected" and "handshake ok" in bb["detail"]
    ok = by[("okx", "stream (liquidations)")]
    assert not ok["ok"] and "HTTP 403" in ok["detail"] and "ws.example.invalid:443" in ok["detail"]
    lines = "\n".join(cli.probe_lines(rows, pcfg))
    assert "Bar venue from here: hyperliquid" in lines
    assert "Liquidation streams that connect: bybit" in lines
    assert "stays off for the whole run" in lines


def test_the_probe_builds_every_configured_venue_with_a_tracked_handshake(cfg):
    pcfg = cli.load_pcfg(cfg)
    states: dict = {}
    built = cli._build_sources(pcfg, http=None, states=states)
    assert set(built) == {"binance", "hyperliquid", "bybit", "okx"} and set(states) == set(built)
    assert built["okx"].ws_url.startswith("wss://ws.okx.com:443/")
    assert cli._endpoint(built["okx"].ws_url) == "ws.okx.com:443"
    assert cli._endpoint("wss://stream.bybit.com/v5/public/linear") == "stream.bybit.com:443"


def test_status_probe_runs_the_probe_and_fails_when_nothing_answers(cfg, tmp_path, monkeypatch, capsys):
    async def fake_probe(pcfg, *, timeout):
        assert timeout == 2.0
        return [{"venue": "binance", "check": "REST", "ok": False, "verdict": "blocked",
                 "detail": "refused for this region (HTTP 451)"}]
    monkeypatch.setattr(cli, "probe", fake_probe)
    assert _main(cfg, "status", "--probe", "--timeout", "2", "--data-dir", str(tmp_path)) == 1
    out = capsys.readouterr().out
    assert "no perps store" in out and "HTTP 451" in out and "none answers" in out


# --------------------------------------------------------------------------------------------- #
# the entry point and the import hygiene

def _modules_after(code: str) -> set[str]:
    script = ("import sys, runpy\n" + code +
              "\nprint('MODULES=' + ','.join(sorted(m for m in sys.modules if m.startswith('ctmc') or m == 'rich')))")
    res = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, cwd=str(REPO), timeout=60)
    line = next(x for x in res.stdout.splitlines() if x.startswith("MODULES="))
    return set(line[len("MODULES="):].split(","))


MEME = {"ctmc.models", "ctmc.storage", "ctmc.report", "ctmc.strategy", "ctmc.strategy.engine", "ctmc.config",
        "ctmc.runner", "ctmc.market_only", "ctmc.desk", "ctmc.data", "ctmc.execution", "ctmc.kol", "rich"}


def test_perps_help_through_python_m_ctmc_imports_no_meme_module():
    mods = _modules_after("sys.argv = ['ctmc', 'perps', '--help']\n"
                          "try:\n    runpy.run_module('ctmc', run_name='__main__')\nexcept SystemExit:\n    pass")
    assert "ctmc.perps.cli" in mods and not (mods & MEME), mods & MEME


def test_importing_the_perps_cli_and_the_engine_path_imports_no_meme_module():
    mods = _modules_after("import ctmc.perps.cli, ctmc.perps.engine, ctmc.perps.backtest, ctmc.perps.feeds.hub, "
                          "ctmc.perps.news, ctmc.perps.polymarket, ctmc.perps.flow_desk, ctmc.alerts")
    assert "ctmc.perps.engine" in mods and not (mods & MEME), mods & MEME


def test_python_m_ctmc_perps_dispatches_to_the_perps_cli(tmp_path):
    for argv in (["--config", str(tmp_path / "none.yaml"), "run", "--live"],
                 ["run", "--live", "--config", str(tmp_path / "none.yaml")]):
        res = subprocess.run([sys.executable, "-m", "ctmc", "perps", *argv], capture_output=True, text=True,
                             cwd=str(REPO), timeout=60)
        assert res.returncode == 2 and "paper only" in res.stdout, res.stderr


def test_load_dotenv_moved_to_ctmc_env_and_is_re_exported(tmp_path, monkeypatch):
    import ctmc.__main__ as meme_cli
    assert meme_cli._load_dotenv is ctmc.env._load_dotenv
    env = tmp_path / ".env"
    env.write_text("# comment\nCTMC_TEST_A=from_file\nCTMC_TEST_B=from_file\nEMPTY=\nnot a line\n")
    monkeypatch.setenv("CTMC_TEST_B", "already_set")
    monkeypatch.delenv("CTMC_TEST_A", raising=False)
    ctmc.env._load_dotenv(str(env))
    assert os.environ["CTMC_TEST_A"] == "from_file" and os.environ["CTMC_TEST_B"] == "already_set"
    assert "EMPTY" not in os.environ or os.environ["EMPTY"] != ""
    ctmc.env._load_dotenv(str(tmp_path / "missing.env"))           # a missing file is fine
    monkeypatch.delenv("CTMC_TEST_A")


# --------------------------------------------------------------------------------------------- #
# the example compose file

EXAMPLE = REPO / "deploy" / "docker-compose.perps.example.yml"


def test_the_example_compose_adds_a_capped_perps_service_and_keeps_the_others():
    doc = yaml.safe_load(EXAMPLE.read_text())
    perps = doc["services"]["perps"]
    assert perps["command"] == ["python", "-m", "ctmc", "perps", "run"]
    assert perps["mem_limit"] == "600m"
    assert perps["restart"] == "unless-stopped" and perps["stop_signal"] == "SIGINT"
    assert perps["stop_grace_period"] and perps["env_file"] == "ctmc.env"
    assert perps["volumes"] == ["./data:/app/data"]
    assert perps["logging"]["driver"] == "json-file" and perps["logging"]["options"]["max-size"]
    current = yaml.safe_load((REPO / "deploy" / "docker-compose.yml").read_text())
    for name, svc in current["services"].items():
        assert doc["services"][name] == svc, name          # the runner and the check-in exactly as deployed


def test_the_example_compose_holds_no_secret():
    text = EXAMPLE.read_text()
    assert "/opt/ctmc" in text and "ctmc.env" in text
    assert not re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text)                      # no IP address
    assert not re.search(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b", text)                    # no bot token
    assert not re.search(r"\b[1-9A-HJ-NP-Za-km-z]{32,44}\b", text)                  # no base58 address
    assert not re.search(r"(?im)^\s*-?\s*(TELEGRAM_\w+|JUPITER_API_KEY|SOLANA_RPC_URL)\s*[:=]", text)
    assert "environment:" not in text and "BEGIN" not in text


def test_the_deployed_compose_runs_the_meme_bot_and_the_perps_desk_on_paper_with_a_600_mb_cap():
    import yaml
    root = Path(__file__).resolve().parents[1]
    services = yaml.safe_load((root / "deploy" / "docker-compose.yml").read_text())["services"]
    assert set(services) == {"runner", "checkin", "perps"}
    runner = services["runner"]
    assert runner["command"] == ["python", "-m", "ctmc", "run", "--market-only"]   # the meme-coin bot, paper only
    assert "--live" not in " ".join(runner["command"])
    perps = services["perps"]
    assert perps["command"] == ["python", "-m", "ctmc", "perps", "run"]
    assert "--live" not in " ".join(perps["command"])
    assert str(perps["mem_limit"]).lower() == "600m"
    assert perps["env_file"] == "ctmc.env"
