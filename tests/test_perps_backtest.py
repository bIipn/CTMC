"""The perps backtester (docs/PERPS_SPEC.md 6.18): load_data, Backtester, parity, write_report and the
losers-by-exit table, offline and deterministic.

Every fixture is synthetic and written to tmp_path in the layout history.download writes (the site's own
paths under the destination, each zip with its ".sha256ok" marker): 1m klines for two days before the start
through the end, 5m..4h klines for the warm-up days, 1d klines for 1700 days, daily metrics and monthly
funding. Prices follow a smooth deterministic path (no randomness, no network, no clock).

Most tests replace the Strategy with a scripted one (`ScriptedStrategy`) that fires one long setup at a
chosen boundary, so positions, funding, exits and the end of data happen on cue; the real Strategy runs in
the smoke test and the determinism test. Two books (base and loose) keep the runs short.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ctmc.perps import backtest, history
from ctmc.perps.backtest import (Backtester, LookAheadError, diff_journals, format_losers,
                                 load_data, losers_by_exit, parity, write_report)
from ctmc.perps.bars import align, tf_end
from ctmc.perps.config import perps_section_config
from ctmc.perps.models import TF_SECONDS, Bar, ClosedTrade, Decision, MarketCtx, Plan, Setup
from ctmc.perps.store import PerpsStore
from ctmc.perps.timing import Sequencer

PCFG = perps_section_config({"symbols": ["BTC", "ETH", "SOL"]})
SYMS = ("BTC", "ETH", "SOL")
BOOKS = ["base", "loose"]
STEP = TF_SECONDS[PCFG["decision_tf"]]
WARMUP = 3


def _utc(y: int, mo: int, d: int, h: int = 0, mi: int = 0) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp())


DAY0 = _utc(2025, 3, 5)                 # Wednesday: the first replayed day
START = DAY0 + 23 * 3600                # 23:00 UTC: the replay starts
END = DAY0 + 25 * 3600                  # 01:00 UTC next day (exclusive), so the replay crosses a day
SEAM = DAY0 - 86400                     # 00:00 UTC the day before the first replayed day
SETTLE = DAY0 + 86400                   # the 00:00 settlement inside the replay
NEXT_DAY = "2025-03-06"
BASE_PX = {"BTC": 80000.0, "ETH": 2500.0, "SOL": 140.0}
RATE = 0.0001


# --------------------------------------------------------------------------------------------- #
# the synthetic market and its files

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


def _write_zip(path: Path, lines: list[str], marker: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(path.name[:-4] + ".csv", "\n".join(lines) + "\n")
    if marker:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        path.with_name(path.name + ".sha256ok").write_text(digest + "\n")


def _period(rel: str) -> tuple[int, int]:
    name = rel.rsplit("/", 1)[-1][:-4]
    parts = name.split("-")
    if len(parts[-1]) == 2 and len(parts[-2]) == 4:            # ...-2025-03 (a month)
        y, m = int(parts[-2]), int(parts[-1])
        first = datetime(y, m, 1, tzinfo=timezone.utc)
        nxt = datetime(y + (m == 12), m % 12 + 1, 1, tzinfo=timezone.utc)
        return int(first.timestamp()), int(nxt.timestamp())
    y, m, d = int(parts[-3]), int(parts[-2]), int(parts[-1])
    first = int(datetime(y, m, d, tzinfo=timezone.utc).timestamp())
    return first, first + 86400


def write_history(root: Path, symbols=SYMS, start: int = START, end: int = END, warmup: int = WARMUP, *,
                  listed: dict | None = None, drop: dict | None = None, absent: set | None = None,
                  unverified: set | None = None, malformed: set | None = None) -> list[str]:
    """Write every file history.backtest_files lists. `listed`: symbol -> listing time (files wholly before
    it are absent, bars before it left out); `drop`: symbol -> minutes left out of the 1m files; `absent`,
    `unverified` and `malformed`: (symbol, day) of 1m daily files to leave out, write without a marker,
    or write with one bad row. Returns the relative paths written."""
    listed, drop = listed or {}, drop or {}
    absent, unverified, malformed = absent or set(), unverified or set(), malformed or set()
    first_day = datetime.fromtimestamp(start, tz=timezone.utc).date()
    last_day = datetime.fromtimestamp(end - 1, tz=timezone.utc).date()
    written = []
    for sym in symbols:
        since = listed.get(sym, 0)
        for _, rel in history.backtest_files(sym, first_day, last_day, warmup):
            lo, hi = _period(rel)
            if hi <= since:
                continue
            parts = rel.split("/")
            day = datetime.fromtimestamp(lo, tz=timezone.utc).date().isoformat()
            if parts[1] == "klines":
                tf = parts[3]
                if tf == "1m" and (sym, day) in absent:
                    continue
                step = TF_SECONDS[tf]
                skip = drop.get(sym, set()) if tf == "1m" else set()
                lines = [_row(_bar(sym, t, step), step) for t in range(lo, hi, step) if t >= since and t not in skip]
                if tf == "1m" and (sym, day) in malformed:
                    lines.insert(len(lines) // 2, "not,a,row")
                _write_zip(root / rel, lines, marker=not (tf == "1m" and (sym, day) in unverified))
            elif parts[1] == "metrics":
                lines = ["create_time,symbol,sum_open_interest,sum_open_interest_value"]
                for t in range(lo, hi, 300):
                    if t >= since:
                        stamp = datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                        oi = 1000.0 * (1 + SYMS.index(sym)) * (1 + 0.01 * math.sin(t / 7200.0))
                        lines.append(f"{stamp},{history.pair(sym)},{oi:.3f},{oi * BASE_PX[sym]:.2f}")
                _write_zip(root / rel, lines)
            elif parts[1] == "fundingRate":
                lines = ["calc_time,funding_interval_hours,last_funding_rate"]
                for t in range(lo, hi, 8 * 3600):
                    if t >= since:
                        lines.append(f"{t * 1000 + 3},8,{RATE}")          # stamped a few ms late, as published
                _write_zip(root / rel, lines)
            written.append(rel)
    return written


# --------------------------------------------------------------------------------------------- #
# a scripted strategy: one long setup per (symbol, boundary) asked for

class ScriptedStrategy:
    """Stands in for signals.Strategy: at each boundary in `FIRE` it returns a long pullback setup with no
    blockers, an open-sky target and a stop STOP_FRAC below the price, so every book takes it."""
    FIRE: dict[int, tuple[str, ...]] = {}
    STOP_FRAC = 0.02
    seen: list[tuple[str, float]] = []

    def __init__(self, strategy_cfg, risk_cfg, costs, decision_tf="5m", *, tz=None) -> None:
        self.decision_tf = decision_tf

    def evaluate(self, snap, bars) -> list[Setup]:
        type(self).seen.append((snap.symbol, snap.ts))
        if snap.symbol not in self.FIRE.get(int(snap.ts), ()) or snap.price is None:
            return []
        px = snap.price
        stop = px * (1 - self.STOP_FRAC)
        level = round(px, 2)
        return [Setup(symbol=snap.symbol, side="long", ts=float(snap.ts), kind="pullback",
                      trigger_id=f"{snap.symbol}:long:pullback:{level}", score=90.0, entry=px, stop=stop,
                      stops={"15m": stop, "5m": stop}, target=None, room_r={"15m": math.inf, "5m": math.inf},
                      level=level, level_kind="pullback", atr=px * 0.004, coverage=1.0,
                      components={"trend": 1.0, "setup": 1.0, "flow": 1.0, "participation": 1.0,
                                  "positioning": 1.0, "context": 1.0},
                      reasons=["scripted"], blockers={}, features={"stop_pct": {"15m": stop / px, "5m": stop / px}})]


@pytest.fixture
def scripted(monkeypatch):
    ScriptedStrategy.FIRE = {START + STEP: ("BTC",)}
    ScriptedStrategy.seen = []
    monkeypatch.setattr(backtest, "Strategy", ScriptedStrategy)
    return ScriptedStrategy


class SpySequencer(Sequencer):
    """Records the order of the driver's calls."""
    log: list[tuple] = []

    def funding(self, symbol, ts, rate, interval_h, mark):
        type(self).log.append(("funding", symbol, ts, mark))
        return super().funding(symbol, ts, rate, interval_h, mark)

    def begin_minute(self, minute):
        type(self).log.append(("begin", minute))
        return super().begin_minute(minute)

    def bar_1m(self, symbol, bar, *, now=None):
        type(self).log.append(("bar", symbol, bar.t))
        return super().bar_1m(symbol, bar, now=now)

    def empty(self, symbol, start, end, *, now=None):
        type(self).log.append(("empty", symbol, start, end))
        return super().empty(symbol, start, end, now=now)

    def close_minute(self, minute):
        type(self).log.append(("close", minute))
        return super().close_minute(minute)


