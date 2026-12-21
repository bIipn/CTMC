"""FeedHub (docs/PERPS_SPEC.md 6.14, with 6.1, 6.6 and 6.21): venue choice, gap backfills, failed
ranges, venue failover, liquidations, backoff, sink errors and cancellation.

Almost everything runs on fake sources (plain classes with the Source protocol's methods and scripted
behaviour), a sink that records every call, and a virtual clock whose sleep jumps the clock, so
hours of feed time pass instantly and always in the same order. One test lets the hub import and
build the real venue classes itself (sources=None), over httpx.MockTransport and a scripted
websocket. No network, nothing written to disk."""
from __future__ import annotations

import asyncio
import dataclasses
import heapq
import inspect
import json
import logging
import math
import subprocess
import sys
import time
import types
from pathlib import Path

import httpx
import pytest

from ctmc.perps.config import perps_section_config
from ctmc.perps.feeds import hub as hubmod
from ctmc.perps.feeds.base import MAX_DETAIL, Blocked, FeedError, RateLimited
from ctmc.perps.feeds.hub import FeedHub, FeedSink
from ctmc.perps.models import TF_SECONDS, Bar, BookSnapshot, FeedStatus, Liquidation, MarketCtx, Trade

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
T0 = 1797595200           # Friday 2026-12-18 12:00:00 UTC, a minute boundary
M = 60
BAR_KINDS = ("candles", "trades")


def run(coro):
    return asyncio.run(coro)


# ----------------------------------------------------------------------------------------------
# Harness: a virtual clock, a recording sink, scripted sources
# ----------------------------------------------------------------------------------------------

class VirtualTime:
    """A virtual clock. sleep() parks the caller until advance() reaches its wake time; sleepers
    wake in time order (ties in the order they went to sleep)."""

    def __init__(self, now: float = T0 + 5):
        self.now = float(now)
        self._heap: list = []
        self._seq = 0

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        seconds = float(seconds)
        assert math.isfinite(seconds) and seconds >= 0, f"bad sleep {seconds!r}"
        fut = asyncio.get_running_loop().create_future()
        self._seq += 1
        heapq.heappush(self._heap, (self.now + seconds, self._seq, fut))
        await fut

    async def until(self, ts: float) -> None:
        if ts > self.now:
            await self.sleep(ts - self.now)

    @staticmethod
    async def settle() -> None:
        for _ in range(40):
            await asyncio.sleep(0)

    async def advance(self, to: float) -> None:
        await self.settle()
        pops = 0
        while self._heap and self._heap[0][0] <= to:
            when, _, fut = heapq.heappop(self._heap)
            pops += 1
            assert pops < 200_000, "a task keeps sleeping without letting time pass"
            if fut.done():
                continue
            self.now = max(self.now, when)
            fut.set_result(None)
            await self.settle()
        self.now = max(self.now, float(to))
        await self.settle()


class FakeSink:
    """Records every callback (and when it came); raises on demand, like an engine bug would."""

    def __init__(self, vt: VirtualTime, raise_on: dict | None = None):
        self.vt = vt
        self.calls: list[tuple] = []
        self.times: list[float] = []
        self.bar_srcs: list[set] = []
        self.raise_on = dict(raise_on or {})

    def _record(self, call: tuple, name: str) -> None:
        self.calls.append(call)
        self.times.append(self.vt.now)
        left = self.raise_on.get(name, 0)
        if left:
            if left > 0:
                self.raise_on[name] = left - 1
            raise RuntimeError(f"engine bug in {name}")

    def on_trade(self, symbol, trade, recv_ts):
        self._record(("trade", symbol, trade.ts, recv_ts), "on_trade")

    def on_ctx(self, ctx):
        self._record(("ctx", ctx.symbol, ctx.ts, ctx.source), "on_ctx")

    def on_book(self, book):
        self._record(("book", book.symbol, book.ts, book.source), "on_book")

    def on_liquidation(self, liq):
        self._record(("liq", liq.source, liq.symbol, liq.ts), "on_liquidation")

    def on_bars(self, symbol, tf, bars, replayed):
        self.bar_srcs.append({b.src for b in bars})
        self._record(("bars", symbol, tf, [b.t for b in bars], replayed), "on_bars")

    def on_empty(self, symbol, start, end):
        self._record(("empty", symbol, start, end), "on_empty")

    def on_gap_lost(self, symbol, start, end):
        self._record(("lost", symbol, start, end), "on_gap_lost")

    def on_venue(self, venue, reason):
        self._record(("venue", venue, reason), "on_venue")

    def of(self, *kinds):
        return [c for c in self.calls if c[0] in kinds]

    def when(self, call: tuple) -> float:
        return self.times[self.calls.index(call)]


class FakeSource:
    """A scripted venue: the Source protocol's methods as plain coroutines, every call recorded."""

    def __init__(self, name: str, vt: VirtualTime, kinds=BAR_KINDS, reach: float = 30 * 86400.0):
        self.name = name
        self.vt = vt
        self.kinds = frozenset(kinds)
        self.rest_reach_s = reach
        self.dropped: dict[str, int] = {}
        self.calls: list[tuple] = []                       # (method, time, args)
        self.bars: dict[tuple[str, str], dict[int, Bar]] = {}
        self.raw_candles: list | None = None               # returned as is instead of history
        self.fail: dict[str, list] = {}                    # method -> outcomes for the next calls
        self.rule: dict = {}                               # method -> callable(*args) -> exception | None
        self.ctx_override = None
        self.book_override = None
        self.funding: list = []
        self.trade_conns: list = []                        # scripts for successive stream_trades calls
        self.trade_default = None                          # once those are used up (None: quiet)
        self.liq_conns: list = []
        self.liq_default = None
        self.cancelled = 0
        self.escaped: list[BaseException] = []             # anything a hub callback let out

    def times(self, method: str, args=None) -> list[float]:
        return [t for m, t, a in self.calls if m == method and (args is None or a == args)]

    def args(self, method: str) -> list[tuple]:
        return [a for m, _, a in self.calls if m == method]

    def _outcome(self, method: str, *args) -> None:
        queue = self.fail.get(method)
        exc = queue.pop(0) if queue else None
        if exc is None and method in self.rule:
            exc = self.rule[method](*args)
        if exc is not None:
            raise exc

    async def candles(self, symbol, tf, start, end):
        self.calls.append(("candles", self.vt.now, (symbol, tf, start, end)))
        self._outcome("candles", symbol, tf, start, end)
        if self.raw_candles is not None:
            return list(self.raw_candles)
        step = TF_SECONDS[tf]
        rows = self.bars.get((symbol, tf), {})
        return [rows[t] for t in sorted(rows) if start <= t < end and t + step <= self.vt.now]

    async def ctx(self, symbols):
        self.calls.append(("ctx", self.vt.now, tuple(symbols)))
        self._outcome("ctx", symbols)
        if self.ctx_override is not None:
            return self.ctx_override(symbols, self.vt.now)
        return {s: MarketCtx(s, self.vt.now, self.name, mark=100.0, index=100.0, mid=100.0,
                             funding_rate=0.0001, funding_interval_h=8.0, open_interest=5.0,
                             day_volume_usd=1e9) for s in symbols}

    async def book(self, symbol):
        self.calls.append(("book", self.vt.now, (symbol,)))
        self._outcome("book", symbol)
        if self.book_override is not None:
            return self.book_override(symbol, self.vt.now)
        return BookSnapshot(symbol, self.vt.now, self.name, bids=[(99.0, 1.0), (98.0, 2.0)],
                            asks=[(101.0, 1.0), (102.0, 2.0)])

    async def funding_history(self, symbol, start, end):
        self.calls.append(("funding", self.vt.now, (symbol, start, end)))
        self._outcome("funding", symbol, start, end)
        return list(self.funding)

    async def stream_trades(self, symbols, on_trade):
        self.calls.append(("stream_trades", self.vt.now, tuple(symbols)))
        script = self.trade_conns.pop(0) if self.trade_conns else self.trade_default
        await self._stream(script, on_trade)

    async def stream_liquidations(self, symbols, on_liq):
        self.calls.append(("stream_liquidations", self.vt.now, tuple(symbols)))
        script = self.liq_conns.pop(0) if self.liq_conns else self.liq_default
        await self._stream(script, on_liq)

    async def _stream(self, script, callback) -> None:
        def emit(*args):
            try:
                callback(*args)
            except BaseException as exc:          # the hub must never raise into a source
                self.escaped.append(exc)
                raise
        try:
            if script is not None:
                await script(emit)
            await asyncio.Event().wait()           # connected and quiet until cancelled
        except asyncio.CancelledError:
            self.cancelled += 1
            raise


def bar(t, src="binance", v=10.0) -> Bar:
    return Bar(int(t), 100.0, 101.0, 99.0, 100.5, v, buy_v=v / 2, n=7, closed=True, src=src)


def history(src: FakeSource, symbol="BTC", tf="1m", start=T0 - 3600, end=T0 + 4 * 3600, skip=()) -> None:
    rows = src.bars.setdefault((symbol, tf), {})
    step = TF_SECONDS[tf]
    for t in range(int(start), int(end), step):
        if t not in skip:
            rows[t] = bar(t, src=src.name)


def tr(ts, src="binance", px=100.0, sz=1.0, side="long") -> Trade:
    return Trade(float(ts), px, sz, side, src)


def script(vt: VirtualTime, steps=(), fail: BaseException | None = None, fail_at: float | None = None):
    """One connection: emit each (time, *callback args) step on the virtual clock, then raise
    `fail` (at `fail_at` when given), or stay connected and quiet."""
    async def connection(emit):
        for at, *args in steps:
            await vt.until(at)
            emit(*args)
        if fail is not None:
            if fail_at is not None:
                await vt.until(fail_at)
            raise fail
    return connection


def config(bars=("binance",), liqs=(), **over) -> dict:
    section = {"sources": {"bars": list(bars), "liquidations": list(liqs)}}
    section.update(over)
    return perps_section_config(section)


def make_hub(vt: VirtualTime, sources: dict, sink=None, **cfg) -> FeedHub:
    return FeedHub(config(**cfg), None, sink, clock=vt.clock, sleep=vt.sleep, sources=sources)


def row(hub: FeedHub, source: str, kind: str, symbol: str | None = None) -> FeedStatus:
    rows = [r for r in hub.status() if r.source == source and r.kind == kind
            and (symbol is None or r.symbol == symbol)]
    assert len(rows) == 1, hub.status()
    return rows[0]


async def start(vt: VirtualTime, hub: FeedHub, symbols=("BTC",)) -> asyncio.Task:
    task = asyncio.create_task(hub.run(list(symbols)))
    await vt.settle()
    return task


async def stop(task: asyncio.Task) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def reconnect_scripts(vt, symbol="BTC", first=T0 + 10, later=(), fail_at=T0 + 20):
    """conn1 delivers one trade then drops; conn2 delivers `later` trades and stays connected."""
    return [script(vt, [(first, symbol, tr(first))], FeedError("binance: connection reset"), fail_at),
            script(vt, [(ts, symbol, tr(ts)) for ts in later])]


# ----------------------------------------------------------------------------------------------
# Contract
# ----------------------------------------------------------------------------------------------

