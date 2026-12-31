"""The 24/7 perps paper engine (docs/PERPS_SPEC.md 6.21), fully offline and deterministic.

A fake hub stands in for the FeedHub: it serves made-up candles and funding history from a deterministic
price path, scripts trades, ctx samples, books, liquidations and the hub's callbacks (on_bars, on_empty,
on_gap_lost, on_venue), and reports the status rows, liquidation sources and blocks the engine reads. The
clock and the sleep are injected, the store is a file under tmp_path, and notify and movers are fakes.
Every number here is made up: no venue, address or owner record appears.
"""
from __future__ import annotations

import asyncio
import json
import math
import threading
import time
from datetime import datetime, timezone

import pytest

from ctmc import alerts
from ctmc.perps.config import PERPS_DEFAULTS, perps_section_config
from ctmc.perps.engine import PerpsEngine
from ctmc.perps.models import (TF_SECONDS, Bar, BookSnapshot, FeedStatus, Liquidation, MarketCtx, Setup,
                               Snapshot, StoreError, Trade)
from ctmc.perps.store import PerpsStore
from ctmc.perps.timing import REPLAYED


def utc(y, mo, d, h=0, mi=0, s=0) -> int:
    return int(datetime(y, mo, d, h, mi, s, tzinfo=timezone.utc).timestamp())


NOW = utc(2026, 12, 16, 0, 40)          # a Wednesday, 40 minutes past midnight UTC: a short replay from Tuesday
VENUE = "binance"
BASE = {"BTC": 90000.0, "ETH": 3200.0, "SOL": 150.0}
DIGITS = {"BTC": 1, "ETH": 2, "SOL": 3}
TELEGRAM = {"TELEGRAM_BOT_TOKEN": "123:fake", "TELEGRAM_OWNER_ID": "42", "TELEGRAM_CHAT_ID": "42",
            "CTMC_VERSION": "test123"}


def px(sym: str, t: float) -> float:
    """A made-up price path: three waves, the same at any resolution."""
    x = 0.004 * math.sin(t / 5400.0) + 0.002 * math.sin(t / 1300.0) + 0.0008 * math.sin(t / 170.0)
    return round(BASE[sym] * math.exp(x), DIGITS[sym])