@pytest.fixture
def spy(monkeypatch):
    SpySequencer.log = []
    monkeypatch.setattr(backtest, "Sequencer", SpySequencer)
    return SpySequencer


class Capture(Backtester):
    """A Backtester that keeps every decision batch it saw (for the snapshot assertions)."""

    def _absorb(self, rep):
        self.batches = getattr(self, "batches", [])
        self.batches.extend(rep.batches)
        super()._absorb(rep)


def _run(root: Path, *, books=BOOKS, cls=Backtester, calendar=None, check=False, symbols=SYMS,
         start=START, end=END, **kw):
    data = load_data(root, symbols, start, end, WARMUP)
    bt = cls(PCFG, data, books=books, calendar=calendar, check=check, **kw)
    return bt, bt.run()


# --------------------------------------------------------------------------------------------- #
# the main scenario: one run shared by most tests

D, DM1 = "2025-03-05", "2025-03-04"
BTC_EMPTY = START + STEP - 60           # 23:04, the last minute of the first decision bar: confirmed empty
BTC_EMPTY_MID = START + 17 * 60         # 23:17, inside a bar: confirmed empty
ETH_GAP = START + 31 * 60               # 23:31 in an unverified file: a real gap
ETH_WARM_GAP = SEAM + 6 * 3600 + 10 * 60   # 06:10 the day before, in a file with a malformed row: a real gap
SOL_LISTED = SEAM + 12 * 3600           # SOL's history starts at noon the day before the first replayed day
FIRE = {START + STEP: ("BTC",), SETTLE + 10 * 60: ("SOL",)}


class _Main:
    pass


@pytest.fixture(scope="module")
def main(tmp_path_factory):
    root = tmp_path_factory.mktemp("history")
    write_history(root, listed={"SOL": SOL_LISTED},
                  drop={"BTC": {BTC_EMPTY, BTC_EMPTY_MID}, "ETH": {ETH_GAP, ETH_WARM_GAP}},
                  absent={("SOL", NEXT_DAY)}, unverified={("ETH", D)}, malformed={("ETH", DM1)})
    mp = pytest.MonkeyPatch()
    ScriptedStrategy.FIRE, ScriptedStrategy.seen, SpySequencer.log = dict(FIRE), [], []
    mp.setattr(backtest, "Strategy", ScriptedStrategy)
    mp.setattr(backtest, "Sequencer", SpySequencer)
    try:
        out = _Main()
        out.root = root
        out.bt, out.res = _run(root, cls=Capture, check=True)
        out.log, out.seen = list(SpySequencer.log), list(ScriptedStrategy.seen)
    finally:
        mp.undo()
    return out