def test_public_contract_matches_the_spec():
    sig = inspect.signature(FeedHub.__init__)
    assert list(sig.parameters) == ["self", "pcfg", "http", "sink", "clock", "connect", "sleep", "sources"]
    assert sig.parameters["sink"].default is None
    for name in ("clock", "connect", "sleep", "sources"):
        assert sig.parameters[name].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig.parameters["clock"].default is time.time
    assert sig.parameters["connect"].default is None
    assert sig.parameters["sleep"].default is asyncio.sleep
    assert sig.parameters["sources"].default is None
    for name in ("choose_venue", "backfill", "funding_history", "run"):
        assert inspect.iscoroutinefunction(getattr(FeedHub, name)), name
    for name in ("bind", "status", "liq_sources"):
        assert not inspect.iscoroutinefunction(getattr(FeedHub, name)), name
    assert list(inspect.signature(FeedHub.backfill).parameters) == ["self", "symbol", "tf", "start", "end"]
    assert list(inspect.signature(FeedHub.funding_history).parameters) == ["self", "symbol", "start", "end"]
    assert list(inspect.signature(FeedHub.run).parameters) == ["self", "symbols"]
    assert list(inspect.signature(FeedHub.bind).parameters) == ["self", "sink"]
    expected = {"on_trade": ["self", "symbol", "trade", "recv_ts"], "on_ctx": ["self", "ctx"],
                "on_book": ["self", "book"], "on_liquidation": ["self", "liq"],
                "on_bars": ["self", "symbol", "tf", "bars", "replayed"],
                "on_empty": ["self", "symbol", "start", "end"], "on_gap_lost": ["self", "symbol", "start", "end"],
                "on_venue": ["self", "venue", "reason"]}
    for name, params in expected.items():
        assert list(inspect.signature(getattr(FeedSink, name)).parameters) == params, name
    assert hubmod.CTX_POLL_S == 15 and hubmod.BOOK_POLL_S == 10 and hubmod.RANGE_RETRY_S == 60
    assert hubmod.BACKOFF_START_S == 1 and hubmod.BACKOFF_MAX_S == 60 and hubmod.RATE_LIMIT_MIN_S == 30
    assert hubmod.NATIVE_TFS == ("1m", "5m", "15m", "30m", "1h", "4h", "1d")
    assert set(hubmod.VENUE_CLASSES) == {"hyperliquid", "binance", "bybit", "okx"}
    assert hubmod.VENUE_CLASSES["binance"] == ("ctmc.perps.feeds.binance", "BinanceSource")
    assert hubmod.HOLD_MAX >= 1000 and hubmod.MAX_RANGES >= 8
    hub = FeedHub(config(), None)
    assert hub.venue is None


def test_importing_or_building_the_hub_loads_no_venue_module():
    code = (
        "import sys\n"
        "from ctmc.perps.feeds.hub import FeedHub\n"
        "from ctmc.perps.config import perps_section_config\n"
        "hub = FeedHub(perps_section_config(None), None)\n"
        "hub.status(); hub.liq_sources()\n"
        "names = ('ctmc.perps.feeds.hyperliquid', 'ctmc.perps.feeds.binance', 'ctmc.perps.feeds.bybit',\n"
        "         'ctmc.perps.feeds.okx', 'websockets')\n"
        "loaded = [n for n in names if n in sys.modules]\n"
        "print('LOADED', loaded)\n"
        "sys.exit(1 if loaded else 0)\n")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stdout + out.stderr


def test_sources_none_builds_the_venue_classes_lazily(monkeypatch):
    built = []
    module = types.ModuleType("fake_perps_venue_for_hub_test")

    class FakeVenue:
        name = "binance"
        kinds = frozenset({"candles", "trades"})
        rest_reach_s = 600.0

        def __init__(self, http, connect=None, clock=time.time, **options):
            built.append((http, connect, clock))
            self.dropped = {}

        async def candles(self, symbol, tf, start, end):
            return [bar(int(end) - 60)]

        async def stream_trades(self, symbols, on_trade):
            await asyncio.Event().wait()

    module.FakeVenue = FakeVenue
    monkeypatch.setitem(sys.modules, "fake_perps_venue_for_hub_test", module)
    monkeypatch.setitem(hubmod.VENUE_CLASSES, "binance", ("fake_perps_venue_for_hub_test", "FakeVenue"))
    monkeypatch.setitem(hubmod.VENUE_CLASSES, "hyperliquid", ("fake_perps_module_that_is_missing", "Nope"))

    def refuse(request):
        raise AssertionError("the hub itself never touches the network")

    async def main():
        vt = VirtualTime()
        client = httpx.AsyncClient(transport=httpx.MockTransport(refuse))

        def connect(url):
            raise AssertionError("no websocket in this test")

        hub = FeedHub(config(bars=("binance", "hyperliquid")), client, connect=connect,
                      clock=vt.clock, sleep=vt.sleep)
        assert built == []                       # nothing is built before it is needed
        assert await hub.choose_venue() == "binance"
        assert built == [(client, connect, vt.clock)]
        missing = row(hub, "hyperliquid", "candles")
        assert missing.ok is False and "could not start" in missing.detail
        await client.aclose()

    run(main())


class FakeSocket:
    """One websocket connection for a real venue class: records what the class sends, hands out the
    scripted (time, text) messages on the virtual clock, then stays open and quiet."""

    def __init__(self, vt: VirtualTime, url: str, messages=()):
        self.vt, self.url = vt, url
        self.messages = list(messages)
        self.sent: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, msg) -> None:
        self.sent.append(msg)

    async def recv(self):
        if not self.messages:
            await asyncio.Event().wait()
        at, text = self.messages.pop(0)
        await self.vt.until(at)
        return text


HL_WS = "wss://api.hyperliquid.xyz/ws"
BYBIT_WS = "wss://stream.bybit.com/v5/public/linear"
OKX_WS = "wss://ws.okx.com:443/ws/v5/public"
BLOCKED_451 = "blocked in this region (HTTP 451); skipped until restart"