def bar(sym: str, tf: str, t: int, src: str = VENUE) -> Bar:
    step = TF_SECONDS[tf]
    o, c = px(sym, t), px(sym, t + step)
    mid = px(sym, t + step / 2)
    h = round(max(o, c, mid) * 1.0004, DIGITS[sym])
    lo = round(min(o, c, mid) * 0.9996, DIGITS[sym])
    v = float(step // 60) * 4.0
    return Bar(t, o, h, lo, c, v, v * 0.5, step // 60 * 8, True, src)


def pcfg_for(symbols=("BTC",), books=("base", "loose"), **extra) -> dict:
    variants = {name: False for name in PERPS_DEFAULTS["variants"] if name not in books}
    cfg = {"symbols": list(symbols), "variants": variants}
    cfg.update(extra)
    return perps_section_config(cfg)


class Clock:
    def __init__(self, t: float = NOW) -> None:
        self.t = float(t)

    def __call__(self) -> float:
        return self.t


class FakeHub:
    """What the engine reads from the FeedHub, with scripted answers."""

    def __init__(self, clock: Clock, venue: str = VENUE, reach: float = 30 * 86400.0) -> None:
        self.clock = clock
        self.sink = None
        self.venue = None
        self._venue = venue
        self.reach = reach
        self.asked: list[tuple] = []
        self.funding_rows: dict[str, list[tuple]] = {}
        self.funding_fails = False
        self.rest_fails: set[str] = set()
        self.gaps: dict[str, set[int]] = {}          # minutes REST has no bar for (no trades)
        self.liq: dict[str, float] = {}
        self.blocks: dict[str, str] = {}
        self.extra_rows: list[FeedStatus] = []
        self.down: set[str] = set()                   # symbols whose trade stream is down

    def bind(self, sink) -> None:
        self.sink = sink

    async def choose_venue(self):
        self.venue = self._venue
        return self._venue

    async def backfill(self, symbol, tf, start, end):
        self.asked.append((symbol, tf, start, end))
        if tf in ("1w", "1M"):
            raise ValueError("backfill serves 1m to 1d only")
        if symbol in self.rest_fails:
            raise RuntimeError("REST is down")
        step = TF_SECONDS[tf]
        t = int(math.ceil(start / step) * step)
        out = []
        while t < end and t + step <= self.clock():
            if not (tf == "1m" and t in self.gaps.get(symbol, ())):
                out.append(bar(symbol, tf, t, self.venue or self._venue))
            t += step
        return out

    async def funding_history(self, symbol, start, end):
        if self.funding_fails:
            raise RuntimeError("funding history unavailable")
        return [r for r in self.funding_rows.get(symbol, []) if start <= r[0] < end]

    def rest_reach_s(self, venue):
        return self.reach

    async def run(self, symbols):
        while True:
            await asyncio.sleep(3600)

    def status(self):
        rows = [FeedStatus(self.venue or self._venue, "trades", s not in self.down, self.clock(), "streaming",
                           symbol=s) for s in ("BTC", "ETH", "SOL")]
        return rows + list(self.extra_rows)

    def liq_sources(self):
        return dict(self.liq)

    def blocked(self):
        return dict(self.blocks)


def make(tmp_path, *, symbols=("BTC",), books=("base", "loose"), clock=None, hub="fake", env=None,
         notify=None, movers=None, store=None, **extra):
    clock = clock or Clock()
    if hub == "fake":
        hub = FakeHub(clock)
    store = store or PerpsStore(tmp_path / "perps.sqlite")
    eng = PerpsEngine(pcfg_for(symbols, books, **extra), store, hub, clock=clock, notify=notify, movers=movers,
                      env=env if env is not None else {}, sleep=_no_sleep)
    return eng, clock, hub, store


async def _no_sleep(_s):
    await asyncio.sleep(0)


def run(coro):
    return asyncio.run(coro)


def trade(sym, ts, price=None, side="long", sz=0.01):
    return Trade(float(ts), price if price is not None else px(sym, ts), sz, side, VENUE)


def feed_seconds(eng, clock, hub, start, end, symbols=("BTC",), every=1):
    """Trades every `every` seconds on every symbol, a step each second (what run() does)."""
    async def go():
        for s in range(int(start), int(end)):
            clock.t = float(s)
            if s % every == 0:
                for sym in symbols:
                    eng.on_trade(sym, trade(sym, s), float(s))
            await eng.step(float(s))
    run(go())


def started(tmp_path, **kw):
    eng, clock, hub, store = make(tmp_path, **kw)
    run(eng.start(clock()))
    return eng, clock, hub, store


# --------------------------------------------------------------------------------------------- refusals

def test_a_non_paper_config_is_refused(tmp_path):
    store = PerpsStore(tmp_path / "p.sqlite")
    for bad in ({"mode": "live"}, {"paper": False}, {"live": True}):
        with pytest.raises(ValueError, match="paper only"):
            PerpsEngine({**pcfg_for(), **bad}, store, env={})
    with pytest.raises(ValueError, match="paper only"):
        PerpsEngine(pcfg_for(), store, env={"CTMC_PERPS_LIVE": "1"})


def test_disabled_writes_the_disabled_heartbeat_and_sleeps(tmp_path):
    store = PerpsStore(tmp_path / "p.sqlite")
    clock = Clock()
    slept = []

    async def sleep(s):
        slept.append(s)
        clock.t += s
        if len(slept) >= 70:
            eng.stop()
        await asyncio.sleep(0)

    eng = PerpsEngine(perps_section_config({"enabled": False}), store, None, clock=clock, sleep=sleep, env={})
    run(eng.run())
    health = store.get("perps_health")
    assert health["paper"] is True and health["disabled"] is True and health["ts"] >= NOW
    assert set(health) == {"ts", "paper", "disabled"}
    assert len(slept) >= 70                  # it slept instead of exiting (no restart loop)
    assert store.get("perps_starts") is None


def test_a_store_error_stops_the_engine_with_its_message(tmp_path):
    class Broken(PerpsStore):
        def positions(self, variant=None):
            raise StoreError("the perps store says schema version 9; it was left as it is")

    store = Broken(tmp_path / "p.sqlite")
    eng, clock, hub, _ = make(tmp_path, store=store)
    with pytest.raises(StoreError, match="schema version 9"):
        run(eng.run())


# --------------------------------------------------------------------------------------------- start

def test_start_seeds_every_timeframe_to_the_seam_and_never_asks_for_weeks_or_months(tmp_path):
    eng, clock, hub, store = started(tmp_path)
    seam = utc(2026, 12, 15)                      # 00:00 UTC yesterday
    seeded = [a for a in hub.asked if a[1] != "1m"]
    assert {a[1] for a in seeded} == {"5m", "15m", "30m", "1h", "4h", "1d"}
    assert all(a[3] == seam for a in seeded)      # nothing seeded past the seam
    assert not any(a[1] in ("1w", "1M") for a in hub.asked)
    assert any(a[1] == "5m" and a[2] == seam - 7000 * 300 for a in seeded)
    replay = [a for a in hub.asked if a[1] == "1m"]
    assert replay and replay[0][2] == seam
    # the store holds the seeded and replayed bars, all of the venue
    assert store.bars("BTC", "1d", src=VENUE)
    assert store.bars("BTC", "1m", since=seam, src=VENUE)[0].t == seam
    assert not store.bars("BTC", "1m", src="hyperliquid")
    # 1w and 1M were built from 1d, 10m from 5m
    assert eng.bars.closed("BTC", "1w") and eng.bars.closed("BTC", "10m")
    assert eng.bars.series("BTC", "10m").closed[0].t < seam
    assert eng.baselines["BTC"].z is not None
    assert store.get("perps_starts") == [float(NOW)]
    assert store.get("perps_venue") == VENUE


def test_seeding_uses_the_store_and_only_tops_up_from_rest(tmp_path):
    eng, clock, hub, store = started(tmp_path)
    clock.t += 3600
    hub2 = FakeHub(clock)
    eng2, _, _, _ = make(tmp_path, clock=clock, hub=hub2, store=store)
    run(eng2.start(clock()))
    seeded = [a for a in hub2.asked if a[1] != "1m"]
    assert not seeded                              # every timeframe was complete in the store at the same seam


def test_the_seam_moves_back_to_the_day_of_the_last_bar_when_positions_are_open(tmp_path):
    eng, clock, hub, store = started(tmp_path)
    open_long(eng, clock)
    store.put("perps_last_bar", {"BTC": utc(2026, 12, 13, 18)})
    clock.t = NOW + 120
    hub2 = FakeHub(clock)
    eng2, _, _, _ = make(tmp_path, clock=clock, hub=hub2, store=store)
    run(eng2.start(clock()))
    replay = [a for a in hub2.asked if a[1] == "1m"]
    assert replay[0][2] == utc(2026, 12, 13)


def test_restart_replay_is_idempotent(tmp_path):
    eng, clock, hub, store = started(tmp_path, books=("base",))
    pos = open_long(eng, clock)
    feed_seconds(eng, clock, hub, NOW + 2, NOW + 300)
    run(eng.shutdown())
    hour_row = (float(utc(2026, 12, 16, 1)) + 0.004, 0.0001, 8.0)     # a Hyperliquid-style row, ms late

    def counts():
        return tuple(store._rows(f"SELECT COUNT(*) FROM {t}")[0][0] for t in ("fills", "funding", "trades"))

    seen = []
    clock.t = NOW + 2 * 3600                         # down 1 h 55 min, a settlement inside the downtime
    for _ in range(3):                               # start three times on the same store
        h = FakeHub(clock)
        h.funding_rows = {"BTC": [hour_row]}
        e, _, _, _ = make(tmp_path, clock=clock, hub=h, store=store, books=("base",))
        run(e.start(clock()))
        run(e.shutdown())
        seen.append((counts(), [p.id for p in store.positions("base")], store.get("perps_last_bar")))
    assert seen[0] == seen[1] == seen[2]             # the second and third replays changed nothing
    fills, funding, trades = seen[0][0]
    assert funding <= 1                              # the settlement was paid once at most
    settled = store.settlements("BTC", NOW)
    assert settled and settled[0][0] == float(utc(2026, 12, 16, 1))      # placed on the hour
    if seen[0][1]:
        assert seen[0][1] == [pos.id] and funding == 1
        assert store.positions("base")[0].funding_ts == float(utc(2026, 12, 16, 1))


def test_after_a_fresh_start_the_books_begin_at_their_starting_money_on_the_history_the_store_kept(tmp_path):
    """perps.fresh_start (fresh.py) empties what the accounts wrote and leaves what the market left: the start
    that follows is an ordinary restart with nothing to restore."""
    from ctmc.perps import fresh
    eng, clock, hub, store = started(tmp_path, books=("base",), setup="07 Follow the buyers")
    open_long(eng, clock)                                         # the setup so far holds a trade
    feed_seconds(eng, clock, hub, NOW + 2, NOW + 300)
    run(eng.shutdown())
    assert [p.symbol for p in store.positions("base")] == ["BTC"] and store.get("perps_last_bar")
    clock.t = NOW + 600
    done = fresh.start_fresh(store, tmp_path, "08", clock())
    assert (done["archive"], done["open"]) == ("perps-archive/before-08", 1)
    hub2 = FakeHub(clock)
    eng2, _, _, _ = make(tmp_path, clock=clock, hub=hub2, store=store, books=("base",), setup="08 With the trend")
    run(eng2.start(clock()))
    broker = eng2.books[0].broker
    assert broker.positions == {} and broker.realized == 0.0 and broker.equity({}, clock(), 60.0) == 1000.0
    assert not [a for a in hub2.asked if a[1] != "1m"]            # every timeframe came from the store, not from REST
    h = store.get("perps_health")
    assert h["books"]["base"]["equity"] == 1000.0 and h["books"]["base"]["open"] == 0
    assert (h["setup"], h["setup_since"]) == ("08 With the trend", NOW + 600)
    assert store.get("perps_starts") == [float(NOW + 600)]        # the desk counts its starts from here
    assert store.trades() == [] and store.positions() == []       # and nothing was replayed into the new account


def test_an_unreplayable_gap_closes_open_positions_risk_off(tmp_path):
    eng, clock, hub, store = started(tmp_path, books=("base",))
    open_long(eng, clock)
    run(eng.shutdown())
    store.put("perps_last_bar", {"BTC": NOW})
    clock.t = NOW + 6 * 86400                       # six days later: REST reaches 5000 minutes only
    hub2 = FakeHub(clock, reach=5000 * 60.0)
    eng2, _, _, _ = make(tmp_path, clock=clock, hub=hub2, store=store, books=("base",))
    run(eng2.start(clock()))
    assert store.positions("base") == []
    closed = [t for t in store.trades("base") if t.reason == "risk_off"]
    assert closed and closed[0].meta.get("gap_unreplayable") is True
    replay = [a for a in hub2.asked if a[1] == "1m"]
    assert replay[0][2] == utc(2026, 12, 21)        # the seam fell back to yesterday


def test_the_replay_journals_how_many_minutes_it_replayed(tmp_path, caplog):
    eng, clock, hub, store = started(tmp_path, books=("base",))
    open_long(eng, clock)
    feed_seconds(eng, clock, hub, NOW + 2, NOW + 130)
    run(eng.shutdown())
    caplog.set_level("INFO", logger="ctmc.perps.engine")
    clock.t = NOW + 130 + 40 * 60                   # down for 40 minutes
    eng2, _, _, _ = make(tmp_path, clock=clock, hub=FakeHub(clock), store=store, books=("base",))
    run(eng2.start(clock()))
    assert f"replayed {eng2.replayed_min} min after restart" in caplog.text
    assert 40 <= eng2.replayed_min <= 42


# --------------------------------------------------------------------------------------------- helpers

def mk_setup(price, symbol="BTC", side="long", ts=NOW, stop_d=None, target_d=None, score=72.0):
    stop_d = stop_d or price * 0.006
    target_d = target_d or price * 0.03
    s = 1 if side == "long" else -1
    stop = price - s * stop_d
    level = price - s * stop_d / 3
    return Setup(symbol=symbol, side=side, ts=ts, kind="breakout", trigger_id=f"{symbol}:{side}:breakout:{level}",
                 score=score, entry=price, stop=stop, stops={"15m": stop}, target=price + s * target_d,
                 room_r={"15m": target_d / stop_d}, level=level, level_kind="pivot", atr=price * 0.004,
                 coverage=1.0, components={"trend": 0.8, "setup": 0.6}, reasons=["a made-up breakout"],
                 blockers={}, features={"target_kind": "level", "stop_pct": {"15m": stop_d / price}})


def open_long(eng, clock, symbol="BTC", book="base"):
    """Queue a market entry in a book (as a decision would) and fill it with the next trade."""
    b = next(x for x in eng.books if x.name == book)
    t = clock()
    price = px(symbol, t)
    setup = mk_setup(price, symbol, ts=t)
    assert b.consider(setup, Snapshot(symbol=symbol, ts=t, price=price, venue=VENUE), t) is None
    clock.t = t + 1
    eng.on_trade(symbol, trade(symbol, t + 1), t + 1)
    assert symbol in b.broker.positions
    return b.broker.positions[symbol]


# --------------------------------------------------------------------------------------------- decisions

def test_a_book_that_follows_another_reads_that_books_trades_in_the_engine(tmp_path):
    eng, clock, hub, store = started(tmp_path, guides={"base": "loose"})
    base = next(b for b in eng.books if b.name == "base")

    def ask(stop_frac):
        t = clock()
        price = px("BTC", t)
        return base.consider(mk_setup(price, ts=t, stop_d=price * stop_frac),
                             Snapshot(symbol="BTC", ts=t, price=price, venue=VENUE), t)

    d = ask(0.006)
    assert (d.action, d.code, d.reason) == ("skip", "guide", "the loose book holds no BTC trade")
    open_long(eng, clock, book="loose")
    assert ask(0.007) is None                                    # queued: loose is long BTC now


def test_boundary_decisions_are_made_as_of_the_bar_end(tmp_path):
    eng, clock, hub, store = started(tmp_path, symbols=("BTC", "ETH"))
    boundary = NOW + 300                            # 00:45 is the next 5m boundary
    batches = []
    real = eng._absorb

    def spy(rep):
        batches.extend(rep.batches)
        real(rep)

    eng._absorb = spy
    feed_seconds(eng, clock, hub, NOW + 1, boundary + 20, symbols=("BTC", "ETH"), every=3)
    assert batches
    b = batches[0]
    assert b.now == boundary and not b.late and set(b.symbols) == {"BTC", "ETH"}
    assert boundary <= b.at <= boundary + eng.pcfg["decision_max_delay_s"]
    assert all(s.ts == boundary for s in b.snaps.values())


def test_a_late_batch_after_on_empty_decides_as_of_the_boundary_before_held_trades_fill(tmp_path):
    eng, clock, hub, store = started(tmp_path, symbols=("BTC", "ETH"))
    boundary = NOW + 300
    batches = []
    real = eng._absorb

    def spy(rep):
        batches.extend(rep.batches)
        real(rep)

    eng._absorb = spy
    hub.down = {"ETH"}                                # ETH's stream is down: it is not flushed

    async def go():
        for s in range(NOW + 1, boundary + 8):
            clock.t = float(s)
            eng.on_trade("BTC", trade("BTC", s), float(s))
            if s < boundary - 60:                      # ETH's last minute had no trades
                eng.on_trade("ETH", trade("ETH", s), float(s))
            await eng.step(float(s))
        # the hub's backfill confirms ETH's last minute empty, then releases the held trade
        clock.t = boundary + 6.0
        eng.on_empty("ETH", boundary - 60, boundary)
        eng.on_trade("ETH", trade("ETH", boundary + 1), boundary + 6.0)
        await eng.step(boundary + 6.0)
    run(go())
    late = [b for b in batches if b.late]
    assert batches[0].symbols == ["BTC"] and batches[0].now == boundary
    assert late and late[0].symbols == ["ETH"] and late[0].now == boundary
    assert late[0].snaps["ETH"].ts == boundary


def test_a_decision_too_late_is_journaled_replayed(tmp_path):
    eng, clock, hub, store = started(tmp_path, symbols=("BTC", "ETH"))
    boundary = NOW + 300
    hub.down = {"ETH"}
    run_until = boundary + 30

    async def go():
        for s in range(NOW + 1, run_until):
            clock.t = float(s)
            eng.on_trade("BTC", trade("BTC", s), float(s))
            if s < boundary - 60:
                eng.on_trade("ETH", trade("ETH", s), float(s))
            await eng.step(float(s))
        clock.t = run_until + 1.0
        eng.on_empty("ETH", boundary - 60, boundary)   # the backfill came too late
        await eng.step(clock.t)
    run(go())
    skipped = [d for d in store.decisions(variant="base") if d.code == "replayed"]
    assert skipped and skipped[0].symbol == "ETH" and skipped[0].ts == boundary and skipped[0].reason == REPLAYED


def test_blackout_minutes_cancel_waiting_entries(tmp_path):
    eng, clock, hub, store = started(tmp_path)
    # 08:25-08:50 New York (13:25 UTC in December) is a fixed window when no calendar is known
    t = utc(2026, 12, 16, 13, 24, 30)
    clock.t = t
    run(eng.step(t))                                   # every minute's turn up to 13:24 has run
    b = eng.books[0]
    price = px("BTC", t)
    setup = mk_setup(price, ts=t)
    assert b.consider(setup, Snapshot(symbol="BTC", ts=t, price=price, venue=VENUE), t) is None
    assert b.pending
    for s_ in range(t + 1, t + 50):                   # 13:25 is also a boundary: its turn waits until it settles
        clock.t = float(s_)
        run(eng.step(float(s_)))
    assert not b.pending
    cancels = [d for d in store.decisions(variant="base") if d.code == "event"]
    assert [d.ts for d in cancels] == [float(utc(2026, 12, 16, 13, 25))]


def test_late_bars_go_to_on_late_bar_and_are_saved(tmp_path):
    eng, clock, hub, store = started(tmp_path, books=("base",))
    calls = []
    b = eng.books[0]
    orig = b.on_late_bar

    def spy(symbol, bar_, ts):
        calls.append((symbol, bar_.t))
        return orig(symbol, bar_, ts)

    b.on_late_bar = spy
    feed_seconds(eng, clock, hub, NOW + 1, NOW + 200)
    old = NOW - 600
    late = Bar(old, 1.0, 2.0, 0.5, 1.5, 9.0, 4.0, 3, True, VENUE)
    eng.on_bars("BTC", "1m", [late], True)
    run(eng.step(clock()))
    assert calls == [("BTC", old)]
    assert [x for x in store.bars("BTC", "1m", since=old) if x.t == old][0].c == 1.5


def test_bars_closed_live_are_saved_and_perps_last_bar_moves(tmp_path):
    eng, clock, hub, store = started(tmp_path)
    feed_seconds(eng, clock, hub, NOW + 1, NOW + 400)
    rows = store.bars("BTC", "1m", since=NOW)
    assert [r.t for r in rows][:5] == [NOW, NOW + 60, NOW + 120, NOW + 180, NOW + 240]
    assert store.bars("BTC", "5m", since=NOW)[0].t == NOW
    last = store.get("perps_last_bar")
    assert last["BTC"] >= NOW + 300 - 60


# ----------------------------------------------------------------------------------- venue, liquidations, funding

def test_a_venue_switch_builds_a_new_store_and_keeps_the_books(tmp_path):
    eng, clock, hub, store = started(tmp_path, books=("base",))
    pos = open_long(eng, clock)
    old_bars, old_seq = eng.bars, eng.seq
    clock.t += 30
    hub._venue = hub.venue = "hyperliquid"
    eng.on_venue("hyperliquid", "binance stream and REST down for 300 s")
    assert "venue_switch" in eng.state.stale_extra
    eng.on_trade("BTC", Trade(clock(), px("BTC", clock()), 0.01, "long", "hyperliquid"), clock())   # held
    run(eng.step(clock()))
    assert eng.venue == "hyperliquid" and eng.bars is not old_bars and eng.seq is not old_seq
    assert eng.bars.venue == "hyperliquid" and eng.state.venue == "hyperliquid"
    assert "venue_switch" not in eng.state.stale_extra
    assert eng.seq.books is eng.books or eng.seq.books == eng.books
    assert eng.books[0].broker.positions["BTC"].id == pos.id
    assert store.bars("BTC", "1d", src="hyperliquid")
    assert eng._held is None
    assert store.get("perps_venue") == "hyperliquid"


def test_a_lost_gap_closes_positions_opened_before_it_at_the_next_trade(tmp_path):
    eng, clock, hub, store = started(tmp_path, books=("base",))
    pos = open_long(eng, clock)
    feed_seconds(eng, clock, hub, NOW + 2, NOW + 100)
    eng.on_gap_lost("BTC", NOW + 120, NOW + 240)
    assert "BTC" in eng.books[0].broker.positions        # waits for the next price
    clock.t = NOW + 300
    eng.on_trade("BTC", trade("BTC", NOW + 300), NOW + 300)
    feed_seconds(eng, clock, hub, NOW + 301, NOW + 320)
    assert "BTC" not in eng.books[0].broker.positions
    row = [t for t in store.trades("base") if t.id == pos.id][-1]
    assert row.reason == "risk_off" and row.meta.get("gap_unreplayable") is True
    assert eng.health(clock())["lost_gaps"][0]["start"] == NOW + 120


def test_a_lost_gap_without_a_trade_closes_at_the_last_price_after_a_minute(tmp_path):
    eng, clock, hub, store = started(tmp_path, books=("base",))
    open_long(eng, clock)
    feed_seconds(eng, clock, hub, NOW + 2, NOW + 20)
    eng.on_gap_lost("BTC", NOW - 600, NOW + 60)
    hub.down = {"BTC"}

    async def go():
        for s_ in range(NOW + 20, NOW + 90):
            clock.t = float(s_)
            await eng.step(float(s_))
    run(go())
    assert "BTC" not in eng.books[0].broker.positions


def test_liq_since_is_copied_from_the_hub_for_every_snapshot(tmp_path):
    eng, clock, hub, store = started(tmp_path)
    hub.liq = {"bybit": NOW - 7 * 3600.0}
    feed_seconds(eng, clock, hub, NOW + 1, NOW + 3)
    assert eng.state.liq_since == {"bybit": NOW - 7 * 3600.0}
    hub.liq = {}                                         # the stream dropped
    feed_seconds(eng, clock, hub, NOW + 3, NOW + 5)
    assert eng.state.liq_since == {}


def test_liquidations_are_totalled_by_their_own_time(tmp_path):
    eng, clock, hub, store = started(tmp_path)
    clock.t = NOW + 1800
    eng.on_liquidation(Liquidation("BTC", NOW + 1790, "okx", "long", 90000.0, 1.0))
    eng.on_liquidation(Liquidation("BTC", NOW + 1790 - 20 * 60, "okx", "long", 90000.0, 2.0))   # 20 min late
    eng.on_liquidation(Liquidation("BTC", NOW - 7 * 3600, "okx", "long", 90000.0, 5.0))        # too old
    rows = list(eng.state.liq[("okx", "BTC", "long")])
    buckets = [r[0] for r in rows]
    assert buckets == sorted(buckets) and len(rows) == 2
    assert rows[0][0] == (NOW + 1790 - 1200) // 300 * 300 and rows[0][1] == 180000.0


def test_live_funding_is_placed_on_the_hour_with_the_rate_before_it(tmp_path):
    eng, clock, hub, store = started(tmp_path, books=("base",))
    pos = open_long(eng, clock)
    hour = utc(2026, 12, 16, 8)
    clock.t = hour - 30
    eng.on_ctx(MarketCtx("BTC", hour - 30, VENUE, mark=px("BTC", hour - 30), funding_rate=0.0002,
                         funding_interval_h=8.0, open_interest=1000.0))
    eng._last_px["BTC"] = (px("BTC", hour - 30), hour - 30)
    run(eng.step(hour - 29))
    clock.t = hour + 1
    eng.on_trade("BTC", trade("BTC", hour + 0.5), hour + 1)
    for s in range(hour + 1, hour + 15):              # the boundary at 08:00 settles, then its minute's turn pays
        clock.t = float(s)
        run(eng.step(float(s)))
    rows = store.settlements("BTC", hour - 10)
    assert rows and rows[0][0] == float(hour) and rows[0][1] == 0.0002
    paid = store._rows("SELECT ts, rate, position_id FROM funding")
    assert paid == [(float(hour), 0.0002, pos.id)]
    assert store.positions("base")[0].funding_ts == float(hour)


def test_a_stale_rate_is_stored_as_an_estimate(tmp_path):
    eng, clock, hub, store = started(tmp_path, books=("base",))
    hour = utc(2026, 12, 16, 8)
    clock.t = hour - 600
    eng.on_ctx(MarketCtx("BTC", hour - 600, VENUE, mark=px("BTC", hour - 600), funding_rate=0.0003,
                         funding_interval_h=8.0))
    clock.t = hour + 2
    run(eng.step(hour + 2))
    est = store._rows("SELECT ts, rate, estimated FROM settlements WHERE symbol = 'BTC' AND ts = ?", (float(hour),))
    assert est == [(float(hour), 0.0003, 1)]


def test_blocked_sources_and_rate_limits_show_in_health(tmp_path):
    eng, clock, hub, store = started(tmp_path)
    hub.blocks = {"binance": "blocked in this region (HTTP 451); skipped until restart"}
    hub.extra_rows = [FeedStatus("okx", "liquidations", False, None, "reconnecting after: HTTP 429 slow down"),
                      FeedStatus("polymarket", "polymarket", True, NOW, "page 2 failed: HTTP 500")]
    h = eng.health(clock())
    assert h["blocked"] == hub.blocks
    assert h["rate_limits"] and h["rate_limits"][0]["source"] == "okx"
    assert h["notes"] == ["page 2 failed: HTTP 500"]


# --------------------------------------------------------------------------------------------- health

def test_health_has_the_spec_keys_units_and_nulls(tmp_path):
    eng, clock, hub, store = started(tmp_path, symbols=("BTC", "ETH"), env=dict(TELEGRAM))
    (tmp_path / "perps-parity.json").write_text(json.dumps({"agreement": 0.982, "ts": NOW - 100}))
    feed_seconds(eng, clock, hub, NOW + 1, NOW + 70, symbols=("BTC", "ETH"))
    h = store.get("perps_health")
    for key in ("ts", "version", "started_at", "paper", "disabled", "venue", "books", "market", "intel", "feeds",
                "errors_1h", "loop_lag_ms", "decisions_1h", "cpu_pct_1h", "rss_mb", "best_skip_1h", "parity"):
        assert key in h, key
    assert h["paper"] is True and h["disabled"] is False and h["venue"] == VENUE
    assert 0 <= clock() - h["ts"] <= 45                        # fresh for the desk
    assert h["started_at"] == NOW and h["version"] == "test123"
    assert set(h["books"]) == {"base", "loose"}
    assert set(h["books"]["base"]) == {"equity", "open", "open_risk", "day_net", "paused", "trades", "opens"}
    row = h["market"]["BTC"]
    assert set(row) >= {"price", "chg_1h", "chg_24h", "trends", "funding_8h", "oi_chg_1h", "buy_ratio_1h",
                        "volume_z", "regime", "liq_1h", "readiness", "skew_s"}
    assert set(row["trends"]) == {"1d", "4h", "1h", "15m", "5m", "1m"}
    assert all(v in (1, 0, -1, None) for v in row["trends"].values())
    assert row["price"] > 0 and (row["chg_1h"] is None or abs(row["chg_1h"]) < 1)
    assert row["liq_1h"] is None                               # no liquidation source has warmed up
    assert row["funding_8h"] is None                           # nothing settled or polled yet
    assert isinstance(row["readiness"], list)
    assert row["buy_ratio_1h"] is None or 0 <= row["buy_ratio_1h"] <= 1
    assert h["parity"] == {"ts": NOW - 100, "agreement": 0.982}
    assert h["feeds"] and {"source", "kind", "symbol", "ok", "age_s", "detail"} == set(h["feeds"][0])
    assert h["rss_mb"] is None or h["rss_mb"] > 0
    assert h["errors_1h"] == 0
    json.dumps(h, allow_nan=False)                            # no NaN or Infinity in the beat


def test_parity_is_read_at_most_64_kb(tmp_path):
    eng, clock, hub, store = started(tmp_path)
    (tmp_path / "perps-parity.json").write_text(json.dumps({"agreement": 0.5, "ts": 1, "pad": "x" * 70000}))
    assert eng.health(clock())["parity"] is None


def test_perps_starts_keeps_the_last_50(tmp_path):
    store = PerpsStore(tmp_path / "perps.sqlite")
    store.put("perps_starts", [float(i) for i in range(60)])
    eng, clock, hub, _ = make(tmp_path, store=store)
    run(eng.start(clock()))
    starts = store.get("perps_starts")
    assert len(starts) == 50 and starts[-1] == float(NOW) and starts[0] == 11.0


def test_the_heartbeat_names_the_setup_since_when_it_runs_and_which_books_open_trades(tmp_path):
    eng, clock, hub, store = started(tmp_path, setup="07 Long holds only", open_books=["loose"])
    h = store.get("perps_health")
    assert (h["setup"], h["setup_since"]) == ("07 Long holds only", NOW)
    assert {name: row["opens"] for name, row in h["books"].items()} == {"base": False, "loose": True}


def test_a_setup_keeps_its_start_through_restarts_and_new_code_until_its_name_changes(tmp_path):
    store = PerpsStore(tmp_path / "perps.sqlite")

    def start(at, version, setup):
        eng, clock, _, _ = make(tmp_path, store=store, clock=Clock(at), env={"CTMC_VERSION": version}, setup=setup)
        run(eng.start(clock()))
        return eng.health(clock())["setup_since"]

    assert start(NOW, "aaa", "07 Long holds only") == NOW
    assert start(NOW + 600, "aaa", "07 Long holds only") == NOW              # a restart
    assert start(NOW + 1200, "bbb", "07 Long holds only") == NOW             # new code, the same settings
    assert start(NOW + 1800, "ccc", "08 Something else") == NOW + 1800
    assert store.get("perps_setups") == [{"name": "07 Long holds only", "version": "aaa", "since": NOW},
                                         {"name": "07 Long holds only", "version": "bbb", "since": NOW + 1200},
                                         {"name": "08 Something else", "version": "ccc", "since": NOW + 1800}]


def test_a_setup_without_a_name_starts_over_with_each_version(tmp_path):
    store = PerpsStore(tmp_path / "perps.sqlite")
    store.put("perps_setups", "not a list")                                 # a corrupt row starts a new record
    for at, version, since in ((NOW, "aaa", NOW), (NOW + 600, "aaa", NOW), (NOW + 1200, "bbb", NOW + 1200)):
        eng, clock, _, _ = make(tmp_path, store=store, clock=Clock(at), env={"CTMC_VERSION": version})
        run(eng.start(clock()))
        assert eng.health(clock())["setup_since"] == since


# --------------------------------------------------------------------------------------------- alerts

def test_alert_state_round_trips_and_movers_run_in_a_worker_thread_with_a_skipped_poll(tmp_path):
    gate = threading.Event()
    calls = []

    def movers():
        calls.append(threading.current_thread() is threading.main_thread())
        gate.wait(5)
        return [{"symbol": "WIF", "mint": "MINT_A", "price": 2.0, "h1": 25.0, "h24": 40.0,
                 "liquidity_usd": 1e6, "url": "https://dexscreener.com/solana/x"}]

    sent = []
    eng, clock, hub, store = started(tmp_path, env=dict(TELEGRAM), notify=lambda text: sent.append(text) or True,
                                     movers=movers)
    store.put("alert_state", {"v": 1, "last": {}, "sent": []})

    async def go():
        await eng.step(clock())                   # the first poll starts and blocks in its thread
        await asyncio.sleep(0.05)
        clock.t += eng._acfg["poll_s"] + 1
        await eng.step(clock())                   # still running: this poll is skipped
        gate.set()
        for _ in range(200):
            await asyncio.sleep(0.01)
            if eng._mover_task.done() and not eng._alerts:
                break
        await eng.shutdown()
    run(go())
    assert calls == [False]                       # once, off the event loop's thread
    assert eng.mover_skipped == 1
    state = store.get("alert_state")
    assert "WIF:up" in state["last"] and state["sent"]
    assert any("WIF" in s for s in sent)


def test_trade_alerts_for_opens_partials_and_the_combined_final_row(tmp_path):
    sent = []
    eng, clock, hub, store = started(tmp_path, books=("base", "scale"), env=dict(TELEGRAM),
                                     notify=lambda text: sent.append(text) or True)
    open_long(eng, clock, book="base")
    open_long(eng, clock, book="scale")              # not in alerts.trade_books: no alert
    b = eng.books[0]
    pos = b.broker.positions["BTC"]
    run(eng.step(clock()))
    run(asyncio.sleep(0))

    async def drain():
        await eng.step(clock())
        for _ in range(100):
            await asyncio.sleep(0.005)
            if not eng._alerts and (eng._alert_task is None or eng._alert_task.done()):
                break
    run(drain())
    opens = [s for s in sent if "LONG BTC" in s]
    assert len(opens) == 1 and "base" in opens[0]
    # a partial close, then the final close through the stop
    t = clock() + 5
    clock.t = t
    piece = b.broker.close("BTC", pos.entry * 1.01, t, "partial", 0.5)
    eng._on_entry(("base", "BTC", "closed", piece))
    clock.t = t + 5
    stop = b.broker.positions["BTC"].stop
    eng.on_trade("BTC", trade("BTC", t + 5, price=round(stop * 0.99, 1)), t + 5)
    run(drain())
    # each alert's first line is the trade line; the journal's plain-English why follows (alerts.explain, 6.22)
    partials = [s for s in sent if "PARTIAL" in s]
    assert [s.split("\n", 1)[0] for s in partials] == [alerts.trade_alert("close", "base", piece)]
    assert "\n" not in partials[0]
    final = [s for s in sent if "CLOSED BTC" in s or "❌" in s and "PARTIAL" not in s]
    combined = b.broker.recent_positions(1)[0]
    last_piece = [t for t in store.trades("base") if t.id == pos.id and not t.partial][-1]
    assert combined.piece == 0 and combined.net != last_piece.net
    # the whole position, not the last piece
    assert [s.split("\n", 1)[0] for s in final] == [alerts.trade_alert("close", "base", combined)]
    assert "\n" not in final[0]


def test_no_alerts_without_the_telegram_owner_settings(tmp_path):
    sent = []
    eng, clock, hub, store = started(tmp_path, env={}, notify=lambda t: sent.append(t) or True)
    assert eng.alerts_on is False
    open_long(eng, clock)
    run(eng.step(clock()))
    assert sent == [] and not eng._alerts


# --------------------------------------------------------------------------------------------- shutdown

def test_shutdown_journals_dropped_entries_and_keeps_positions(tmp_path):
    eng, clock, hub, store = started(tmp_path, books=("base",))
    pos = open_long(eng, clock)
    b = eng.books[0]
    t = clock()
    price = px("ETH", t)
    setup = mk_setup(price, "ETH", ts=t)
    b.pending["ETH"] = __import__("ctmc.perps.models", fromlist=["PendingOrder"]).PendingOrder(
        kind="entry", symbol="ETH", variant="base", created_at=t, expires_at=t + 60, setup=setup, venue=VENUE)
    run(eng.shutdown())
    dropped = [d for d in store.decisions(variant="base") if d.code == "shutdown"]
    assert dropped and dropped[0].symbol == "ETH"
    assert [p.id for p in store.positions("base")] == [pos.id]
    assert not b.pending


def test_sigterm_stops_run_cleanly(tmp_path):
    eng, clock, hub, store = make(tmp_path)
    steps = []

    async def sleep(s):
        clock.t += max(s, 0.001)
        steps.append(clock.t)
        if len(steps) == 5:
            eng.stop()                               # what the SIGTERM handler calls
        await asyncio.sleep(0)

    eng.sleep = sleep
    run(eng.run())
    assert eng._stopping and store.get("perps_health")["paper"] is True
    assert len(steps) >= 5


# --------------------------------------------------------------------------------------------- simulated live

class VirtualTime:
    """A clock and a sleep for many coroutines: sleep(d) wakes at now + d, and time jumps to the next waiter
    once everything else is idle."""

    def __init__(self, t: float) -> None:
        self.t = float(t)
        self._q: list = []
        self._n = 0

    def __call__(self) -> float:
        return self.t

    async def sleep(self, d: float) -> None:
        fut = asyncio.get_running_loop().create_future()
        self._n += 1
        import heapq
        heapq.heappush(self._q, (self.t + max(0.0, d), self._n, fut))
        await fut

    async def drive(self, until: float, task=None) -> None:
        import heapq
        while self.t < until:
            for _ in range(8):
                await asyncio.sleep(0)
            if task is not None and task.done():
                return
            if not self._q:
                await asyncio.sleep(0.001)
                continue
            wake, _, fut = heapq.heappop(self._q)
            self.t = max(self.t, wake)
            if not fut.done():
                fut.set_result(None)


class SimHub(FakeHub):
    """A hub that streams made-up trades, ctx and books through the sink on virtual time."""

    def __init__(self, vt: VirtualTime, symbols) -> None:
        super().__init__(vt)
        self.vt = vt
        self.symbols = symbols
        self.trades = 0

    async def run(self, symbols):
        n = 0
        while True:
            await self.vt.sleep(1.0)
            t = self.vt()
            for i, sym in enumerate(self.symbols):
                for k in range(3):
                    ts = t - 0.9 + 0.3 * k
                    self.sink.on_trade(sym, Trade(ts, px(sym, ts), 0.01 + 0.001 * k, "long" if k % 2 else "short",
                                                  VENUE), t)
                    self.trades += 1
                if n % 15 == i:
                    self.sink.on_ctx(MarketCtx(sym, t, VENUE, mark=px(sym, t), funding_rate=0.0001,
                                               funding_interval_h=8.0, open_interest=1000.0 + n))
                if n % 10 == i:
                    p = px(sym, t)
                    self.sink.on_book(BookSnapshot(sym, t, VENUE, [(p * 0.9999, 1.0)], [(p * 1.0001, 1.0)]))
            n += 1


def simulate(tmp_path, seconds: int, symbols=("BTC", "ETH", "SOL"), books=None):
    vt = VirtualTime(NOW)
    hub = SimHub(vt, symbols)
    store = PerpsStore(tmp_path / "perps.sqlite")
    books = books or tuple(PERPS_DEFAULTS["variants"])
    eng = PerpsEngine(pcfg_for(symbols, books), store, hub, clock=vt, sleep=vt.sleep, env={})
    steps = []
    real_step = eng.step

    async def timed(now):
        t0 = time.process_time()
        await real_step(now)
        steps.append(time.process_time() - t0)

    eng.step = timed

    async def go():
        task = asyncio.ensure_future(eng.run())
        await vt.drive(NOW + seconds, task)
        eng.stop()
        await vt.drive(vt() + 30, task)
        await task
    run(go())
    return eng, store, hub, steps


def test_simulated_live_run_through_run(tmp_path):
    eng, store, hub, steps = simulate(tmp_path, 20 * 60, symbols=("BTC", "ETH"), books=("base", "loose", "retest"))
    h = store.get("perps_health")
    assert h["paper"] is True and h["errors_1h"] == 0
    assert h["decisions_1h"] >= 0 and hub.trades > 0
    assert store.bars("BTC", "5m", since=NOW)                 # closed bars saved as they closed
    last = store.get("perps_last_bar")
    assert last["BTC"] >= NOW + 18 * 60
    boundaries = [d for d in store.decisions() if d.code == "replayed"]
    assert not boundaries                                      # every boundary decided on time
    assert len(steps) >= 20 * 60 - 5
    assert store._rows("SELECT COUNT(*) FROM ctx")[0][0] >= 30            # one sample per symbol per minute


# --------------------------------------------------------------------------------------------- review: robustness

def open_wide(eng, clock, symbol="BTC", book="base"):
    """Like open_long, with a stop and target far enough that the made-up price path never reaches them."""
    b = next(x for x in eng.books if x.name == book)
    t = clock()
    price = px(symbol, t)
    setup = mk_setup(price, symbol, ts=t, stop_d=price * 0.02, target_d=price * 0.2)
    assert b.consider(setup, Snapshot(symbol=symbol, ts=t, price=price, venue=VENUE), t) is None
    clock.t = t + 1
    eng.on_trade(symbol, trade(symbol, t + 1), t + 1)
    assert symbol in b.broker.positions
    return b.broker.positions[symbol]


def hl_trade(sym, ts, price=None):
    return Trade(float(ts), price if price is not None else px(sym, ts), 0.01, "long", "hyperliquid")


def test_a_failed_venue_switch_is_tried_again_and_never_leaves_the_engine_holding(tmp_path):
    eng, clock, hub, store = started(tmp_path, books=("base",))
    clock.t += 30
    hub._venue = hub.venue = "hyperliquid"
    eng.on_venue("hyperliquid", "binance down")
    real_seed, calls = eng._seed, []

    async def flaky(venue, seam, now):
        calls.append(venue)
        if len(calls) == 1:
            raise RuntimeError("the store hiccuped")
        return await real_seed(venue, seam, now)

    eng._seed = flaky
    run(eng.step(clock()))                               # the first try fails

    async def go():
        for s in range(int(clock()) + 1, int(clock()) + 120):
            clock.t = float(s)
            eng.on_trade("BTC", hl_trade("BTC", s), float(s))
            await eng.step(float(s))
    run(go())
    assert len(calls) >= 2                               # tried again
    assert eng.venue == "hyperliquid" and eng.bars.venue == "hyperliquid"
    assert eng._held is None and eng._switch_to is None
    assert "venue_switch" not in eng.state.stale_extra
    assert eng.bars.last_1m("BTC") is not None and eng.bars.last_1m("BTC") >= int(clock()) - 180


def test_a_switch_back_to_the_current_venue_before_the_step_is_not_ignored(tmp_path):
    eng, clock, hub, store = started(tmp_path, books=("base",))
    clock.t += 30
    hub._venue = hub.venue = "hyperliquid"
    eng.on_venue("hyperliquid", "binance down")
    hub._venue = hub.venue = VENUE
    eng.on_venue(VENUE, "hyperliquid down too")          # the hub is back on binance before the next step
    run(eng.step(clock()))
    assert eng.venue == VENUE and eng.bars.venue == VENUE and eng.state.venue == VENUE
    assert eng._held is None and eng._switch_to is None


def test_a_second_switch_during_a_switch_ends_on_the_hubs_venue(tmp_path):
    eng, clock, hub, store = started(tmp_path, books=("base",))
    clock.t += 30
    hub._venue = hub.venue = "hyperliquid"
    eng.on_venue("hyperliquid", "binance down")
    real_seed = eng._seed
    flipped = []

    async def seed_and_flip(venue, seam, now):
        out = await real_seed(venue, seam, now)
        if not flipped:                                  # while the engine seeds hyperliquid, the hub moves back
            flipped.append(venue)
            eng.on_trade("BTC", hl_trade("BTC", clock()), clock())
            hub._venue = hub.venue = VENUE
            eng.on_venue(VENUE, "hyperliquid down too")
            eng.on_trade("BTC", trade("BTC", clock() + 0.5), clock() + 0.5)
        return out

    eng._seed = seed_and_flip
    for s in range(3):
        clock.t += 1
        run(eng.step(clock()))
    assert flipped == ["hyperliquid"]
    assert eng.venue == VENUE and eng.bars.venue == VENUE and eng.state.venue == VENUE
    assert eng._held is None and eng._switch_to is None
    assert "venue_switch" not in eng.state.stale_extra


def test_a_settlement_on_the_hour_while_the_start_replays_is_paid(tmp_path):
    eng, clock, hub, store = started(tmp_path, books=("base",))
    pos = open_wide(eng, clock)
    feed_seconds(eng, clock, hub, NOW + 2, NOW + 60)
    run(eng.shutdown())
    hour = utc(2026, 12, 16, 1)
    store.record_settlement("BTC", utc(2026, 12, 16, 0), 0.0001, 1.0, VENUE, False)      # an hourly venue
    store.record_ctx(MarketCtx("BTC", hour - 120, VENUE, mark=px("BTC", hour - 120), funding_rate=0.0002,
                               funding_interval_h=1.0, open_interest=1000.0))
    clock.t = hour - 10                                  # starts 10 s before the hour ...

    class SlowHub(FakeHub):
        async def backfill(self, symbol, tf, start, end):
            out = await super().backfill(symbol, tf, start, end)
            if tf == "1m":
                self.clock.t += 30                       # ... and the replay's REST takes 30 s
            return out

    h2 = SlowHub(clock)
    eng2, _, _, _ = make(tmp_path, clock=clock, hub=h2, store=store, books=("base",))
    run(eng2.start(clock()))
    assert clock() > hour

    async def go():
        for s in range(int(clock()), int(clock()) + 20):
            clock.t = float(s)
            eng2.on_trade("BTC", trade("BTC", s), float(s))
            await eng2.step(float(s))
    run(go())
    assert [r[0] for r in store.settlements("BTC", hour - 1)] == [float(hour)]
    paid = store._rows("SELECT ts, position_id FROM funding WHERE ts = ?", (float(hour),))
    assert paid == [(float(hour), pos.id)]


def test_a_late_or_foreign_trade_never_reaches_the_books(tmp_path):
    eng, clock, hub, store = started(tmp_path, books=("base",))
    pos = open_wide(eng, clock)
    feed_seconds(eng, clock, hub, NOW + 2, NOW + 125)    # minutes 00:40 and 00:41 close and are checked
    assert pos.checked_t >= NOW + 60
    below = pos.stop * 0.99
    t = clock()
    # a trade of another venue (rule 5): the BarStore refuses it, and so must the books
    eng.on_trade("BTC", Trade(t + 0.2, below, 0.01, "short", "hyperliquid"), t + 0.2)
    assert "BTC" in eng.books[0].broker.positions
    # a trade of a minute every book already checked: its bar was the check
    eng.on_trade("BTC", trade("BTC", NOW + 61, price=below, side="short"), t + 0.3)
    assert "BTC" in eng.books[0].broker.positions
    assert eng.bars.foreign >= 1 and eng.bars.late_trades >= 1


def test_a_failed_rest_replay_closes_at_the_first_price_after_the_last_check(tmp_path):
    eng, clock, hub, store = started(tmp_path, books=("base",))
    pos = open_wide(eng, clock)
    feed_seconds(eng, clock, hub, NOW + 2, NOW + 200)
    run(eng.shutdown())
    last = store.get("perps_last_bar")["BTC"]
    clock.t = NOW + 1800
    h2 = FakeHub(clock)
    h2.rest_fails = {"BTC"}
    eng2, _, _, _ = make(tmp_path, clock=clock, hub=h2, store=store, books=("base",))
    run(eng2.start(clock()))
    rows = [t for t in store.trades("base") if t.id == pos.id and t.reason == "risk_off"]
    assert rows and rows[-1].meta.get("gap_unreplayable") is True
    assert rows[-1].closed_at >= pos.opened_at and rows[-1].closed_at > last


def test_a_rate_limited_replay_waits_for_the_limit_instead_of_closing_positions(tmp_path):
    from ctmc.perps.feeds.base import RateLimited
    eng, clock, hub, store = started(tmp_path, books=("base",))
    pos = open_wide(eng, clock)
    feed_seconds(eng, clock, hub, NOW + 2, NOW + 120)
    run(eng.shutdown())
    clock.t = NOW + 1800
    until = clock() + 50

    class LimitedHub(FakeHub):
        async def backfill(self, symbol, tf, start, end):
            if self.clock() < until:
                raise RateLimited("binance: HTTP 429", retry_after=60.0)
            return await super().backfill(symbol, tf, start, end)

    async def sleep(s):
        clock.t += s
        await asyncio.sleep(0)

    eng2, _, _, _ = make(tmp_path, clock=clock, hub=LimitedHub(clock), store=store, books=("base",))
    eng2.sleep = sleep
    run(eng2.start(clock()))
    assert [p.id for p in store.positions("base")] == [pos.id]
    assert not [t for t in store.trades("base") if t.reason == "risk_off"]


def test_a_clock_stepped_back_keeps_the_heartbeat_beating(tmp_path):
    eng, clock, hub, store = started(tmp_path)
    feed_seconds(eng, clock, hub, NOW + 1, NOW + 30)
    back = NOW + 30 - 3600                               # NTP steps the clock back an hour

    async def go():
        for s in range(back, back + 25):
            clock.t = float(s)
            await eng.step(float(s))
    run(go())
    assert back <= store.get("perps_health")["ts"] <= back + 25


def test_a_monitor_task_that_dies_is_started_again(tmp_path):
    class News:
        http = object()

        def __init__(self):
            self.runs = 0

        async def run(self):
            self.runs += 1
            if self.runs == 1:
                raise RuntimeError("a bug in the poll loop")
            while True:
                await asyncio.sleep(3600)

        def upcoming(self, t, hours=24):
            return None

        def features(self, sym, now):
            return {}

        def recent(self, n=5, since=None):
            return []

        def status(self):
            return []

    news = News()
    clock = Clock()
    hub = FakeHub(clock)
    store = PerpsStore(tmp_path / "perps.sqlite")
    steps = []

    async def sleep(s):
        clock.t += max(s, 0.001)
        steps.append(clock.t)
        if clock.t > NOW + 200:
            eng.stop()
        await asyncio.sleep(0)

    eng = PerpsEngine(pcfg_for(), store, hub, news, clock=clock, sleep=sleep, env={})
    run(eng.run())
    assert news.runs >= 2


class FlowAccount:
    """The "follow the buyers" desk as the engine sees it (flow_desk.FlowDesk)."""

    def __init__(self):
        self.runs = 0
        self.say = None

    async def run(self):
        self.runs += 1
        if self.runs == 1:
            raise RuntimeError("a bug in the loop")
        while True:
            await asyncio.sleep(3600)

    def status(self, now):
        return {"equity": 2600.0, "open": 20, "asked": now}


def test_the_flow_account_runs_beside_the_books_and_is_started_again_when_it_dies(tmp_path):
    flow, clock = FlowAccount(), Clock()
    store = PerpsStore(tmp_path / "perps.sqlite")

    async def sleep(s):
        clock.t += max(s, 0.001)
        if clock.t > NOW + 200:
            eng.stop()
        await asyncio.sleep(0)

    eng = PerpsEngine(pcfg_for(), store, FakeHub(clock), clock=clock, sleep=sleep, env={}, flow=flow)
    run(eng.run())
    assert flow.runs == 2
    beat = store.get("perps_health")
    assert beat["flow"] == {"equity": 2600.0, "open": 20, "asked": beat["ts"]}


def test_the_heartbeat_says_when_there_is_no_flow_account(tmp_path):
    eng, clock, hub, store = started(tmp_path)
    assert store.get("perps_health")["flow"] is None


@pytest.mark.parametrize("env, sent", [(TELEGRAM, ["Follow the buyers"]), ({}, [])], ids=["telegram", "none"])
def test_the_flow_accounts_messages_go_out_like_every_other_alert(tmp_path, env, sent):
    flow, clock, texts = FlowAccount(), Clock(), []

    def notify(text):
        texts.append(text)
        return True

    eng = PerpsEngine(pcfg_for(), PerpsStore(tmp_path / "perps.sqlite"), FakeHub(clock), clock=clock, sleep=_no_sleep,
                      env=dict(env), notify=notify, flow=flow)

    async def go():
        await eng.start(clock())
        flow.say("Follow the buyers")
        for _ in range(3):
            clock.t += 1.0
            await eng.step(clock())
            if eng._alert_task is not None:
                await eng._alert_task
    run(go())
    assert [text for text in texts if "buyers" in text] == sent


def test_bars_a_failed_write_could_not_save_are_saved_by_the_next_flush(tmp_path):
    eng, clock, hub, store = started(tmp_path)
    real = store.save_bars
    fails = []

    def broken(symbol, tf, bars):
        if not fails:
            fails.append(tf)
            raise StoreError("database is locked")
        return real(symbol, tf, bars)

    store.save_bars = broken
    feed_seconds(eng, clock, hub, NOW + 1, NOW + 90)      # minute 00:40 closes; its first write fails
    assert fails
    assert NOW in [b.t for b in store.bars("BTC", "1m", since=NOW)]


def test_loop_lag_is_null_before_it_was_measured(tmp_path):
    eng, clock, hub, store = started(tmp_path)
    assert eng.health(clock())["loop_lag_ms"] is None


def test_the_hub_reports_its_rest_reach_publicly(tmp_path):
    from ctmc.perps.feeds.hub import FeedHub

    class Src:
        name = "hyperliquid"
        kinds = frozenset({"candles"})
        rest_reach_s = 5000 * 60.0

    hub = FeedHub(pcfg_for(), None, sources={"hyperliquid": Src()})
    assert hub.rest_reach_s("hyperliquid") == 5000 * 60.0
    assert hub.rest_reach_s("nowhere") is None


def test_a_failure_on_every_trade_is_counted_but_logged_at_most_once_a_minute(tmp_path, caplog):
    eng, clock, hub, store = started(tmp_path)
    caplog.set_level("WARNING", logger="ctmc.perps.engine")

    def broken(*a, **k):
        raise RuntimeError("a bug in the trade path")

    eng.seq.trade = broken
    for i in range(200):                                  # 20 trades a second for 10 s
        clock.t = NOW + 1 + i / 20
        with pytest.raises(RuntimeError):
            eng.on_trade("BTC", trade("BTC", clock()), clock())
    logged = [r for r in caplog.records if "trade failed" in r.getMessage()]
    assert 1 <= len(logged) <= 2                          # the log of a small VM is not flooded
    assert eng.health(clock())["errors_1h"] == 200        # every failure still counts


def test_a_store_failure_at_shutdown_still_stops_cleanly(tmp_path):
    eng, clock, hub, store = started(tmp_path)
    feed_seconds(eng, clock, hub, NOW + 1, NOW + 5)

    def broken(*a, **k):
        raise StoreError("disk full")

    store.save_bars = broken
    eng._queue_bars("BTC", "1m", [bar("BTC", "1m", NOW)])
    run(eng.shutdown())                                   # logged and counted, never raised
    assert eng._stopping and eng.health(clock())["errors_1h"] >= 1