def _snap(main, sym: str, now: int):
    for batch in main.bt.batches:
        if batch.now == now and sym in batch.snaps:
            return batch.snaps[sym]
    raise AssertionError(f"{sym} was not decided at {now}")


# --- seeding and the seam -----------------------------------------------------------------------

def test_load_data_seeds_only_bars_that_end_by_the_seam(main):
    data = load_data(main.root, SYMS, START, END, WARMUP)
    for sym in ("BTC", "ETH"):
        d = data[sym]
        assert d.seam == SEAM == align(START, "1d") - 86400
        assert set(d.seeds) == {"5m", "15m", "30m", "1h", "4h", "1d"}
        for tf, bars in d.seeds.items():
            assert bars and all(tf_end(b.t, tf) <= SEAM for b in bars), tf
            assert tf_end(bars[-1].t, tf) == SEAM                 # the files reach past the seam: cut there
        assert len(d.seeds["5m"]) == 2 * 288                      # warm-up files [start - 3 d, start), cut at U
        assert len(d.seeds["1d"]) > 735                           # enough days for 105 weekly closes
        assert d.oi and d.oi[0][0] >= SEAM - backtest.CTX_LEAD_S  # metrics known_at = stamp + 300 s
        assert all(ts % 3600 == 0 for ts, _, _ in d.funding)      # stamped ms late, rounded to the second
    assert data["SOL"].seeds["1d"] == []                          # not listed by the seam


def test_a_seed_that_ends_after_the_seam_is_refused(main):
    data = load_data(main.root, ("BTC",), START, END, WARMUP)
    good = data["BTC"]
    late = dataclasses.replace(good, seeds=dict(good.seeds, **{"5m": good.seeds["5m"] + [_bar("BTC", SEAM, 300)]}))
    with pytest.raises(ValueError, match="look-ahead in the seeds"):
        Backtester(PCFG, {"BTC": late}, books=BOOKS)
    weekly = dataclasses.replace(good, seeds=dict(good.seeds, **{"1w": []}))
    with pytest.raises(ValueError, match="1w"):
        Backtester(PCFG, {"BTC": weekly}, books=BOOKS)
    wrong = dataclasses.replace(good, seam=SEAM - 86400)
    with pytest.raises(ValueError, match="seam"):
        Backtester(PCFG, {"BTC": wrong}, books=BOOKS)
    Backtester(PCFG, {"BTC": good}, books=BOOKS)                  # the loaded data itself passes


# --- missing minutes and missing files ------------------------------------------------------------

def test_a_missing_minute_in_a_complete_file_is_cleared_in_its_own_turn(main):
    log = main.log
    for t in (BTC_EMPTY, BTC_EMPTY_MID):
        cleared = log.index(("empty", "BTC", t, t + 60))
        assert log.index(("begin", t)) < cleared < log.index(("close", t)) < log.index(("begin", t + 60))
        assert ("bar", "BTC", t) not in log
    cov = main.res.meta["coverage"]["BTC"]
    assert (cov["cleared_minutes"], cov["gap_minutes"]) == (2, 0)
    assert main.bt._store.gaps("BTC", 0) == []
    # the clear closed BTC's first decision bar: it was decided as of its boundary in a batch of its own
    first = [b for b in main.bt.batches if b.now == START + STEP]
    assert [(b.symbols, b.late) for b in first] == [(["ETH", "SOL"], False), (["BTC"], True)]
    assert _snap(main, "BTC", START + STEP).readiness == _snap(main, "ETH", START + STEP).readiness


def test_a_gap_in_an_unverified_or_damaged_file_is_real_and_blocks_entries_for_an_hour(main):
    assert not any(e[:2] == ("empty", "ETH") for e in main.log if e[0] == "empty")
    cov = main.res.meta["coverage"]["ETH"]
    assert (cov["cleared_minutes"], cov["gap_minutes"]) == (0, 2)
    assert cov["files"]["1m"]["unverified"] == [f"daily/klines/ETHUSDT/1m/ETHUSDT-1m-{D}.zip"]
    assert {"kind": "1m", "file": f"daily/klines/ETHUSDT/1m/ETHUSDT-1m-{DM1}.zip",
            "why": "damaged or unreadable"} in cov["gaps"]
    assert main.bt._store.gaps("ETH", START) == [(ETH_GAP, ETH_GAP + 60)]
    assert "gap" in _snap(main, "ETH", START + 35 * 60).stale        # stale: entries blocked
    assert "gap" in _snap(main, "ETH", START + 90 * 60).stale        # 23:31 ended 58 minutes before
    assert "gap" not in _snap(main, "ETH", START + 95 * 60).stale    # more than 60 minutes: entries resume
    assert "gap" not in _snap(main, "BTC", START + 35 * 60).stale


def test_files_before_the_listing_are_not_listed_yet_and_a_later_missing_file_is_a_gap(main):
    cov = main.res.meta["coverage"]["SOL"]
    assert cov["files"]["1m"]["not_listed"] == 0 and cov["files"]["1d"]["not_listed"] > 50
    assert cov["not_listed_files"]["1d"] == cov["files"]["1d"]["not_listed"] and "1m" not in cov["not_listed_files"]
    assert cov["not_listed_files"]["5m"] == 2                    # the warm-up days before the listing
    assert cov["listed_from"] == "2025-03-04 12:00 UTC"          # its first bar, after the seam
    assert cov["gaps"] == [{"kind": "1m", "file": f"daily/klines/SOLUSDT/1m/SOLUSDT-1m-{NEXT_DAY}.zip",
                            "from": "2025-03-06 00:00 UTC", "to": "2025-03-07 00:00 UTC"}]
    assert cov["cleared_minutes"] == 0                         # nothing to clear before the first bar
    # no SOL bar after midnight: never decided again, every boundary journaled replayed, no SOL entry
    assert not [t for sym, t in main.seen if sym == "SOL" and t > SETTLE]
    after = (END - SETTLE) // STEP
    for book in BOOKS:
        assert main.res.skips[book] == {"replayed": after}
        assert not [t for t in main.res.trades[book] if t.symbol == "SOL"]
    assert main.res.meta["coverage"]["BTC"]["listed_from"] is None
    assert main.res.meta["coverage"]["BTC"]["not_listed_files"] == {}
    assert main.res.meta["coverage"]["BTC"]["gaps"] == []         # unused files (1m before the seam) are no gap