def venue_http(requests: list):
    """A MockTransport handler: Binance refuses the region (451); Hyperliquid's /info serves 1m candles
    for whatever window is asked, and its context and books from the fixtures. Requests are recorded."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "fapi.binance.com":
            requests.append(("binance", request.url.path))
            return httpx.Response(451, text="Service unavailable from a restricted location")
        if request.url.host == "api.hyperliquid.xyz" and request.method == "POST" and request.url.path == "/info":
            body = json.loads(request.content)
            requests.append(("hyperliquid", body))
            if body.get("type") == "candleSnapshot":
                req = body["req"]
                assert req["coin"] == "BTC" and req["interval"] == "1m", req
                first = -(-req["startTime"] // 60000) * 60          # candles opening in [startTime, endTime]
                rows = [{"t": t * 1000, "T": t * 1000 + 59999, "s": "BTC", "i": "1m", "o": "100.0",
                         "c": "100.5", "h": "101.0", "l": "99.0", "v": "10.0", "n": 7}
                        for t in range(first, req["endTime"] // 1000 + 1, 60)]
                return httpx.Response(200, json=rows)
            if body.get("type") == "metaAndAssetCtxs":
                return httpx.Response(200, content=(FIXTURES / "perps_hyperliquid_meta_and_asset_ctxs.json").read_bytes())
            if body.get("type") == "l2Book":
                name = "full" if body.get("nSigFigs") is None else "agg"
                return httpx.Response(200, content=(FIXTURES / f"perps_hyperliquid_l2book_{name}.json").read_bytes())
            if body.get("type") == "fundingHistory":
                rows = json.loads((FIXTURES / "perps_hyperliquid_funding_history.json").read_text())
                return httpx.Response(200, json=[r for r in rows if body["startTime"] <= r["time"] <= body["endTime"]])
        return httpx.Response(404, text="not found")
    return handler


def test_sources_none_builds_the_real_venue_classes_over_the_injected_http_websocket_and_clock():
    """sources=None: the hub imports and builds the real venue classes itself with its http client,
    websocket connect and clock (the constructor calls the spec names). Binance's 451 blocks Binance
    for candles and liquidations alike, Hyperliquid becomes the bar venue, its trades, bars, context
    and book reach the sink, and the liquidation-only venues stream at once."""
    def hl_trade(ts: int) -> str:
        return json.dumps({"channel": "trades", "data": [
            {"coin": "BTC", "side": "B", "px": "100.5", "sz": "0.5", "time": ts * 1000}]})

    async def main():
        vt = VirtualTime()
        requests: list = []
        scripts = {
            HL_WS: [(T0 + 5, "Websocket connection established."), (T0 + 8, hl_trade(T0 + 8)),
                    (T0 + 70, hl_trade(T0 + 70))],
            BYBIT_WS: [(T0 + 40, json.dumps({"topic": "allLiquidation.BTCUSDT", "type": "snapshot",
                                             "ts": (T0 + 40) * 1000, "data": [
                                                 {"T": (T0 + 40) * 1000, "s": "BTCUSDT", "S": "Sell",
                                                  "v": "0.25", "p": "101250.5"}]}))],
        }
        sockets: list[FakeSocket] = []

        def connect(url):
            sock = FakeSocket(vt, url, scripts.pop(url, ()))
            sockets.append(sock)
            return sock

        client = httpx.AsyncClient(transport=httpx.MockTransport(venue_http(requests)))
        sink = FakeSink(vt)
        hub = FeedHub(config(bars=("binance", "hyperliquid"), liqs=("binance", "bybit", "okx")), client, sink,
                      connect=connect, clock=vt.clock, sleep=vt.sleep)
        assert requests == [] and sockets == []
        assert await hub.choose_venue() == "hyperliquid"
        assert requests[0] == ("binance", "/fapi/v1/klines")
        assert row(hub, "binance", "candles").detail == BLOCKED_451
        assert hub.blocked() == {"binance": BLOCKED_451}
        assert not any("could not start" in r.detail for r in hub.status()), hub.status()
        seed = await hub.backfill("BTC", "1m", T0 - 600, T0)
        assert [b.t for b in seed] == [T0 - 600 + 60 * i for i in range(10)]
        assert {b.src for b in seed} == {"hyperliquid"}
        task = await start(vt, hub)
        await vt.advance(T0 + 100)
        # the seed anchors the gap rule: the first trade waits for its minute to close and REST's bar replaces it
        assert sink.of("trade", "bars") == [("bars", "BTC", "1m", [T0], True), ("trade", "BTC", T0 + 70, T0 + 70)]
        assert sink.bar_srcs == [{"hyperliquid"}]
        asked = [body["req"] for name, body in requests if name == "hyperliquid" and body["type"] == "candleSnapshot"]
        assert asked[-1] == {"coin": "BTC", "interval": "1m", "startTime": T0 * 1000, "endTime": (T0 + 60) * 1000 - 1}
        # context is stamped with the hub's clock inside the venue class: the clock was passed on
        assert [c[2] for c in sink.of("ctx")] == [T0 + 5 + 15 * i for i in range(7)]
        assert len(sink.of("book")) == 10
        assert {c[3] for c in sink.of("ctx", "book")} == {"hyperliquid"}
        assert sink.of("liq") == [("liq", "bybit", "BTC", T0 + 40)]
        assert hub.liq_sources() == {"bybit": T0 + 5, "okx": T0 + 5}
        assert row(hub, "binance", "liquidations").detail == BLOCKED_451
        # blocked for the whole run: the liquidation stream never connects, not even its region ping
        assert [r for r in requests if r[0] == "binance"] == [("binance", "/fapi/v1/klines")]
        assert sorted(s.url for s in sockets) == sorted([HL_WS, BYBIT_WS, OKX_WS])
        hl = next(s for s in sockets if s.url == HL_WS)
        assert [json.loads(m) for m in hl.sent] == [{"method": "subscribe",
                                                     "subscription": {"type": "trades", "coin": "BTC"}}]
        assert all(len(s.sent) == 1 and "subscribe" in s.sent[0] for s in sockets)
        assert row(hub, "hyperliquid", "trades", "BTC").ok is True
        funding = await hub.funding_history("BTC", T0 - 86400, T0 + 60)
        assert [(round(ts), rate, hours) for ts, rate, hours in funding] == [
            (T0 - 10800, 0.0000125, 1.0), (T0 - 7200, 0.0000098, 1.0), (T0 - 3600, -0.0000031, 1.0),
            (T0, 0.0000125, 1.0)]
        await stop(task)
        await client.aclose()

    run(main())


# ----------------------------------------------------------------------------------------------
# Venue choice
# ----------------------------------------------------------------------------------------------

def test_choose_venue_skips_a_blocked_source_for_the_rest_of_the_run(caplog):
    """HTTP 451 (or a 403 naming a restricted region) means the venue is unavailable from here: it is
    skipped at once, logged once, listed by blocked() and in status(), and never asked again in this run,
    for bars or for liquidations, however long the run lasts."""
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt, kinds=BAR_KINDS + ("liquidations",))
        hl = FakeSource("hyperliquid", vt)
        history(bn)
        history(hl)
        bn.rule["candles"] = lambda *a: Blocked("binance: blocked in this region (HTTP 451)")
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn, "hyperliquid": hl}, sink, bars=("binance", "hyperliquid"),
                       liqs=("binance",))
        assert hub.blocked() == {}
        assert await hub.choose_venue() == "hyperliquid"
        assert hub.venue == "hyperliquid"
        assert len(bn.times("candles")) == 1 and len(hl.times("candles")) == 1
        symbol, tf, lo, hi = hl.args("candles")[0]
        assert symbol == "BTC" and tf == "1m" and 0 < hi - lo <= 15 * M      # a small request
        blocked = row(hub, "binance", "candles")
        assert blocked.ok is False and blocked.detail == BLOCKED_451
        assert hub.blocked() == {"binance": BLOCKED_451}
        del bn.rule["candles"]                   # even once it would answer again ...
        vt.now += 7 * 86400                      # ... a week later, it is not asked again
        later = T0 + 7 * 86400                   # a minute boundary
        history(bn, start=later - 3600, end=later + 2 * 3600)
        history(hl, start=later - 3600, end=later + 2 * 3600)
        assert await hub.choose_venue() == "hyperliquid"
        task = await start(vt, hub)
        await vt.advance(vt.now + 3600)
        assert len(bn.times("candles")) == 1 and bn.times("stream_liquidations") == []
        assert row(hub, "binance", "liquidations").detail == BLOCKED_451
        assert hub.liq_sources() == {} and sink.of("venue") == []
        assert row(hub, "binance", "candles").detail == BLOCKED_451
        await stop(task)

    with caplog.at_level(logging.WARNING, logger="ctmc.perps.feeds.hub"):
        run(main())
    told = [r.getMessage() for r in caplog.records if "binance" in r.getMessage()]
    assert told == [f"perps source binance is {BLOCKED_451}"]


def test_a_403_naming_a_region_blocks_like_a_451_and_keeps_its_status():
    async def main():
        vt = VirtualTime()
        bn, hl = FakeSource("binance", vt), FakeSource("hyperliquid", vt)
        history(hl)
        bn.rule["candles"] = lambda *a: Blocked("binance: blocked in this region (HTTP 403)")
        hub = make_hub(vt, {"binance": bn, "hyperliquid": hl}, bars=("binance", "hyperliquid"))
        assert await hub.choose_venue() == "hyperliquid"
        text = "blocked in this region (HTTP 403); skipped until restart"
        assert row(hub, "binance", "candles").detail == text and hub.blocked() == {"binance": text}

    run(main())


def test_choose_venue_takes_the_first_source_that_answers_in_order():
    async def main():
        vt = VirtualTime()
        bn, hl = FakeSource("binance", vt), FakeSource("hyperliquid", vt)
        history(bn)
        history(hl)
        hub = make_hub(vt, {"binance": bn, "hyperliquid": hl}, bars=("binance", "hyperliquid"))
        assert await hub.choose_venue() == "binance"
        assert hl.calls == []

    run(main())


def test_choose_venue_returns_none_when_no_source_answers():
    async def main():
        vt = VirtualTime()
        bn, hl = FakeSource("binance", vt), FakeSource("hyperliquid", vt)
        bn.rule["candles"] = lambda *a: FeedError("binance: HTTP 502")
        # hyperliquid answers with no bar at all: that is not an answer for a busy market
        hub = make_hub(vt, {"binance": bn, "hyperliquid": hl}, bars=("binance", "hyperliquid"))
        assert await hub.choose_venue() is None
        assert hub.venue is None
        failed = row(hub, "binance", "candles")
        assert failed.ok is False and "HTTP 502" in failed.detail
        assert row(hub, "hyperliquid", "candles").ok is False

    run(main())


def test_choose_venue_never_asks_a_source_for_a_kind_it_does_not_list():
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt, kinds=("candles",))         # no trade stream: cannot be the venue
        hl = FakeSource("hyperliquid", vt)
        history(bn)
        history(hl)
        hub = make_hub(vt, {"binance": bn, "hyperliquid": hl}, bars=("binance", "hyperliquid"))
        assert await hub.choose_venue() == "hyperliquid"
        assert bn.calls == []

    run(main())


def test_a_rate_limited_probe_moves_on_to_the_next_source():
    async def main():
        vt = VirtualTime()
        bn, hl = FakeSource("binance", vt), FakeSource("hyperliquid", vt)
        history(bn)
        history(hl)
        bn.fail["candles"] = [RateLimited("binance: rate limited (HTTP 429)", 10.0)]
        hub = make_hub(vt, {"binance": bn, "hyperliquid": hl}, bars=("binance", "hyperliquid"))
        assert await hub.choose_venue() == "hyperliquid"
        assert "rate limited" in row(hub, "binance", "candles").detail

    run(main())


# ----------------------------------------------------------------------------------------------
# backfill and funding history
# ----------------------------------------------------------------------------------------------

def test_backfill_serves_native_intervals_only_and_pages():
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt)
        history(bn, start=T0 - 3000 * M, end=T0 + 3600)
        history(bn, tf="5m", start=T0 - 1200 * 300, end=T0)
        hub = make_hub(vt, {"binance": bn})
        assert await hub.choose_venue() == "binance"
        bn.calls.clear()
        bars = await hub.backfill("BTC", "1m", T0 - 2500 * M, T0)
        assert [b.t for b in bars] == list(range(T0 - 2500 * M, T0, M))
        assert all(b.src == "binance" and b.closed for b in bars)
        spans = [hi - lo for (_, _, lo, hi) in bn.args("candles")]
        assert len(spans) == 3 and max(spans) <= hubmod.PAGE_BARS * M
        five = await hub.backfill("BTC", "5m", T0 - 1200 * 300, T0)
        assert len(five) == 1200 and five[-1].t == T0 - 300
        for tf in ("10m", "2m", "1w", "1M", "", None, "1H", 60):
            with pytest.raises(ValueError):
                await hub.backfill("BTC", tf, T0 - 3600, T0)
        with pytest.raises(ValueError):
            await hub.backfill("XYZ", "1m", T0 - 3600, T0)
        with pytest.raises(ValueError):
            await hub.backfill("BTC", "1m", float("nan"), T0)
        bn.calls.clear()
        assert await hub.backfill("BTC", "1m", T0, T0) == []           # an empty range asks nothing
        assert await hub.backfill("BTC", "1m", T0, T0 - 60) == []
        assert bn.calls == []

    run(main())


def test_backfill_cleans_what_the_venue_returns():
    async def main():
        vt = VirtualTime(T0 + 590)
        bn = FakeSource("binance", vt)
        history(bn)
        hub = make_hub(vt, {"binance": bn})
        assert await hub.choose_venue() == "binance"
        good = bar(T0 + 60)
        unstamped = bar(T0 + 120, src="")
        bn.raw_candles = [
            bar(T0 + 180), good, bar(T0 + 60, v=99.0),                     # out of order, a duplicate
            bar(T0 + 90),                                                    # not on a minute boundary
            bar(T0 + 240, src="hyperliquid"),                                # another venue: never mixed
            Bar(T0 + 300, 100.0, 99.0, 101.0, 100.0, 1.0, src="binance"),    # high below low
            Bar(T0 + 360, 100.0, 101.0, 99.0, 100.0, 1.0, closed=False, src="binance"),
            bar(T0 + 540),                                                   # closes at T0+600: still forming
            bar(T0 - 60),                                                    # before the range
            "not a bar", None, unstamped,
        ]
        bars = await hub.backfill("BTC", "1m", T0, T0 + 600)
        assert [b.t for b in bars] == [T0 + 60, T0 + 120, T0 + 180]
        assert bars[0].v == 10.0                                             # the first copy wins
        assert {b.src for b in bars} == {"binance"}

    run(main())


def test_a_bar_with_unreadable_fields_is_refused_not_raised():
    """A source's bar whose taker-buy volume is text, whose numbers are too large for a float, or
    whose volume is a bool, is one more malformed row: refused and counted, never a TypeError or
    OverflowError out of backfill."""
    async def main():
        vt = VirtualTime(T0 + 590)
        bn = FakeSource("binance", vt)
        history(bn)
        hub = make_hub(vt, {"binance": bn})
        assert await hub.choose_venue() == "binance"
        bn.raw_candles = [
            bar(T0),
            Bar(T0 + 60, 100.0, 101.0, 99.0, 100.5, 10.0, buy_v="5", src="binance"),
            Bar(T0 + 120, 100.0, 101.0, 99.0, 100.5, 10.0, buy_v=10 ** 400, src="binance"),
            Bar(T0 + 180, 100.0, 10 ** 400, 99.0, 100.5, 10.0, src="binance"),
            Bar(10 ** 400, 100.0, 101.0, 99.0, 100.5, 10.0, src="binance"),
            Bar(T0 + 240, 100.0, 101.0, 99.0, 100.5, True, src="binance"),
            bar(T0 + 300),
        ]
        bars = await hub.backfill("BTC", "1m", T0, T0 + 360)
        assert [b.t for b in bars] == [T0, T0 + 300]
        assert "5 bad rows dropped" in row(hub, "binance", "candles").detail

    run(main())


@pytest.mark.parametrize("value", ["100.5", 10 ** 400, True, math.nan, -math.inf, [100.5]],
                         ids=["text", "huge", "bool", "nan", "-inf", "list"])
@pytest.mark.parametrize("field", ["o", "h", "l", "c", "v", "buy_v"])
def test_any_unreadable_number_in_a_bar_is_refused_not_raised(field, value):
    """base.valid_bar refuses whatever is not a finite int or float, and never raises, so a source's bar
    with one such field is one more malformed row, counted, and the bars around it are kept."""
    async def main():
        vt = VirtualTime(T0 + 590)
        bn = FakeSource("binance", vt)
        history(bn)
        hub = make_hub(vt, {"binance": bn})
        assert await hub.choose_venue() == "binance"
        bn.raw_candles = [bar(T0), dataclasses.replace(bar(T0 + 60), **{field: value}), bar(T0 + 120)]
        bars = await hub.backfill("BTC", "1m", T0, T0 + 180)
        assert [b.t for b in bars] == [T0, T0 + 120]
        assert "1 bad rows dropped" in row(hub, "binance", "candles").detail

    run(main())


def test_backfill_without_a_venue_is_a_feed_error():
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt)
        hub = make_hub(vt, {"binance": bn})
        with pytest.raises(FeedError):
            await hub.backfill("BTC", "1m", T0 - 3600, T0)
        with pytest.raises(FeedError):
            await hub.funding_history("BTC", T0 - 86400, T0)

    run(main())


def test_funding_history_keeps_its_start_and_leaves_out_its_end():
    """[start, end), as the venue sources serve it: windows laid end to end never return a settlement
    twice, and an empty window asks the venue nothing."""
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt, kinds=BAR_KINDS + ("funding",))
        history(bn)
        start, end = T0 - 57600, T0 - 28800
        bn.funding = [(start - 28800, 0.0003, 8.0), (start, -0.0002, 8.0), (start + 14400, 0.0004, 8.0),
                      (end, 0.0001, 8.0)]
        hub = make_hub(vt, {"binance": bn})
        assert await hub.choose_venue() == "binance"
        assert await hub.funding_history("BTC", start, end) == [(start, -0.0002, 8.0), (start + 14400, 0.0004, 8.0)]
        assert await hub.funding_history("BTC", end, T0) == [(end, 0.0001, 8.0)]       # the next window
        assert await hub.funding_history("BTC", end, end) == []
        assert await hub.funding_history("BTC", end, start) == []
        assert bn.args("funding") == [("BTC", start, end), ("BTC", end, T0)]
        assert "bad rows" not in row(hub, "binance", "funding").detail        # outside the window is not bad

    run(main())


def test_funding_history_comes_from_the_venue_cleaned():
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt, kinds=BAR_KINDS + ("funding",))
        hl = FakeSource("hyperliquid", vt)
        history(bn)
        history(hl)
        bn.funding = [
            (T0 - 28800, 0.0001, 8.0), (T0 - 57600, -0.0002, 8.0), (T0 - 28800, 0.0005, 8.0),
            (float("nan"), 0.0001, 8.0), (T0 - 3600, float("inf"), 8.0), (T0 - 7200, 0.0001, 0.0),
            ("soon", 0.0001, 8.0), (T0 - 10800, 2.0, 8.0), (T0 - 14400, 0.0001), None,
            (T0 + 10 ** 6, 0.0001, 8.0),
            (10 ** 400, 0.0001, 8.0), (T0 - 18000, True, 8.0),           # too large for a float, a bool
        ]
        hub = make_hub(vt, {"binance": bn, "hyperliquid": hl}, bars=("binance", "hyperliquid"))
        assert await hub.choose_venue() == "binance"
        rows = await hub.funding_history("BTC", T0 - 86400, T0)
        assert rows == [(T0 - 57600, -0.0002, 8.0), (T0 - 28800, 0.0001, 8.0)]
        assert bn.args("funding") == [("BTC", T0 - 86400, T0)]
        hub2 = make_hub(vt, {"hyperliquid": hl}, bars=("hyperliquid",))
        assert await hub2.choose_venue() == "hyperliquid"
        with pytest.raises(NotImplementedError):
            await hub2.funding_history("BTC", T0 - 86400, T0)
        assert hl.args("funding") == []

    run(main())


# ----------------------------------------------------------------------------------------------
# Trades and gaps
# ----------------------------------------------------------------------------------------------

def test_a_gap_on_reconnect_delivers_bars_then_empty_minutes_then_the_buffered_trades():
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt)
        history(bn, skip={T0 + 60})                    # 12:01 had no trade at all
        bn.trade_conns = reconnect_scripts(vt, later=(T0 + 150, T0 + 160, T0 + 181, T0 + 182, T0 + 210))
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink)
        assert await hub.choose_venue() == "binance"
        task = await start(vt, hub)
        await vt.advance(T0 + 240)
        assert sink.of("trade", "bars", "empty") == [
            ("trade", "BTC", T0 + 10, T0 + 10),
            ("bars", "BTC", "1m", [T0, T0 + 120], True),
            ("empty", "BTC", T0 + 60, T0 + 120),
            ("trade", "BTC", T0 + 181, T0 + 181),      # buffered, released in order
            ("trade", "BTC", T0 + 182, T0 + 182),
            ("trade", "BTC", T0 + 210, T0 + 210),      # live again
        ]
        # the backfill ran from the last delivered trade's minute to the reconnect minute's end,
        # once that minute had closed; trades inside it were superseded by the venue's bars
        assert bn.args("candles")[1:] == [("BTC", "1m", T0, T0 + 180)]
        assert T0 + 180 < bn.times("candles")[1] <= T0 + 180 + hubmod.SETTLE_S
        assert sink.bar_srcs == [{"binance"}]
        assert bn.escaped == []
        await stop(task)

    run(main())


def test_a_whole_silent_minute_inside_a_stream_is_backfilled():
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt)
        history(bn, skip={T0 + 60})
        steps = [(T0 + 10, "BTC", tr(T0 + 10)), (T0 + 135, "BTC", tr(T0 + 135)), (T0 + 150, "BTC", tr(T0 + 150))]
        bn.trade_conns = [script(vt, steps)]
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink)
        await hub.choose_venue()
        task = await start(vt, hub)
        await vt.advance(T0 + 200)
        assert sink.of("trade", "bars", "empty") == [
            ("trade", "BTC", T0 + 10, T0 + 10),
            ("bars", "BTC", "1m", [T0], True),
            ("empty", "BTC", T0 + 60, T0 + 120),
            ("trade", "BTC", T0 + 135, T0 + 135),
            ("trade", "BTC", T0 + 150, T0 + 150),
        ]
        assert bn.args("candles")[1:] == [("BTC", "1m", T0, T0 + 120)]
        await stop(task)

    run(main())


def test_the_gap_rule_needs_one_whole_minute_exactly():
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt)
        history(bn)
        times = [T0 + 59, T0 + 60, T0 + 179, T0 + 240]          # 12:00:59, 12:01:00, 12:02:59, 12:04:00
        bn.trade_conns = [script(vt, [(ts, "BTC", tr(ts)) for ts in times])]
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink)
        await hub.choose_venue()
        task = await start(vt, hub)
        await vt.advance(T0 + 239)
        # adjacent minutes never wait for REST
        assert sink.of("trade") == [("trade", "BTC", ts, ts) for ts in times[:3]]
        assert len(bn.times("candles")) == 1
        await vt.advance(T0 + 300)
        # 12:02 -> 12:04 skips the whole minute 12:03: backfill [12:02, 12:04), then the trade
        assert sink.of("bars", "trade")[3:] == [("bars", "BTC", "1m", [T0 + 120, T0 + 180], True),
                                               ("trade", "BTC", T0 + 240, T0 + 240)]
        await stop(task)

    run(main())


def test_a_failing_backfill_is_retried_with_backoff_and_succeeds_within_gap_buffer():
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt)
        history(bn)
        bn.trade_conns = reconnect_scripts(vt, later=(T0 + 150, T0 + 187, T0 + 200))
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink)
        await hub.choose_venue()
        bn.fail["candles"] = [FeedError("binance: HTTP 502"), FeedError("binance: HTTP 502")]
        task = await start(vt, hub)
        await vt.advance(T0 + 240)
        fill = ("BTC", "1m", T0, T0 + 180)
        assert bn.times("candles", fill) == [T0 + 185, T0 + 186, T0 + 188]       # 1 s, then 2 s
        assert sink.of("trade", "bars", "empty") == [
            ("trade", "BTC", T0 + 10, T0 + 10),
            ("bars", "BTC", "1m", [T0, T0 + 60, T0 + 120], True),
            ("trade", "BTC", T0 + 187, T0 + 187),      # held during the retries
            ("trade", "BTC", T0 + 200, T0 + 200),
        ]
        assert sink.when(("bars", "BTC", "1m", [T0, T0 + 60, T0 + 120], True)) == T0 + 188
        await stop(task)

    run(main())


def test_a_backfill_that_keeps_failing_releases_the_buffer_and_the_range_fills_late():
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt)
        history(bn, skip={T0 + 60})
        bn.trade_conns = reconnect_scripts(vt, later=(T0 + 150, T0 + 160, T0 + 181, T0 + 182, T0 + 210))
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink, gap_buffer_s=10)
        await hub.choose_venue()
        down = {"on": True}
        bn.rule["candles"] = lambda *a: FeedError("binance: HTTP 503") if down["on"] else None
        task = await start(vt, hub)
        await vt.advance(T0 + 200)
        fill = ("BTC", "1m", T0, T0 + 180)
        assert bn.times("candles", fill) == [T0 + 185, T0 + 186, T0 + 188, T0 + 192, T0 + 195]
        # after gap_buffer_s every buffered trade is released, in order, with its receive time
        assert sink.of("trade") == [("trade", "BTC", ts, ts) for ts in (T0 + 10, T0 + 150, T0 + 160, T0 + 181, T0 + 182)]
        assert all(sink.times[i] == T0 + 195 for i, c in enumerate(sink.calls) if c[0] == "trade" and c[2] > T0 + 10)
        assert sink.of("bars", "empty", "lost") == []
        await vt.advance(T0 + 340)
        rng = ("BTC", "1m", T0, T0 + 240)              # every minute that held a released trade
        assert bn.times("candles", rng) == [T0 + 255, T0 + 315]                   # every 60 s
        down["on"] = False
        await vt.advance(T0 + 600)
        assert bn.times("candles", rng) == [T0 + 255, T0 + 315, T0 + 375]         # filled late, then done
        late = ("bars", "BTC", "1m", [T0, T0 + 120, T0 + 180], True)
        assert sink.of("bars", "empty", "lost") == [late, ("empty", "BTC", T0 + 60, T0 + 120)]
        assert sink.when(late) == T0 + 375
        await stop(task)

    run(main())


@pytest.mark.parametrize("reach, retried_last, lost_at", [(600, T0 + 555, T0 + 615), (615, T0 + 615, T0 + 675)])
def test_a_range_that_ages_out_is_reported_lost_exactly_once(reach, retried_last, lost_at):
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt, reach=float(reach))
        history(bn)
        bn.trade_conns = reconnect_scripts(vt, later=(T0 + 150,))
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink, gap_buffer_s=10)
        await hub.choose_venue()
        bn.rule["candles"] = lambda *a: FeedError("binance: HTTP 503")
        task = await start(vt, hub)
        await vt.advance(T0 + 3000)
        rng = ("BTC", "1m", T0, T0 + 180)
        tries = [t for t in bn.times("candles", rng) if t > T0 + 195]      # after the backfill gave up
        assert tries[0] == T0 + 255 and tries[-1] == retried_last
        assert all(b - a == 60 for a, b in zip(tries, tries[1:]))
        assert sink.of("lost") == [("lost", "BTC", T0, T0 + 180)]
        assert sink.when(("lost", "BTC", T0, T0 + 180)) == lost_at
        await stop(task)

    run(main())


def test_the_retry_window_is_capped_at_24_hours():
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt)                 # 30 days of REST reach
        history(bn)
        bn.trade_conns = reconnect_scripts(vt, later=(T0 + 150,))
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink, gap_buffer_s=10)
        await hub.choose_venue()
        bn.rule["candles"] = lambda *a: FeedError("binance: HTTP 503")
        task = await start(vt, hub)
        await vt.advance(T0 + 260)
        rng = ("BTC", "1m", T0, T0 + 180)
        assert [t for t in bn.times("candles", rng) if t > T0 + 195] == [T0 + 255]
        vt.now = T0 + 86400                            # the clock jumps (a long stall)
        await vt.advance(T0 + 86400)
        assert bn.times("candles", rng)[-1] == T0 + 86400        # exactly 24 h old: still retried
        assert sink.of("lost") == []
        await vt.advance(T0 + 86400 + 120)
        assert bn.times("candles", rng)[-1] == T0 + 86400
        assert sink.of("lost") == [("lost", "BTC", T0, T0 + 180)]
        await stop(task)

    run(main())


def test_the_trade_buffer_is_capped_dropping_the_oldest(monkeypatch):
    monkeypatch.setattr(hubmod, "HOLD_MAX", 3)

    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt)
        history(bn)
        bn.trade_conns = reconnect_scripts(vt, later=(T0 + 150, T0 + 151, T0 + 152, T0 + 153, T0 + 181, T0 + 182))
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink)
        await hub.choose_venue()
        task = await start(vt, hub)
        await vt.advance(T0 + 240)
        assert sink.of("trade", "bars") == [("trade", "BTC", T0 + 10, T0 + 10),
                                            ("bars", "BTC", "1m", [T0, T0 + 60, T0 + 120], True),
                                            ("trade", "BTC", T0 + 181, T0 + 181),
                                            ("trade", "BTC", T0 + 182, T0 + 182)]
        assert "3 held trades dropped at the buffer cap" in row(hub, "binance", "trades", "BTC").detail
        await stop(task)

    run(main())


def test_the_failed_range_list_is_bounded(monkeypatch):
    monkeypatch.setattr(hubmod, "MAX_RANGES", 1)

    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt)
        history(bn)
        history(bn, symbol="ETH")
        steps1 = [(T0 + 10, "BTC", tr(T0 + 10)), (T0 + 11, "ETH", tr(T0 + 11))]
        steps2 = [(T0 + 150, "BTC", tr(T0 + 150)), (T0 + 151, "ETH", tr(T0 + 151))]
        bn.trade_conns = [script(vt, steps1, FeedError("binance: connection reset"), T0 + 20), script(vt, steps2)]
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink, gap_buffer_s=10)
        await hub.choose_venue()
        bn.rule["candles"] = lambda *a: FeedError("binance: HTTP 503")
        task = await start(vt, hub, ("BTC", "ETH"))
        await vt.advance(T0 + 200)
        # two ranges, room for one: the oldest is reported instead of being forgotten silently
        assert sink.of("lost") == [("lost", "BTC", T0, T0 + 180)]
        await vt.advance(T0 + 400)
        assert bn.times("candles", ("BTC", "1m", T0, T0 + 180)) == [T0 + 185, T0 + 186, T0 + 188, T0 + 192, T0 + 195]
        eth = [t for t in bn.times("candles", ("ETH", "1m", T0, T0 + 180)) if t > T0 + 195]
        assert eth == [T0 + 255, T0 + 315, T0 + 375]                         # still retried every 60 s
        await stop(task)

    run(main())


def minutes_once(sink: FakeSink) -> list[int]:
    """Every 1m bar minute the sink received; no minute may arrive twice (one venue, one answer)."""
    seen = [t for call in sink.of("bars") for t in call[3]]
    assert len(seen) == len(set(seen)), seen
    return sorted(seen)


def failing_then_reconnecting(vt: VirtualTime, conn2, conn2_fail_at=None, conn3=None) -> list:
    """conn1 delivers T0+10 and drops at T0+20; conn2 delivers `conn2` (then drops when asked); conn3."""
    conns = [script(vt, [(T0 + 10, "BTC", tr(T0 + 10))], FeedError("binance: connection reset"), T0 + 20),
             script(vt, [(at, "BTC", tr(ts)) for at, ts in conn2],
                    FeedError("binance: connection reset") if conn2_fail_at else None, conn2_fail_at)]
    if conn3 is not None:
        conns.append(script(vt, [(at, "BTC", tr(ts)) for at, ts in conn3]))
    return conns


def test_a_hold_never_asks_again_for_minutes_an_open_range_keeps():
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt)
        history(bn)
        # conn2: the backfill for the first reconnect fails (range [12:00, 12:04) kept), conn3 reconnects
        bn.trade_conns = failing_then_reconnecting(
            vt, [(T0 + 150, T0 + 150), (T0 + 181, T0 + 181), (T0 + 210, T0 + 210)], T0 + 300,
            [(T0 + 305, T0 + 305), (T0 + 370, T0 + 370)])
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink, gap_buffer_s=10)
        await hub.choose_venue()
        bn.rule["candles"] = lambda *a: FeedError("binance: HTTP 503") if vt.now < T0 + 300 else None
        task = await start(vt, hub)
        await vt.advance(T0 + 400)
        # the second reconnect's hold starts where the open range ends; the range brings its own minutes
        assert bn.times("candles", ("BTC", "1m", T0 + 240, T0 + 360)) == [T0 + 365]
        assert sink.of("bars") == [("bars", "BTC", "1m", [T0, T0 + 60, T0 + 120, T0 + 180], True),
                                   ("bars", "BTC", "1m", [T0 + 240, T0 + 300], True)]
        assert sink.when(sink.of("bars")[0]) == T0 + 315
        assert minutes_once(sink) == [T0 + 60 * i for i in range(6)]
        assert [c[2] for c in sink.of("trade")] == [T0 + 10, T0 + 150, T0 + 181, T0 + 210, T0 + 370]
        assert sink.of("lost") == []
        await stop(task)

    run(main())


def test_a_range_filled_late_moves_the_next_gap_past_it():
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt)
        history(bn)
        bn.trade_conns = failing_then_reconnecting(
            vt, [(T0 + 150, T0 + 150), (T0 + 181, T0 + 181), (T0 + 210, T0 + 210), (T0 + 430, T0 + 430)])
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink, gap_buffer_s=10)
        await hub.choose_venue()
        bn.rule["candles"] = lambda *a: FeedError("binance: HTTP 503") if vt.now < T0 + 300 else None
        task = await start(vt, hub)
        await vt.advance(T0 + 500)
        # [12:00, 12:04) filled at 12:05:15; the quiet stream's next trade at 12:07:10 backfills from 12:04
        assert sink.when(("bars", "BTC", "1m", [T0, T0 + 60, T0 + 120, T0 + 180], True)) == T0 + 315
        assert bn.args("candles")[-1] == ("BTC", "1m", T0 + 240, T0 + 420)
        assert minutes_once(sink) == [T0 + 60 * i for i in range(7)]
        assert [c[2] for c in sink.of("trade")] == [T0 + 10, T0 + 150, T0 + 181, T0 + 210, T0 + 430]
        await stop(task)

    run(main())


def test_a_reconnect_during_a_hold_is_kept_when_the_new_connection_first_replays_older_trades():
    """6.14: every reconnect, however short, backfills from the minute of the last delivered trade.
    Here the stream drops again while a hold waits, and the new connection first sends trades the hub
    already has (a venue may send its recent trades on subscribe). The backfill covers those, but a
    trade after it went out before the drop: the second reconnect must still be backfilled, and no
    trade may reach the sink twice (one minute's volume counted twice)."""
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt)
        history(bn)
        bn.trade_conns = failing_then_reconnecting(
            vt, [(T0 + 150, T0 + 150), (T0 + 181, T0 + 181)], T0 + 183,
            [(T0 + 184, T0 + 150), (T0 + 184, T0 + 181),        # sent again right after subscribing
             (T0 + 190, T0 + 190), (T0 + 250, T0 + 250), (T0 + 300, T0 + 300)])
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink)
        await hub.choose_venue()
        task = await start(vt, hub)
        await vt.advance(T0 + 360)
        assert len(bn.times("stream_trades")) == 3
        trades = [c[2] for c in sink.of("trade")]
        assert len(trades) == len(set(trades)), sink.of("trade")
        assert sink.of("trade", "bars") == [
            ("trade", "BTC", T0 + 10, T0 + 10),
            ("bars", "BTC", "1m", [T0, T0 + 60, T0 + 120], True),
            ("trade", "BTC", T0 + 181, T0 + 181),
            ("bars", "BTC", "1m", [T0 + 180], True),       # the second reconnect's minute, from REST
            ("trade", "BTC", T0 + 250, T0 + 250),
            ("trade", "BTC", T0 + 300, T0 + 300),
        ]
        assert bn.times("candles", ("BTC", "1m", T0 + 180, T0 + 240)) == [T0 + 245]
        assert minutes_once(sink) == [T0 + 60 * i for i in range(4)]
        assert sink.of("lost", "empty") == []
        await stop(task)

    run(main())