# --- funding, the end, equity ---------------------------------------------------------------------

def test_funding_is_handed_over_before_its_minute_at_the_previous_close(main):
    log = main.log
    row = next(e for e in log if e[0] == "funding" and e[1] == "BTC" and e[2] == SETTLE)
    assert row[3] == _bar("BTC", SETTLE - 60, 60).c
    i = log.index(row)
    assert i < log.index(("begin", SETTLE)) < log.index(("bar", "BTC", SETTLE))
    assert not [e for e in log if e[0] == "funding" and e[2] < START]   # earlier ones set the known rate
    for book in BOOKS:
        (trade,) = main.res.trades[book]
        assert trade.funding > 0                                   # a long pays a positive rate
        assert trade.funding == pytest.approx(trade.qty * row[3] * RATE, rel=1e-6)


def test_every_open_position_is_closed_at_the_end_of_the_data(main):
    for book in main.bt._books:
        (trade,) = main.res.trades[book.name]
        assert (trade.symbol, trade.reason) == ("BTC", "end_of_data")
        assert (trade.opened_at, trade.closed_at) == (START + STEP, END)
        assert trade.exit < _bar("BTC", END - 60, 60).c            # a market close pays its slippage
        assert book.broker.positions == {} and book.pending == {}


def test_equity_is_marked_to_market_every_five_minutes(main):
    for book in BOOKS:
        series = main.res.equity[book]
        assert [t for t, _ in series] == list(range(START + 300, END + 1, 300))
        values = [v for _, v in series]
        assert values[0] == 1000.0                                 # 23:05, before the 23:05 fill
        assert len(set(values[1:-1])) > 5                          # the open position is marked each sample
        assert values[-1] == pytest.approx(1000.0 + main.res.trades[book][0].net)
        assert main.res.summary[book]["drawdown_basis"] == "equity"


def test_the_check_runs_at_every_decision_and_the_meta_lists_what_the_contract_asks(main):
    meta = main.res.meta
    assert meta["check"] == {"enabled": True, "decisions_checked": sum(len(b.symbols) for b in main.bt.batches)}
    assert meta["venue"] == "binance" and meta["paper_only"] is True
    assert meta["inputs_lacking"] == ["news", "order book", "liquidations", "polymarket"]
    assert meta["events"] == {"source": "fixed_windows", "file": None, "count": 0, "event_exits": False}
    assert meta["period"]["seam"] == SEAM and meta["period"]["start"] == START and meta["period"]["end"] == END
    assert set(meta["readiness_at_start"]) == set(SYMS)
    assert meta["first_decision"]["ts"] == START + STEP
    assert meta["first_decision"]["symbols"]["BTC"]["bars"]["1d"] > 735
    assert meta["coverage"]["BTC"]["oi"] and meta["coverage"]["BTC"]["funding"]
    assert meta["counts"]["enters"] == 2 and meta["settings"]["decision_tf"] == "5m"
    json.dumps(backtest._jsonable(meta), allow_nan=False)


# --- the real strategy: determinism, events from a file ------------------------------------------

def test_two_runs_of_the_real_strategy_are_identical(tmp_path):
    write_history(tmp_path, symbols=("BTC",))
    cal = [{"ts": float(START + 20 * 60), "kind": "CPI", "title": "CPI m/m"}]
    a = _run(tmp_path, symbols=("BTC",), end=START + 1800, calendar=cal, check=True)[1]
    b = _run(tmp_path, symbols=("BTC",), end=START + 1800, calendar=cal, check=True)[1]
    assert a.trades == b.trades and a.skips == b.skips and a.shadow == b.shadow
    assert {k: list(v) for k, v in a.equity.items()} == {k: list(v) for k, v in b.equity.items()}
    assert json.dumps(backtest._jsonable(a.summary), sort_keys=True) == json.dumps(backtest._jsonable(b.summary),
                                                                                   sort_keys=True)
    assert a.meta == b.meta and a.attribution == b.attribution
    assert a.meta["events"] == {"source": "file", "file": "us_events.csv", "count": 1, "event_exits": True}
    assert a.meta["check"]["decisions_checked"] == 1800 // STEP
    assert a.meta["counts"].get("decisions", 0) == a.meta["counts"].get("skips", 0) + a.meta["counts"].get("enters", 0)


def test_the_check_catches_a_look_ahead(tmp_path):
    write_history(tmp_path, symbols=("BTC",))

    class FutureOI(Backtester):
        def _oi_at(self, symbol, now):
            return now + 300.0, 1234.0                         # an open interest known only later

    with pytest.raises(LookAheadError, match="open interest"):
        _run(tmp_path, symbols=("BTC",), end=START + 900, cls=FutureOI, check=True)
    _run(tmp_path, symbols=("BTC",), end=START + 900, cls=FutureOI, check=False)   # unchecked, it runs

    class FutureBar(Backtester):
        def _add_ctx(self, state, now, rows, idx):
            super()._add_ctx(state, now, rows, idx)
            if now == START + STEP:                            # a bar from after the decision slips in
                self._store.on_bar_1m("BTC", _bar("BTC", now, 60))

    with pytest.raises(LookAheadError, match="1m bar"):
        _run(tmp_path, symbols=("BTC",), end=START + 900, cls=FutureBar, check=True)


# --- the report and the losers -------------------------------------------------------------------

def test_write_report_writes_the_three_files(main, tmp_path):
    paths = write_report(main.res, tmp_path / "out")
    assert [p.name for p in paths] == ["summary.json", "report.md", "equity.png"]
    md = paths[1].read_text()
    assert md.startswith("# Perps backtest · paper only")
    assert "events: fixed windows (entries only), event exits off: no calendar" in md
    head, base = md.split("### base", 1)
    assert "Period: 2025-03-05 23:00 UTC to 2025-03-06 01:00 UTC" in head
    assert base.index("Expectancy") < base.index("Verdict") < base.index("Viable") < base.index("Concentration")
    assert "at 1.5x slippage" in base and "at 2x" in base and "too early to tell" in base
    assert "How the losers ended" in md and "Filter attribution" in md
    assert "SOLUSDT-1m-2025-03-06.zip" in md                       # the missing file is named
    assert "SOL: " in md and "history starts 2025-03-04 12:00 UTC (not listed before)" in md
    doc = json.loads(paths[0].read_text())
    assert set(doc["books"]) == set(BOOKS) and doc["meta"]["venue"] == "binance"
    assert doc["books"]["base"]["summary"]["slippage_stress"]["2.0"] < doc["books"]["base"]["summary"]["net"]
    assert paths[2].read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert not [p for p in (tmp_path / "out").iterdir() if p.name.endswith(".part")]


def test_write_report_names_the_events_file(tmp_path):
    write_history(tmp_path, symbols=("BTC",))
    cal = [{"ts": float(START + 5 * 60), "kind": "CPI", "title": "CPI"},
           {"ts": float(START + 50 * 60), "kind": "FOMC", "title": "FOMC"}]
    res = _run(tmp_path, symbols=("BTC",), end=START + 900, calendar=cal, books=["base"])[1]
    md = write_report(res, tmp_path / "out")[1].read_text()
    assert "events: file us_events.csv (1 events)" in md          # one event inside the period


def _ct(book, pid, sym, reason, net, r, piece=0, partial=False, closed=1000.0):
    return ClosedTrade(id=pid, variant=book, symbol=sym, side="long", opened_at=closed - 600, closed_at=closed,
                       entry=100.0, exit=99.0, qty=1.0, leverage=10.0, margin=10.0, gross=net, fees=0.0,
                       funding=0.0, net=net, r_multiple=r, reason=reason, partial=partial, piece=piece,
                       meta={"r_usd": 10.0})


def test_losers_by_exit_splits_stop_hits_liquidations_and_the_rest():
    trades = {"base": [_ct("base", "a", "BTC", "stop_initial", -10.0, -1.0),
                       _ct("base", "b", "BTC", "stop_trail", -2.0, -0.2),
                       _ct("base", "c", "ETH", "liquidation", -30.0, -3.0),
                       _ct("base", "d", "ETH", "time", -4.0, -0.4),
                       _ct("base", "e", "SOL", "take_profit", 25.0, 2.5),
                       _ct("base", "f", "SOL", "partial", 5.0, None, piece=1, partial=True, closed=900.0),
                       _ct("base", "f", "SOL", "stop_breakeven", -8.0, None, piece=2),
                       _ct("base", "g", "BTC", "end_of_data", -0.2, -0.02)],      # a scratch is no loser
              "loose": []}
    table = losers_by_exit(trades)
    base = table["base"]
    assert (base["positions"], base["losers"]) == (7, 5)
    ex = base["by_exit"]
    assert ex["stop_hit"]["n"] == 3 and ex["stop_hit"]["reasons"] == {"stop_breakeven": 1, "stop_initial": 1,
                                                                      "stop_trail": 1}
    assert ex["liquidated"]["n"] == 1 and ex["liquidated"]["avg_r"] == pytest.approx(-3.0)
    assert ex["other"] == {"n": 1, "net": -4.0, "avg_r": pytest.approx(-0.4), "reasons": {"time": 1}}
    assert ex["stop_hit"]["net"] == pytest.approx(-15.0)          # the partial's +5 and the -8 make one position
    assert base["by_symbol"]["ETH"]["by_exit"]["liquidated"]["n"] == 1
    assert base["by_symbol"]["SOL"]["by_exit"]["stop_hit"]["n"] == 1
    assert table["loose"] == {"positions": 0, "losers": 0, "by_exit": backtest._loss_table([]), "by_symbol": {}}
    text = format_losers(table)
    assert "base: 5 losers of 7 positions · stop hit 3 (avg -0.50R) · liquidated 1 (avg -3.00R) · other 1 (time 1)" in text
    assert "  ETH: 2 · stop hit 0 · liquidated 1 · other 1" in text


def test_the_main_run_losers_table(main):
    table = losers_by_exit(main.res.trades)
    for book in BOOKS:
        trade = main.res.trades[book][0]
        if trade.outcome == "loss":
            assert table[book]["by_exit"]["other"]["reasons"] == {"end_of_data": 1}


# --- parity ----------------------------------------------------------------------------------------

def _dec(book, tid, action, ts, code="", sym="BTC", maker=False, spread=None, blockers=None):
    plan = Plan(sym, "long", 10, 100, 1000, 0.01, 100.0, 99.0, 98.9, 90.0, 1.0, 11.0, 1.0, maker=maker) \
        if action == "enter" else None
    return Decision(ts=float(ts), symbol=sym, variant=book, action=action, code=code, trigger_id=tid,
                    plan=plan, blockers=blockers or {}, features={"spread_frac": spread})