def test_a_reconnect_after_the_backfilled_minutes_is_backfilled_even_after_an_old_trade():
    """The stream drops inside 12:03 while the hold for [12:00, 12:03) waits. The backfill covers
    12:02 and earlier, so the drop's minute 12:03 still needs its own: an old trade the new connection
    sends first (it lies in minutes REST covered) says nothing about what the drop missed."""
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt)
        history(bn)
        bn.trade_conns = failing_then_reconnecting(
            vt, [(T0 + 150, T0 + 150)], T0 + 181,
            [(T0 + 183, T0 + 150), (T0 + 190, T0 + 190), (T0 + 250, T0 + 250), (T0 + 300, T0 + 300)])
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink)
        await hub.choose_venue()
        task = await start(vt, hub)
        await vt.advance(T0 + 360)
        assert bn.times("stream_trades") == [T0 + 5, T0 + 21, T0 + 182]
        assert sink.of("trade", "bars") == [
            ("trade", "BTC", T0 + 10, T0 + 10),
            ("bars", "BTC", "1m", [T0, T0 + 60, T0 + 120], True),
            ("bars", "BTC", "1m", [T0 + 180], True),       # the drop's minute, from REST
            ("trade", "BTC", T0 + 250, T0 + 250),
            ("trade", "BTC", T0 + 300, T0 + 300),
        ]
        assert bn.times("candles", ("BTC", "1m", T0 + 180, T0 + 240)) == [T0 + 245]
        assert minutes_once(sink) == [T0 + 60 * i for i in range(4)]
        await stop(task)

    run(main())