def test_diff_journals_normalizes_each_inherent_difference_and_counts_it():
    B = START + STEP
    live = [_dec("base", "t1", "skip", B, "score"),                       # agrees
            _dec("base", "t2", "enter", B + 3),                           # agrees: the same fill minute
            _dec("base", "t3", "enter", B + 600, maker=True),             # 1: a retest fill, another time
            _dec("base", "t4", "enter", B + 65),                          # 2: one trade later after a late batch
            _dec("base", "t5", "skip", B, "security", blockers={"security": "hack"}),   # 4: news only live
            _dec("base", "t6", "skip", B, "cost", spread=0.0004),         # 4: the spread entered the plan
            _dec("base", "", "skip", B + STEP, "replayed"),               # an outage at the next boundary
            _dec("base", "t8", "skip", B + 2 * STEP, "bias", sym="ETH"),  # 3: after an untrusted ETH bar
            _dec("base", "t9", "skip", B + 3 * STEP, "score")]            # a real disagreement
    replay = [_dec("base", "t1", "skip", B, "score"), _dec("base", "t2", "enter", B),
              _dec("base", "t3", "enter", B + 60, maker=True), _dec("base", "t4", "enter", B),
              _dec("base", "t5", "enter", B), _dec("base", "t6", "enter", B),
              _dec("base", "t7", "skip", B + STEP, "score"),             # 5: live never decided it (late)
              _dec("base", "t10", "enter", B + 4 * STEP)]                # a real disagreement
    out = diff_journals(live, replay, STEP, untrusted={"ETH": [B + STEP]})
    assert out["differences"] == {"retest_fills": 1, "late_boundary_fills": 1, "untrusted_bars": 1,
                                  "live_only_inputs": 4, "late_batch_after_outage": 1}
    assert (out["agreed"], out["disagreements"], out["compared"]) == (4, 2, 6)
    assert out["agreement"] == pytest.approx(4 / 6)
    assert [(m["side"], m["trigger_id"]) for m in out["mismatches"]] == [("live", "t9"), ("replay", "t10")]
    same = diff_journals(replay, replay, STEP)
    assert same["agreement"] == 1.0 and same["disagreements"] == 0
    assert diff_journals([], [], STEP)["agreement"] is None


PCFG_BTC = perps_section_config({"symbols": ["BTC"]})
P_START, P_END = START, START + 3600


def _parity_store(path: Path, *, days_1d: int = 800) -> None:
    st = PerpsStore(path)
    for tf, n in (("1d", days_1d), ("4h", 300), ("1h", 300), ("30m", 100), ("15m", 300), ("5m", 2880)):
        step = TF_SECONDS[tf]
        st.save_bars("BTC", tf, [_bar("BTC", SEAM - (n - i) * step, step) for i in range(n)])
    st.save_bars("BTC", "1m", [_bar("BTC", t, 60) for t in range(SEAM, P_END, 60) if t != BTC_EMPTY])
    for t in range(SEAM - 7200, P_END, 60):
        st.record_ctx(MarketCtx("BTC", float(t), "binance", mark=_price("BTC", t),
                                open_interest=1000.0 * (1 + 0.01 * math.sin(t / 7200.0))))
    for t in range(SEAM - 86400, P_END, 8 * 3600):
        st.record_settlement("BTC", t, RATE, 8.0, "binance", False)
    st.close()


class _Keep(Backtester):
    last = None

    def run(self):
        type(self).last = super().run()
        return type(self).last


def test_parity_agrees_with_its_own_journal_and_writes_atomically(tmp_path, scripted, monkeypatch):
    path = tmp_path / "perps.sqlite"
    _parity_store(path)
    monkeypatch.setattr(backtest, "Backtester", _Keep)
    first = parity(PCFG_BTC, path, P_START, P_END, clock=lambda: 1.0, calendar=[])
    assert first["status"] == "ok" and first["agreement"] == 0.0 and first["live_decisions"] == 0
    decisions = _Keep.last.decisions
    assert {(d.variant, d.action) for d in decisions} >= {("base", "enter")}
    st = PerpsStore(path)
    for d in decisions:
        st.record_decision(d)
    st.close()
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    out = tmp_path / "result" / "perps-parity.json"
    out.parent.mkdir()
    res = parity(PCFG_BTC, path, P_START, P_END, out=out, clock=lambda: 1766000000.0, calendar=[])
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before        # the live file is never written
    assert (res["status"], res["agreement"], res["disagreements"]) == ("ok", 1.0, 0)
    assert res["compared"] == res["agreed"] == len([d for d in decisions if d.trigger_id])
    assert set(res["differences"]) == {"retest_fills", "late_boundary_fills", "untrusted_bars",
                                       "live_only_inputs", "late_batch_after_outage"}
    assert res["venue"] == "binance" and res["seam"] == SEAM and res["empty_minutes"] == 1
    written = json.loads(out.read_text())
    assert written["agreement"] == 1.0 and written["ts"] == 1766000000.0
    assert [p.name for p in out.parent.iterdir()] == ["perps-parity.json"]   # no temporary file left


def test_parity_reports_insufficient_seeds_instead_of_an_agreement_rate(tmp_path):
    path = tmp_path / "perps.sqlite"
    _parity_store(path, days_1d=100)
    out = tmp_path / "perps-parity.json"
    res = parity(PCFG_BTC, path, P_START, P_END, out=out, clock=lambda: 5.0, calendar=[])
    assert res["status"] == "insufficient_seeds" and "agreement" not in res
    assert "1w" in res["missing"] and "1d" in res["missing"] and "1h" not in res["missing"]
    assert json.loads(out.read_text())["missing"] == res["missing"]
    empty = tmp_path / "empty.sqlite"
    PerpsStore(empty).close()
    assert parity(PCFG_BTC, empty, P_START, P_END, clock=lambda: 5.0, calendar=[])["missing"] == ["1m"]