def test_a_reconnect_after_a_backfill_is_backfilled_even_when_an_already_covered_trade_comes_first():
    """After a backfill delivered up to 12:02 the quiet stream drops at 12:03:20. The new connection
    first sends a trade from 12:02 (a minute REST covered), then live ones: 12:03 must still come from
    REST, since trades of 12:03 may have been lost in the drop."""
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt)
        history(bn)
        bn.trade_conns = failing_then_reconnecting(
            vt, [(T0 + 150, T0 + 150)], T0 + 200,
            [(T0 + 202, T0 + 150), (T0 + 205, T0 + 205), (T0 + 250, T0 + 250), (T0 + 300, T0 + 300)])
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink)
        await hub.choose_venue()
        task = await start(vt, hub)
        await vt.advance(T0 + 360)
        assert bn.times("stream_trades") == [T0 + 5, T0 + 21, T0 + 201]
        assert sink.of("trade", "bars") == [
            ("trade", "BTC", T0 + 10, T0 + 10),
            ("bars", "BTC", "1m", [T0, T0 + 60, T0 + 120], True),
            ("bars", "BTC", "1m", [T0 + 180], True),
            ("trade", "BTC", T0 + 250, T0 + 250),
            ("trade", "BTC", T0 + 300, T0 + 300),
        ]
        assert bn.times("candles", ("BTC", "1m", T0 + 180, T0 + 240)) == [T0 + 245]
        assert minutes_once(sink) == [T0 + 60 * i for i in range(4)]
        await stop(task)

    run(main())


def test_a_reconnect_after_a_given_up_backfill_still_backfills_the_drop_minute():
    """The backfill for [12:00, 12:03) gave up (range kept). The quiet stream then drops at 12:03:20;
    the new connection first sends a 12:02 trade again (inside the kept range), then live ones. The
    kept range ends at 12:03, so the drop's minute 12:03 needs its own backfill, and the copy must
    not go out a second time."""
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt)
        history(bn)
        bn.trade_conns = failing_then_reconnecting(
            vt, [(T0 + 150, T0 + 150)], T0 + 200,
            [(T0 + 202, T0 + 150), (T0 + 230, T0 + 230), (T0 + 250, T0 + 250), (T0 + 300, T0 + 300)])
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink, gap_buffer_s=10)
        await hub.choose_venue()
        bn.rule["candles"] = lambda *a: FeedError("binance: HTTP 503") if vt.now < T0 + 240 else None
        task = await start(vt, hub)
        await vt.advance(T0 + 360)
        assert bn.times("stream_trades") == [T0 + 5, T0 + 21, T0 + 201]
        assert sink.of("trade", "bars") == [
            ("trade", "BTC", T0 + 10, T0 + 10),
            ("trade", "BTC", T0 + 150, T0 + 150),            # released when the first backfill gave up
            ("bars", "BTC", "1m", [T0 + 180], True),         # the drop's minute
            ("trade", "BTC", T0 + 250, T0 + 250),
            ("bars", "BTC", "1m", [T0, T0 + 60, T0 + 120], True),   # the kept range, filled late
            ("trade", "BTC", T0 + 300, T0 + 300),
        ]
        assert bn.times("candles", ("BTC", "1m", T0 + 180, T0 + 240)) == [T0 + 245]
        assert minutes_once(sink) == [T0 + 60 * i for i in range(4)]
        assert sink.of("lost") == []
        await stop(task)

    run(main())