def test_a_shorter_window_reads_the_monthly_files_a_longer_download_wrote(tmp_path):
    month0, month1 = _utc(2025, 4, 1), _utc(2025, 5, 1)
    write_history(tmp_path, symbols=("BTC",), start=month0, end=month1)     # whole months: monthly files
    assert (tmp_path / "monthly/klines/BTCUSDT/1m/BTCUSDT-1m-2025-04.zip").is_file()
    assert not (tmp_path / "daily/klines/BTCUSDT/1m/BTCUSDT-1m-2025-04-10.zip").exists()
    start, end = _utc(2025, 4, 10, 12), _utc(2025, 4, 11)
    d = load_data(tmp_path, ("BTC",), start, end, WARMUP)["BTC"]
    files = d.info["files"]["1m"]
    assert files["missing"] == [] and files["ok"] == 1 and files["not_listed"] == 0
    times = [b.t for b in d.bars_1m()]
    assert times == list(range(d.seam, end, 60))                      # from the seam, every minute, to the end
    assert d.complete(start) and d.complete(d.seam)
    assert tf_end(d.seeds["1d"][-1].t, "1d") == d.seam                # the monthly 1d file, cut at the seam


# --- adversarial review: honesty fixes ------------------------------------------------------------

def test_a_position_open_across_a_real_gap_closes_risk_off_at_the_worse_of_its_stop_and_the_next_open(
        tmp_path, scripted):
    """Minutes missing from an unverified file are unknown: the stop may have been hit in them. The position
    must not ride through as if nothing happened (unknown never helps, rule 2): like the live engine's lost
    gap (6.14), it closes risk_off at the worse of its stop and the next price, marked gap_unreplayable."""
    hole = set(range(START + 30 * 60, START + 40 * 60, 60))
    write_history(tmp_path, symbols=("BTC",), drop={"BTC": hole}, unverified={("BTC", D)})
    bt, res = _run(tmp_path, symbols=("BTC",))
    nxt = _bar("BTC", START + 40 * 60, 60)
    for book in BOOKS:
        (trade,) = res.trades[book]
        assert trade.reason == "risk_off" and trade.meta.get("gap_unreplayable") is True
        assert trade.closed_at == START + 40 * 60
        assert trade.exit < min(nxt.o, trade.entry)                # booked at the stop side, never better
    assert res.meta["coverage"]["BTC"]["gap_minutes"] == len(hole)
    assert res.meta["counts"]["gap_closes"] == len(BOOKS)


def test_a_position_opened_after_a_gap_is_not_closed_by_it(tmp_path, scripted):
    hole = set(range(START + 1 * 60, START + 3 * 60, 60))          # before the 23:05 fill
    write_history(tmp_path, symbols=("BTC",), drop={"BTC": hole}, unverified={("BTC", D)})
    scripted.FIRE = {START + 3600 + 5 * 60: ("BTC",)}               # 00:05: decided long after the hole
    bt, res = _run(tmp_path, symbols=("BTC",))
    for book in BOOKS:
        assert all(t.reason != "risk_off" for t in res.trades[book])


def test_a_backtest_never_runs_past_the_data_it_was_given(tmp_path):
    """Minutes after load_data's end were never streamed; inside a complete file they would read as
    confirmed empty (no trades) and the report would claim a period the data does not cover."""
    write_history(tmp_path, symbols=("BTC",))
    data = load_data(tmp_path, ("BTC",), START, START + 1800, WARMUP)
    with pytest.raises(ValueError, match="past the data"):
        Backtester(PCFG, data, books=BOOKS, end=END)
    bt = Backtester(PCFG, data, books=BOOKS, end=START + 1200)       # a shorter run is fine
    assert bt.end == START + 1200


def test_a_whole_desk_run_follows_open_books_and_a_book_asked_for_by_name_trades_anyway(tmp_path, scripted):
    write_history(tmp_path, symbols=("BTC",))
    data = load_data(tmp_path, ("BTC",), START, END, WARMUP)
    pcfg = perps_section_config({"symbols": ["BTC"], "open_books": ["loose"]})
    desk = Backtester(pcfg, data).run()                          # the desk as it would run live
    assert desk.trades["loose"] and [b for b, rows in desk.trades.items() if rows] == ["loose"]
    alone = Backtester(pcfg, data, books=["base"]).run()         # research into a book the desk leaves off
    assert [t.opened_at for t in alone.trades["base"]] == [t.opened_at for t in desk.trades["loose"]]


def test_a_book_that_follows_another_trades_in_a_backtest_only_where_that_book_holds(tmp_path, scripted):
    scripted.FIRE = {START + STEP: ("BTC",), START + 3 * STEP: ("BTC",)}      # two long setups, ten minutes apart
    write_history(tmp_path, symbols=("BTC",))
    data = load_data(tmp_path, ("BTC",), START, END, WARMUP)
    free = Backtester(perps_section_config({"symbols": ["BTC"]}), data, books=["base", "loose"]).run()
    pcfg = perps_section_config({"symbols": ["BTC"], "guides": {"base": "loose"}})
    led = Backtester(pcfg, data, books=["base", "loose"]).run()
    (first,) = free.trades["base"]                               # on its own: in at the first setup
    (later,) = led.trades["base"]                                # following loose: only once loose is long
    assert first.opened_at < START + 3 * STEP <= later.opened_at
    assert [t.opened_at for t in led.trades["loose"]] == [t.opened_at for t in free.trades["loose"]]
    with pytest.raises(ValueError, match="base follows loose, which is not among the books that run"):
        Backtester(pcfg, data, books=["base"]).run()