def test_a_reconnect_whose_first_trade_is_an_old_one_sent_again_still_backfills_the_drop_minute():
    """The stream drops at 12:02:10; the last delivered trade was 12:01:40. The new connection first sends
    that 12:01:40 trade again. Spec 6.14 backfills to the current minute, so the hold must reach the
    drop's minute 12:02, not stop after the resent trade's own minute 12:01."""
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt)
        history(bn)
        bn.trade_conns = failing_then_reconnecting(
            vt, [(T0 + 30, T0 + 30), (T0 + 55, T0 + 55), (T0 + 100, T0 + 100)], T0 + 130,
            [(T0 + 132, T0 + 100), (T0 + 140, T0 + 140), (T0 + 190, T0 + 190)])
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink)
        await hub.choose_venue()
        task = await start(vt, hub)
        await vt.advance(T0 + 240)
        assert bn.times("stream_trades") == [T0 + 5, T0 + 21, T0 + 131]
        assert sink.of("trade", "bars") == [
            ("trade", "BTC", T0 + 10, T0 + 10),
            ("bars", "BTC", "1m", [T0], True),
            ("trade", "BTC", T0 + 100, T0 + 100),
            ("bars", "BTC", "1m", [T0 + 60, T0 + 120], True),   # through the drop's minute
            ("trade", "BTC", T0 + 190, T0 + 190),
        ]
        assert bn.times("candles", ("BTC", "1m", T0 + 60, T0 + 180)) == [T0 + 185]
        assert minutes_once(sink) == [T0, T0 + 60, T0 + 120]
        assert sink.of("lost") == []
        await stop(task)

    run(main())


def test_trades_sent_again_after_a_reconnect_do_not_delay_the_backfill_past_its_deadline():
    """The venue's lag is measured from trades as they arrive. Trades a new connection sends again
    (received minutes after they happened) are not lag: counting them would push the backfill past
    gap_buffer_s, give it up without asking REST, and release the copies as new trades."""
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt)
        history(bn)
        first = [T0 + 10 + i for i in range(40)]                       # 12:00:10 to 12:00:49, one a second
        bn.trade_conns = [
            script(vt, [(ts, "BTC", tr(ts)) for ts in first], FeedError("binance: connection reset"), T0 + 50),
            script(vt, [(T0 + 130, "BTC", tr(T0 + 130))], FeedError("binance: connection reset"), T0 + 170),
            script(vt, [(T0 + 171, "BTC", tr(ts)) for ts in first]       # all 40 sent again on subscribe
                   + [(T0 + 200, "BTC", tr(T0 + 200)), (T0 + 250, "BTC", tr(T0 + 250))]),
        ]
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink)
        await hub.choose_venue()
        task = await start(vt, hub)
        await vt.advance(T0 + 360)
        assert bn.times("stream_trades") == [T0 + 5, T0 + 51, T0 + 171]
        assert bn.times("candles", ("BTC", "1m", T0, T0 + 180)) == [T0 + 185]
        trades = [c[2] for c in sink.of("trade")]
        assert trades == first + [T0 + 250]                          # each once; held ones superseded by bars
        assert sink.of("bars") == [("bars", "BTC", "1m", [T0, T0 + 60, T0 + 120], True),
                                   ("bars", "BTC", "1m", [T0 + 180], True)]
        assert sink.when(sink.of("bars")[0]) == T0 + 185
        assert sink.of("lost") == []
        await stop(task)

    run(main())


def test_a_late_trade_inside_an_open_range_keeps_its_minute_from_reading_empty():
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt)
        history(bn, skip={T0 + 60})                    # REST has no bar for 12:01 ...
        # ... but a late trade from 12:01 (ts 12:01:10) arrives at 12:03:20, after the backfill gave up
        bn.trade_conns = failing_then_reconnecting(vt, [(T0 + 150, T0 + 150), (T0 + 181, T0 + 181),
                                                        (T0 + 200, T0 + 70)])
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink, gap_buffer_s=10)
        await hub.choose_venue()
        bn.rule["candles"] = lambda *a: FeedError("binance: HTTP 503") if vt.now < T0 + 250 else None
        task = await start(vt, hub)
        await vt.advance(T0 + 400)
        assert [c[2] for c in sink.of("trade")] == [T0 + 10, T0 + 150, T0 + 181, T0 + 70]
        rng = ("BTC", "1m", T0, T0 + 240)
        # the answer misses a minute that had a trade: not trusted, so no empty 12:01 and no bars yet
        assert [t for t in bn.times("candles", rng) if t > T0 + 195] == [T0 + 255, T0 + 315, T0 + 375]
        assert sink.of("bars", "empty", "lost") == []
        assert "1 unfilled range(s) being retried" in row(hub, "binance", "candles").detail
        await stop(task)

    run(main())


def test_an_answer_with_refused_rows_is_asked_again():
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt)
        history(bn, skip={T0 + 60})
        bn.trade_conns = reconnect_scripts(vt, later=(T0 + 150, T0 + 200))
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink)
        await hub.choose_venue()
        calls = {"n": 0}

        def hide_a_row(*args):                         # the source drops a malformed row on the first try
            calls["n"] += 1
            if calls["n"] == 1:
                bn.dropped["candles"] = bn.dropped.get("candles", 0) + 1
            return None

        bn.rule["candles"] = hide_a_row
        task = await start(vt, hub)
        await vt.advance(T0 + 240)
        fill = ("BTC", "1m", T0, T0 + 180)
        assert bn.times("candles", fill) == [T0 + 185, T0 + 186]
        # 12:01 reads empty only from the clean answer
        assert sink.of("bars", "empty") == [("bars", "BTC", "1m", [T0, T0 + 120], True),
                                            ("empty", "BTC", T0 + 60, T0 + 120)]
        assert sink.when(("empty", "BTC", T0 + 60, T0 + 120)) == T0 + 186
        await stop(task)

    run(main())


class HangingSource(FakeSource):
    """candles calls never answer while `hang(now)` says so (a REST call stuck on the network)."""

    def __init__(self, *args, hang=lambda now: False, **kw):
        super().__init__(*args, **kw)
        self.hang = hang

    async def candles(self, symbol, tf, start, end):
        if self.hang(self.vt.now):
            self.calls.append(("candles", self.vt.now, (symbol, tf, start, end)))
            await asyncio.Event().wait()
        return await super().candles(symbol, tf, start, end)


def test_a_rest_call_that_hangs_counts_as_failed_and_cannot_stall_the_gap_rules():
    async def main():
        vt = VirtualTime()
        bn = HangingSource("binance", vt, reach=600.0, hang=lambda now: now > T0 + 100)
        history(bn)
        bn.trade_conns = reconnect_scripts(vt, later=(T0 + 150,))
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink, gap_buffer_s=10)
        await hub.choose_venue()
        task = await start(vt, hub)
        await vt.advance(T0 + 700)
        rng = ("BTC", "1m", T0, T0 + 180)
        # the backfill's call hangs: it is given up at the deadline and the held trade goes out
        assert bn.times("candles", rng)[0] == T0 + 185
        assert sink.when(("trade", "BTC", T0 + 150, T0 + 150)) == T0 + 195
        # each retry hangs REST_TIMEOUT_S, the next comes 60 s later, and the range still ages out
        assert [t for t in bn.times("candles", rng) if t > T0 + 195] == [T0 + 255, T0 + 345, T0 + 435, T0 + 525]
        assert sink.of("lost") == [("lost", "BTC", T0, T0 + 180)]
        assert sink.when(("lost", "BTC", T0, T0 + 180)) == T0 + 615
        assert "no candles answer within" in row(hub, "binance", "candles").detail
        assert not task.done()
        await stop(task)

    run(main())


def test_a_stray_cancellation_from_a_source_is_a_failure_not_a_stop():
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt)
        history(bn)
        bn.trade_conns = [script(vt, [(T0 + 10, "BTC", tr(T0 + 10))], asyncio.CancelledError(), T0 + 20),
                          script(vt, [(T0 + 150, "BTC", tr(T0 + 150)), (T0 + 200, "BTC", tr(T0 + 200))])]
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink)
        await hub.choose_venue()
        bn.fail["candles"] = [asyncio.CancelledError()]
        task = await start(vt, hub)
        await vt.advance(T0 + 240)
        assert bn.times("stream_trades") == [T0 + 5, T0 + 21]          # reconnected after 1 s
        assert bn.times("candles", ("BTC", "1m", T0, T0 + 180)) == [T0 + 185, T0 + 186]
        assert [c[2] for c in sink.of("trade")] == [T0 + 10, T0 + 200]
        assert row(hub, "binance", "trades", "BTC").ok
        assert not task.done()
        await stop(task)

    run(main())


def test_a_backfill_anchor_from_seeding_closes_the_startup_hole():
    async def main():
        vt = VirtualTime(T0 + 2)
        bn = FakeSource("binance", vt)
        history(bn)
        bn.trade_conns = [script(vt, [(T0 + 70, "BTC", tr(T0 + 70)), (T0 + 121, "BTC", tr(T0 + 121)),
                                      (T0 + 130, "BTC", tr(T0 + 130))])]
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink)
        await hub.choose_venue()
        seeded = await hub.backfill("BTC", "1m", T0 - 3600, T0)       # the engine's start-up replay
        assert seeded[-1].t == T0 - 60
        task = await start(vt, hub)
        await vt.advance(T0 + 200)
        assert sink.of("trade", "bars") == [("bars", "BTC", "1m", [T0, T0 + 60], True),
                                            ("trade", "BTC", T0 + 121, T0 + 121),
                                            ("trade", "BTC", T0 + 130, T0 + 130)]
        await stop(task)

    run(main())


def test_without_an_anchor_the_first_trade_is_delivered_at_once():
    async def main():
        vt = VirtualTime(T0 + 2)
        bn = FakeSource("binance", vt)
        history(bn)
        bn.trade_conns = [script(vt, [(T0 + 70, "BTC", tr(T0 + 70))])]
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink)
        await hub.choose_venue()
        task = await start(vt, hub)
        await vt.advance(T0 + 200)
        assert sink.of("trade", "bars") == [("trade", "BTC", T0 + 70, T0 + 70)]
        assert len(bn.times("candles")) == 1
        await stop(task)

    run(main())


def test_untrusted_trades_are_dropped_and_counted():
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt)
        history(bn)
        bad = [tr(T0 + 10, px=float("nan")), tr(T0 + 10, sz=0.0), tr(T0 + 10, sz=-1.0), tr(T0 + 10, side="buy"),
               tr(T0 + 10 + 3600), tr(1_000_000_000), tr(T0 + 10, src="hyperliquid"), tr(T0 + 10, px=float("inf"))]
        steps = [(T0 + 10, "BTC", t) for t in bad]
        steps += [(T0 + 10, "XYZ", tr(T0 + 10)), (T0 + 10, None, tr(T0 + 10)),
                  (T0 + 10, "BTC", {"ts": T0 + 10}), (T0 + 11, "BTC", tr(T0 + 11))]
        bn.trade_conns = [script(vt, steps)]
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink)
        await hub.choose_venue()
        task = await start(vt, hub)
        await vt.advance(T0 + 30)
        assert sink.of("trade") == [("trade", "BTC", T0 + 11, T0 + 11)]
        assert bn.escaped == []
        assert "bad trades dropped" in row(hub, "binance", "trades", "BTC").detail
        await stop(task)

    run(main())