def test_a_backtest_reports_the_setups_its_full_shadow_run_left_out(tmp_path, scripted, monkeypatch):
    # the filter table rests on the shadow run, so its reader must be told when it could not follow every setup
    scripted.FIRE = {START + STEP: ("BTC",), START + 3 * STEP: ("BTC",)}      # the first is still open at the second
    write_history(tmp_path, symbols=("BTC",))
    data = load_data(tmp_path, ("BTC",), START, END, WARMUP)
    pcfg = perps_section_config({"symbols": ["BTC"]})
    roomy = Backtester(pcfg, data, books=["base"]).run()
    assert roomy.meta["shadow_left_out"] == 0
    assert "left out because the shadow run was full" not in write_report(roomy, tmp_path / "roomy")[1].read_text()
    monkeypatch.setattr("ctmc.perps.book._SHADOW_MAX", 1)
    full = Backtester(pcfg, data, books=["base"]).run()
    assert full.meta["shadow_left_out"] == 1
    paths = write_report(full, tmp_path / "full")
    assert "1 setup was left out because the shadow run was full" in paths[1].read_text()
    assert json.loads(paths[0].read_text())["meta"]["shadow_left_out"] == 1


def test_a_missing_first_1m_file_of_a_listed_symbol_is_a_gap_not_a_listing(tmp_path):
    """BTC has years of seeded history, so its absent 1m file of the seam day is missing data, not "not
    listed yet": the report must list it as a gap and never claim BTC's history starts after it."""
    write_history(tmp_path, symbols=("BTC",), absent={("BTC", DM1)})
    data = load_data(tmp_path, ("BTC",), START, END, WARMUP)
    files = data["BTC"].info["files"]["1m"]
    assert files["not_listed"] == 0 and files["missing"] == [f"daily/klines/BTCUSDT/1m/BTCUSDT-1m-{DM1}.zip"]
    bt, res = _run(tmp_path, symbols=("BTC",))
    cov = res.meta["coverage"]["BTC"]
    assert cov["listed_from"] is None and "1m" not in cov["not_listed_files"]
    assert cov["gaps"] and cov["gaps"][0]["file"].endswith(f"{DM1}.zip")
    assert cov["gap_minutes"] == 1440 and cov["cleared_minutes"] == 0


def test_diff_journals_never_pairs_decisions_days_apart():
    """A trigger id names a level and comes back after a rearm, so the same (book, trigger, action) can be
    decided again days later. Pairing in time order alone would count a live entry and a replay entry two
    days apart as agreement (a retest difference). Rows pair only within the retest window plus two
    minutes; farther apart each is unpaired and compared on its own."""
    B = START + STEP
    live = [_dec("base", "t1", "enter", B + 60, maker=True), _dec("base", "t2", "skip", B, "score")]
    replay = [_dec("base", "t1", "enter", B + 2 * 86400, maker=True),
              _dec("base", "t2", "skip", B + 3 * 86400, "score")]
    out = diff_journals(live, replay, STEP)
    assert out["agreed"] == 0 and out["disagreements"] == 4 and out["differences"]["retest_fills"] == 0
    near = diff_journals(live, [_dec("base", "t1", "enter", B + 25 * 60, maker=True),
                                _dec("base", "t2", "skip", B, "score")], STEP)
    assert (near["agreed"], near["disagreements"], near["differences"]["retest_fills"]) == (2, 0, 1)
    wide = diff_journals(live, replay, STEP, window_s=4 * 86400)
    assert wide["agreed"] == 2


def test_parity_compares_the_same_window_on_both_sides(tmp_path, scripted, monkeypatch):
    """The live journal is read for [first boundary, end); the replay also decides at a boundary equal to
    the end (its entries could never fill). Those replay rows have no live counterpart by construction and
    must not count as disagreements."""
    path = tmp_path / "perps.sqlite"
    _parity_store(path)
    scripted.FIRE = {START + STEP: ("BTC",), P_END: ("BTC",)}     # the second one is refused: BTC is open
    monkeypatch.setattr(backtest, "Backtester", _Keep)
    parity(PCFG_BTC, path, P_START, P_END, clock=lambda: 1.0, calendar=[])
    decisions = _Keep.last.decisions
    assert any(d.ts == P_END and d.trigger_id for d in decisions)
    st = PerpsStore(path)
    for d in decisions:
        st.record_decision(d)
    st.close()
    res = parity(PCFG_BTC, path, P_START, P_END, clock=lambda: 2.0, calendar=[])
    assert (res["agreement"], res["disagreements"]) == (1.0, 0)


def test_a_normalization_reads_only_the_other_side_near_the_row():
    """A live row of the same trigger days earlier is not the other side of a replay row: it must not explain
    the replay row away as a live-only input (here the live spread of an entry three days before)."""
    B = START + STEP
    live = [_dec("base", "x", "enter", B, spread=0.0004), _dec("base", "y", "skip", B, "event",
                                                                blockers={"event": "CPI"})]
    replay = [_dec("base", "x", "skip", B + 3 * 86400, "room"), _dec("base", "y", "enter", B + 3 * 86400)]
    out = diff_journals(live, replay, STEP)
    assert out["differences"]["live_only_inputs"] == 1               # only the live event skip, on its own
    assert out["disagreements"] == 3 and [m["trigger_id"] for m in out["mismatches"]].count("x") == 2
    near = diff_journals(live, [_dec("base", "x", "skip", B, "room"), _dec("base", "y", "enter", B + 60)], STEP)
    assert near["differences"]["live_only_inputs"] == 4 and near["disagreements"] == 0