def test_trades_are_not_ok_while_the_stream_is_down_or_waiting_for_a_backfill():
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt)
        history(bn)
        bn.trade_conns = reconnect_scripts(vt, later=(T0 + 40,))
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink)
        await hub.choose_venue()
        task = await start(vt, hub)
        await vt.advance(T0 + 15)
        up = row(hub, "binance", "trades", "BTC")
        assert up.ok is True and up.last_ts == T0 + 10
        await vt.advance(T0 + 20.5)
        assert row(hub, "binance", "trades", "BTC").ok is False           # dropped
        await vt.advance(T0 + 30)
        assert row(hub, "binance", "trades", "BTC").ok is False           # reconnected, nothing seen yet
        await vt.advance(T0 + 41)
        waiting = row(hub, "binance", "trades", "BTC")
        assert waiting.ok is False and "backfill" in waiting.detail
        await vt.advance(T0 + 70)
        assert row(hub, "binance", "trades", "BTC").ok is True
        assert sink.of("bars") == [("bars", "BTC", "1m", [T0], True)]
        await stop(task)

    run(main())


# ----------------------------------------------------------------------------------------------
# Venue failover
# ----------------------------------------------------------------------------------------------

def test_venue_failover_after_stream_and_rest_fail_reports_the_old_ranges_lost():
    async def main():
        vt = VirtualTime()
        bn, hl = FakeSource("binance", vt), FakeSource("hyperliquid", vt)
        history(bn)
        history(hl)
        bn.trade_conns = [script(vt, [(T0 + 10, "BTC", tr(T0 + 10))], FeedError("binance: connection reset"), T0 + 20),
                          script(vt, [(T0 + 150, "BTC", tr(T0 + 150))], FeedError("binance: connection reset"), T0 + 160)]
        bn.trade_default = script(vt, fail=FeedError("binance: websocket handshake failed (HTTP 503)"))
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn, "hyperliquid": hl}, sink, bars=("binance", "hyperliquid"), gap_buffer_s=10)
        assert await hub.choose_venue() == "binance"
        bn.rule["candles"] = lambda *a: FeedError("binance: HTTP 503")
        task = await start(vt, hub)
        await vt.advance(T0 + 455)
        assert sink.of("venue", "lost") == []
        assert bn.times("candles", ("BTC", "1m", T0, T0 + 180)) == [T0 + 185, T0 + 186, T0 + 188, T0 + 192, T0 + 195,
                                                                    T0 + 255, T0 + 315, T0 + 375, T0 + 435]
        await vt.advance(T0 + 1200)
        venue = sink.of("venue")
        assert len(venue) == 1 and venue[0][1] == "hyperliquid"
        assert "binance" in venue[0][2] and "300" in venue[0][2]
        switched = sink.when(venue[0])
        # the stream keeps failing from 12:02:40; REST is asked at the next watch tick and fails too
        assert T0 + 460 <= switched <= T0 + 460 + hubmod.WATCH_S
        # the failed range and the outage after it can never be filled from binance now
        lost = sink.of("lost")
        assert lost == [("lost", "BTC", T0, switched // 60 * 60)]
        assert sink.calls.index(venue[0]) < sink.calls.index(lost[0])
        assert hub.venue == "hyperliquid"
        assert [t for m, t, a in bn.calls if t > switched] == []           # nothing more from binance
        assert hl.times("stream_trades") == [switched]
        assert len(hl.times("candles")) == 1                               # the probe, never the old hole
        assert sink.of("bars") == []
        await stop(task)

    run(main())


def test_failover_asks_rest_itself_when_nothing_else_does():
    async def main():
        vt = VirtualTime()
        bn, hl = FakeSource("binance", vt), FakeSource("hyperliquid", vt)       # no polls on either
        history(bn)
        history(hl)
        bn.trade_default = script(vt, fail=FeedError("binance: websocket handshake failed (HTTP 503)"))
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn, "hyperliquid": hl}, sink, bars=("binance", "hyperliquid"))
        assert await hub.choose_venue() == "binance"
        bn.rule["candles"] = lambda *a: FeedError("binance: HTTP 503")
        task = await start(vt, hub)
        await vt.advance(T0 + 1000)
        # the stream never connects; with no trade there is no backfill, so the hub asks REST itself
        checks = bn.times("candles")[1:]
        assert checks[0] == T0 + 35 and all(b - a == hubmod.REST_CHECK_S for a, b in zip(checks, checks[1:]))
        venue = sink.of("venue")
        assert len(venue) == 1 and venue[0][1] == "hyperliquid"
        assert sink.when(venue[0]) == T0 + 335
        assert checks[-1] <= T0 + 335
        assert sink.of("lost") == []                   # no trade was ever delivered: no hole to report
        await stop(task)

    run(main())


def test_no_failover_while_either_the_stream_or_rest_still_works():
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt, kinds=BAR_KINDS + ("ctx",))
        hl = FakeSource("hyperliquid", vt)
        history(bn)
        history(hl)
        bn.trade_default = script(vt, fail=FeedError("binance: connection reset"))
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn, "hyperliquid": hl}, sink, bars=("binance", "hyperliquid"))
        await hub.choose_venue()
        task = await start(vt, hub)
        await vt.advance(T0 + 1200)                    # the stream is down, REST (ctx) answers
        assert sink.of("venue") == [] and hub.venue == "binance"
        await stop(task)

        vt2 = VirtualTime()
        bn2 = FakeSource("binance", vt2, kinds=BAR_KINDS + ("ctx",))
        hl2 = FakeSource("hyperliquid", vt2)
        history(bn2)
        history(hl2)
        ticks = [(T0 + 10 + i, "BTC", tr(T0 + 10 + i)) for i in range(0, 1200, 5)]
        bn2.trade_conns = [script(vt2, ticks)]
        sink2 = FakeSink(vt2)
        hub2 = make_hub(vt2, {"binance": bn2, "hyperliquid": hl2}, sink2, bars=("binance", "hyperliquid"))
        await hub2.choose_venue()
        bn2.rule["ctx"] = lambda *a: FeedError("binance: HTTP 503")
        task2 = await start(vt2, hub2)
        await vt2.advance(T0 + 1200)                   # REST is down, the stream delivers
        assert sink2.of("venue") == [] and hub2.venue == "binance"
        await stop(task2)

    run(main())


def test_choosing_the_venue_again_mid_run_switches_cleanly():
    async def main():
        vt = VirtualTime()
        bn, hl = FakeSource("binance", vt), FakeSource("hyperliquid", vt)
        history(bn)
        history(hl)
        bn.rule["candles"] = lambda *a: FeedError("binance: HTTP 502")     # down at first, not blocked
        hl.trade_conns = [script(vt, [(T0 + 10, "BTC", tr(T0 + 10, src="hyperliquid"))])]
        bn.trade_conns = [script(vt, [(T0 + 7300, "BTC", tr(T0 + 7300))])]
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn, "hyperliquid": hl}, sink, bars=("binance", "hyperliquid"))
        assert await hub.choose_venue() == "hyperliquid"
        task = await start(vt, hub)
        await vt.advance(T0 + 7210)
        del bn.rule["candles"]
        assert await hub.choose_venue() == "binance"
        await vt.advance(T0 + 7400)
        venue = sink.of("venue")
        assert [v[1] for v in venue] == ["binance"]
        assert sink.of("trade") == [("trade", "BTC", T0 + 10, T0 + 10), ("trade", "BTC", T0 + 7300, T0 + 7300)]
        assert hl.cancelled == 1
        await stop(task)

    run(main())


def test_a_bar_venue_blocked_mid_run_fails_over_at_once(caplog):
    """A block mid-run (here from the trade stream; a REST call counts the same) ends the venue for the
    run: the hub moves to the next venue at the next watch tick instead of after venue_failover_s, logs
    the block once and never asks the blocked venue anything again."""
    async def main():
        vt = VirtualTime()
        bn, hl = FakeSource("binance", vt), FakeSource("hyperliquid", vt)
        history(bn)
        history(hl)
        bn.trade_conns = [script(vt, [(T0 + 10, "BTC", tr(T0 + 10))],
                                 Blocked("binance: blocked in this region (HTTP 451)"), T0 + 100)]
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn, "hyperliquid": hl}, sink, bars=("binance", "hyperliquid"))
        assert await hub.choose_venue() == "binance"
        task = await start(vt, hub)
        await vt.advance(T0 + 2 * 86400)
        venue = sink.of("venue")
        assert len(venue) == 1 and venue[0][1] == "hyperliquid"
        assert venue[0][2] == f"binance is {BLOCKED_451}; bars now come from hyperliquid"
        switched = sink.when(venue[0])
        assert T0 + 100 <= switched <= T0 + 100 + hubmod.WATCH_S       # not venue_failover_s (300 s) later
        assert [m for m, t, a in bn.calls if t >= T0 + 100] == []      # nothing asked of binance again
        assert hub.venue == "hyperliquid" and hub.blocked() == {"binance": BLOCKED_451}
        assert row(hub, "binance", "candles").detail == BLOCKED_451
        assert hl.times("stream_trades") == [switched]
        await stop(task)

    with caplog.at_level(logging.WARNING, logger="ctmc.perps.feeds.hub"):
        run(main())
    told = [r.getMessage() for r in caplog.records]
    assert [m for m in told if m.startswith("perps source binance")] == [f"perps source binance is {BLOCKED_451}"]
    assert sum(m.startswith("perps bar venue switched: binance is blocked") for m in told) == 1


def test_a_blocked_bar_venue_with_no_other_answer_keeps_asking_only_the_others():
    """No venue answers when the bar venue is blocked: the others are asked again every venue_failover_s
    (the blocked one never), and the first that answers takes over."""
    async def main():
        vt = VirtualTime()
        bn, hl = FakeSource("binance", vt), FakeSource("hyperliquid", vt)
        history(bn)
        history(hl, end=T0 + 86400)
        bn.trade_conns = [script(vt, fail=Blocked("binance: blocked in this region (HTTP 451)"), fail_at=T0 + 100)]
        hl.fail["candles"] = [FeedError("hyperliquid: HTTP 502")] * 2          # its first two probes fail
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn, "hyperliquid": hl}, sink, bars=("binance", "hyperliquid"))
        assert await hub.choose_venue() == "binance"
        task = await start(vt, hub)
        await vt.advance(T0 + 3600)
        probes = hl.times("candles")
        assert len(probes) == 3, probes
        assert T0 + 100 <= probes[0] <= T0 + 100 + hubmod.WATCH_S
        for a, b in zip(probes, probes[1:]):
            assert 300 <= b - a <= 300 + hubmod.WATCH_S
        venue = sink.of("venue")
        assert len(venue) == 1 and venue[0][1] == "hyperliquid" and sink.when(venue[0]) == probes[2]
        assert [m for m, t, a in bn.calls if t >= T0 + 100] == []
        await stop(task)

    run(main())


def test_run_chooses_the_venue_itself_when_none_was_chosen_and_announces_it():
    async def main():
        vt = VirtualTime()
        bn, hl = FakeSource("binance", vt), FakeSource("hyperliquid", vt)
        history(hl)
        bn.rule["candles"] = lambda *a: FeedError("binance: HTTP 502")
        hl.fail["candles"] = [FeedError("hyperliquid: HTTP 502")] * 3         # nobody answers at first
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn, "hyperliquid": hl}, sink, bars=("binance", "hyperliquid"))
        task = await start(vt, hub)
        await vt.advance(T0 + 120)
        assert not task.done()
        venue = sink.of("venue")
        assert len(venue) == 1 and venue[0][1] == "hyperliquid" and hub.venue == "hyperliquid"
        assert hl.times("stream_trades") == [sink.when(venue[0])]
        await stop(task)

    run(main())


# ----------------------------------------------------------------------------------------------
# Polls and liquidations
# ----------------------------------------------------------------------------------------------

def test_ctx_every_15_s_and_book_every_10_s_per_symbol_with_bad_rows_dropped():
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt, kinds=BAR_KINDS + ("ctx", "book"))
        history(bn)

        def ctx(symbols, now):
            out = {s: MarketCtx(s, now, "binance", mark=100.0, funding_rate=0.0001, funding_interval_h=8.0)
                   for s in symbols}
            out["ETH"] = MarketCtx("ETH", now, "hyperliquid", mark=100.0)          # another venue: dropped
            return out

        def book(symbol, now):
            if symbol == "ETH":                                                    # crossed: dropped
                return BookSnapshot("ETH", now, "binance", bids=[(101.0, 1.0)], asks=[(100.0, 1.0)])
            return BookSnapshot(symbol, now, "binance", bids=[(99.0, 1.0)], asks=[(101.0, 1.0)])

        bn.ctx_override, bn.book_override = ctx, book
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink)
        await hub.choose_venue()
        task = await start(vt, hub, ("BTC", "ETH"))
        await vt.advance(T0 + 40)
        assert bn.times("ctx") == [T0 + 5, T0 + 20, T0 + 35]
        assert bn.args("ctx")[0] == ("BTC", "ETH")
        assert bn.times("book", ("BTC",)) == [T0 + 5, T0 + 15, T0 + 25, T0 + 35]
        assert bn.times("book", ("ETH",)) == [T0 + 5, T0 + 15, T0 + 25, T0 + 35]
        assert sink.of("ctx") == [("ctx", "BTC", t, "binance") for t in (T0 + 5, T0 + 20, T0 + 35)]
        assert sink.of("book") == [("book", "BTC", t, "binance") for t in (T0 + 5, T0 + 15, T0 + 25, T0 + 35)]
        assert row(hub, "binance", "ctx").ok is True
        assert "dropped" in row(hub, "binance", "ctx").detail
        await stop(task)

    run(main())


def test_a_liquidation_source_raising_blocked_while_the_others_keep_running():
    async def main():
        vt = VirtualTime()
        hl = FakeSource("hyperliquid", vt)
        history(hl)
        bnl = FakeSource("binance", vt, kinds=("liquidations",), reach=0.0)
        by = FakeSource("bybit", vt, kinds=("liquidations",), reach=0.0)
        ok = FakeSource("okx", vt, kinds=("liquidations",), reach=0.0)
        bnl.liq_default = script(vt, fail=Blocked("binance: blocked in this region (HTTP 451)"))
        by.liq_conns = [script(vt, [(T0 + 30, Liquidation("BTC", T0 + 30, "bybit", "long", 100.0, 2.0)),
                                    (T0 + 90, Liquidation("BTC", T0 + 90, "bybit", "short", 101.0, 1.0))])]
        ok.liq_conns = [script(vt, [(T0 + 60, Liquidation("ETH", T0 + 60, "okx", "short", 50.0, 3.0)),
                                    (T0 + 61, Liquidation("ETH", T0 + 61, "okx", "short", float("nan"), 3.0)),
                                    (T0 + 62, Liquidation("XYZ", T0 + 62, "okx", "long", 1.0, 3.0))])]
        sink = FakeSink(vt)
        hub = make_hub(vt, {"hyperliquid": hl, "binance": bnl, "bybit": by, "okx": ok}, sink,
                       bars=("hyperliquid",), liqs=("binance", "bybit", "okx"))
        await hub.choose_venue()
        task = await start(vt, hub, ("BTC", "ETH"))
        await vt.advance(T0 + 20)
        assert hub.liq_sources() == {}                 # nothing heard yet, and not up for long
        await vt.advance(T0 + 100)
        assert sink.of("liq") == [("liq", "bybit", "BTC", T0 + 30), ("liq", "okx", "ETH", T0 + 60),
                                  ("liq", "bybit", "BTC", T0 + 90)]
        assert hub.liq_sources() == {"bybit": T0 + 5, "okx": T0 + 5}
        blocked = row(hub, "binance", "liquidations")
        assert blocked.ok is False and blocked.detail == BLOCKED_451
        assert row(hub, "bybit", "liquidations").ok is True
        assert bnl.times("stream_liquidations") == [T0 + 5]
        assert hub.blocked() == {"binance": BLOCKED_451}
        await vt.advance(T0 + 3 * 86400)               # never asked again in this run
        assert bnl.times("stream_liquidations") == [T0 + 5]
        assert row(hub, "binance", "liquidations").detail == BLOCKED_451
        assert set(hub.liq_sources()) == {"bybit", "okx"}
        assert not task.done()
        await stop(task)

    run(main())


# ----------------------------------------------------------------------------------------------
# Backoff, sink errors, cancellation, inputs
# ----------------------------------------------------------------------------------------------

def test_the_backoff_schedule_doubles_from_1_s_and_waits_out_rate_limits():
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt, kinds=BAR_KINDS + ("ctx",))
        history(bn)
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn}, sink)
        await hub.choose_venue()
        bn.fail["ctx"] = [FeedError("binance: HTTP 502")] * 3 + [
            RateLimited("binance: rate limited (HTTP 429)"),
            RateLimited("binance: rate limited (HTTP 429)", 45.0),
            None,
            FeedError("binance: HTTP 502")]
        task = await start(vt, hub)
        await vt.advance(T0 + 140)
        offsets = [round(t - T0) for t in bn.times("ctx")]
        #            1 s  2 s  4 s  30 s (429)  45 s (retry_after)  ok +15 s  fail, reset to 1 s  +15 s
        assert offsets == [5, 6, 8, 12, 42, 87, 102, 103, 118, 133]
        await stop(task)

    run(main())


def test_the_backoff_is_capped_at_60_s():
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt, kinds=BAR_KINDS + ("ctx",))
        history(bn)
        hub = make_hub(vt, {"binance": bn}, FakeSink(vt))
        await hub.choose_venue()
        bn.rule["ctx"] = lambda *a: FeedError("binance: HTTP 502")
        task = await start(vt, hub)
        await vt.advance(T0 + 300)
        assert [round(t - T0) for t in bn.times("ctx")] == [5, 6, 8, 12, 20, 36, 68, 128, 188, 248]
        assert "HTTP 502" in row(hub, "binance", "ctx").detail
        await stop(task)

    run(main())


def test_a_sink_exception_is_counted_and_never_kills_run():
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt, kinds=BAR_KINDS + ("ctx",))
        history(bn)
        bn.trade_conns = [script(vt, [(T0 + 10 + i, "BTC", tr(T0 + 10 + i)) for i in range(3)])]
        sink = FakeSink(vt, raise_on={"on_trade": -1, "on_ctx": -1})
        hub = make_hub(vt, {"binance": bn}, sink)
        await hub.choose_venue()
        task = await start(vt, hub)
        await vt.advance(T0 + 60)
        assert sink.of("trade") == [("trade", "BTC", T0 + 10 + i, T0 + 10 + i) for i in range(3)]
        assert bn.times("ctx") == [T0 + 5, T0 + 20, T0 + 35, T0 + 50]       # the poll keeps going
        assert not task.done()
        assert bn.escaped == []
        assert "engine error x3" in row(hub, "binance", "trades", "BTC").detail
        assert "engine error x4" in row(hub, "binance", "ctx").detail
        await stop(task)

    run(main())


def test_without_a_sink_nothing_breaks_and_bind_connects_one():
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt)
        history(bn)
        bn.trade_conns = [script(vt, [(T0 + 10, "BTC", tr(T0 + 10)), (T0 + 30, "BTC", tr(T0 + 30))])]
        hub = make_hub(vt, {"binance": bn})
        await hub.choose_venue()
        task = await start(vt, hub)
        await vt.advance(T0 + 20)
        sink = FakeSink(vt)
        hub.bind(sink)
        await vt.advance(T0 + 40)
        assert sink.of("trade") == [("trade", "BTC", T0 + 30, T0 + 30)]
        await stop(task)

    run(main())


def test_a_clean_cancel_stops_every_task_and_delivers_nothing_after():
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt, kinds=BAR_KINDS + ("ctx", "book", "liquidations"))
        by = FakeSource("bybit", vt, kinds=("liquidations",), reach=0.0)
        history(bn)
        bn.trade_conns = reconnect_scripts(vt, later=(T0 + 150, T0 + 151))
        sink = FakeSink(vt)
        hub = make_hub(vt, {"binance": bn, "bybit": by}, sink, liqs=("binance", "bybit"))
        await hub.choose_venue()
        task = await start(vt, hub, ("BTC", "ETH"))
        await vt.advance(T0 + 160)                     # trades held, waiting for 12:02 to close
        assert sink.of("trade") == [("trade", "BTC", T0 + 10, T0 + 10)]
        before = len(sink.calls)
        await stop(task)
        await vt.settle()
        assert [t for t in asyncio.all_tasks() if t is not asyncio.current_task()] == []
        assert bn.cancelled >= 2 and by.cancelled == 1           # trade and liquidation streams
        calls = (len(bn.calls), len(by.calls))
        await vt.advance(T0 + 600)
        assert len(sink.calls) == before                        # the held trades are never delivered
        assert (len(bn.calls), len(by.calls)) == calls

    run(main())


def test_run_accepts_none_a_bare_symbol_and_ignores_unknown_symbols():
    async def main():
        for given, expected in ((None, ("BTC", "ETH", "SOL", "DOGE", "kPEPE", "WIF", "FARTCOIN", "TRUMP")),
                                ("BTC", ("BTC",)),
                                (["XYZ", "BTC", "BTC", 7, "SOL"], ("BTC", "SOL"))):
            vt = VirtualTime()
            bn = FakeSource("binance", vt)
            history(bn)
            hub = make_hub(vt, {"binance": bn}, FakeSink(vt))
            await hub.choose_venue()
            task = asyncio.create_task(hub.run(given))
            await vt.advance(T0 + 10)
            assert bn.args("stream_trades") == [expected], given
            await stop(task)

    run(main())


def test_status_rows_are_feed_status_with_short_clean_details():
    async def main():
        vt = VirtualTime()
        bn = FakeSource("binance", vt, kinds=BAR_KINDS + ("ctx", "book"))
        hl = FakeSource("hyperliquid", vt)
        by = FakeSource("bybit", vt, kinds=("liquidations",), reach=0.0)
        history(bn)
        history(hl)
        bn.rule["ctx"] = lambda *a: FeedError("binance: " + "x\x00\x1b" * 200)
        hub = make_hub(vt, {"binance": bn, "hyperliquid": hl, "bybit": by}, FakeSink(vt),
                       bars=("binance", "hyperliquid"), liqs=("bybit",))
        await hub.choose_venue()
        task = await start(vt, hub, ("BTC", "ETH"))
        await vt.advance(T0 + 60)
        rows = hub.status()
        assert rows and all(isinstance(r, FeedStatus) for r in rows)
        assert all(len(r.detail) <= MAX_DETAIL and "\x00" not in r.detail and "\x1b" not in r.detail for r in rows)
        kinds = {(r.source, r.kind) for r in rows}
        assert {("binance", "candles"), ("hyperliquid", "candles"), ("binance", "trades"),
                ("binance", "ctx"), ("binance", "book"), ("bybit", "liquidations")} <= kinds
        trades = [r for r in rows if r.kind == "trades"]
        assert [r.symbol for r in trades] == ["BTC", "ETH"]           # one row per symbol, named by its field
        assert not any(r.detail.startswith(("BTC", "ETH")) for r in trades)
        assert all(r.symbol == "" for r in rows if r.kind != "trades")   # whole-source rows
        assert row(hub, "binance", "ctx").ok is False
        assert hub.status() == rows                     # status is a read, not a change
        await stop(task)

    run(main())
