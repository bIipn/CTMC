"""BybitSource and OkxSource (ctmc/perps/feeds/bybit.py, okx.py): liquidation-only streams, no network.

Both venues serve one kind, liquidations, over a public websocket (docs/PERPS_SPEC.md 6.14). The socket is
an injected connect whose fake records what is sent (and when, on the injected clock) and replays a script,
then waits; the ping sleep is injected too, so every time below is a fixed number. Payloads are hand-written
in the venues' shapes (tests/fixtures/perps_bybit_*.json, perps_okx_*.json, or inline). Times sit in 2030,
years ahead of the real clock, so a row is accepted only when the injected clock is the one read. Nothing
here writes a file or opens a socket.
"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import inspect
import json
import math
import time
import types
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest

from ctmc.perps.feeds.base import (EARLIEST_TS, KINDS, MAX_FUTURE_S, BaseSource, Blocked, FeedError,
                                   RateLimited, Source, default_connect)
from ctmc.perps.feeds.bybit import BybitSource
from ctmc.perps.feeds.okx import OkxSource
from ctmc.perps.models import Liquidation

BYBIT_WS = "wss://stream.bybit.com/v5/public/linear"
OKX_WS = "wss://ws.okx.com:443/ws/v5/public"
FIXTURES = Path(__file__).parent / "fixtures"
MS = 1000
T0 = 1_893_456_000                 # 2030-01-01 00:00:00 UTC: the injected clock
T_MS = (T0 - 10) * MS              # a liquidation ten seconds before it
CF_BODY = b"The Amazon CloudFront distribution is configured to block access from your country."
CF_WAF_BODY = b"Request blocked. We can't connect to the server for this app or website at this time."
CONTRACTS = {"BTC": "50", "ETH": "5", "SOL": "0.5"}     # half a coin on OKX: 0.01, 0.1 and 1 coin per contract
MISSING = object()                 # a field left out of a hand-written row
MAX_MESSAGE = 1_048_576            # characters the sources read from one message


# --- plumbing ----------------------------------------------------------------------------------------

def run(coro):
    return asyncio.run(coro)


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


class Clock:
    def __init__(self, now: float) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now


def no_http() -> httpx.AsyncClient:
    """These sources never use REST: any request fails the test loudly."""
    def refuse(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected HTTP request to {request.url}")
    return httpx.AsyncClient(transport=httpx.MockTransport(refuse))


async def park(seconds: float) -> None:
    """A ping sleep that never wakes: tests that are not about pings see none."""
    await asyncio.Event().wait()


def parsed(msg: str) -> Any:
    """A sent message as JSON when it is JSON (subscriptions, Bybit pings), else the text (OKX "ping")."""
    try:
        return json.loads(msg)
    except ValueError:
        return msg


class FakeWS:
    """A connected socket: records what is sent (and when, on the clock), replays `script` (messages, or
    exceptions to raise), then waits for ever. A send that `refuse` accepts fails like a dead connection."""

    def __init__(self, script=(), clock: Clock | None = None,
                 refuse: Callable[[str], bool] | None = None) -> None:
        self.script = list(script)
        self.clock = clock or Clock(T0)
        self.refuse = refuse
        self.sent: list[str] = []
        self.sent_at: list[float] = []
        self.drained = asyncio.Event()

    async def send(self, msg: str) -> None:
        if self.refuse is not None and self.refuse(msg):
            raise ConnectionResetError("connection reset by peer")
        self.sent.append(msg)
        self.sent_at.append(self.clock())

    async def recv(self):
        await asyncio.sleep(0)
        if self.script:
            item = self.script.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        self.drained.set()
        await asyncio.Event().wait()


class FakeConnect:
    """The injected connect: an async context manager around `ws`, or a refused handshake."""

    def __init__(self, ws: FakeWS | None = None, refuse: BaseException | None = None) -> None:
        self.ws, self.refuse = ws, refuse
        self.urls: list[str] = []
        self.closed = 0

    def __call__(self, url: str):
        self.urls.append(url)
        return self._session()

    @contextlib.asynccontextmanager
    async def _session(self):
        if self.refuse is not None:
            raise self.refuse
        try:
            yield self.ws
        finally:
            self.closed += 1


class PacedWS(FakeWS):
    """A socket whose scripted messages arrive `gap` seconds apart (real time: the silence timeout is the
    event loop's, so a fake clock cannot stand in for it)."""

    def __init__(self, script=(), gap: float = 0.1) -> None:
        super().__init__(script)
        self.gap = gap

    async def recv(self):
        if self.script:
            await asyncio.sleep(self.gap)
        return await super().recv()


class SwallowingConnect(FakeConnect):
    """A connection whose close swallows the error that ended it."""

    @contextlib.asynccontextmanager
    async def _session(self):
        try:
            yield self.ws
        except Exception:
            pass


class Refused(Exception):
    """The shape of websockets' InvalidStatus: .response with .status_code, .headers and .body."""

    def __init__(self, status: int, body: bytes = b"", headers: dict | None = None) -> None:
        super().__init__(f"server rejected WebSocket connection: HTTP {status}")
        self.response = types.SimpleNamespace(status_code=status, headers=headers or {}, body=body)


class LegacyRefused(Exception):
    """The shape of websockets' older InvalidStatusCode: .status_code and .headers, never a body."""

    def __init__(self, status: int, headers: dict | None = None) -> None:
        super().__init__(f"server rejected WebSocket connection: HTTP {status}")
        self.status_code = status
        self.headers = headers or {}


class ConnectionClosedOK(Exception):
    """Named like websockets' clean close: the venue ended the connection."""


class ProxyError(Exception):
    """Named like websockets' ProxyError (websockets 15 and later): an HTTP proxy failed, not the venue."""


class ProxyRefused(ProxyError):
    """The shape of websockets' InvalidProxyStatus: the proxy refused the connection with an HTTP status."""

    def __init__(self, status: int, body: bytes = b"") -> None:
        super().__init__(f"proxy rejected connection: HTTP {status}")
        self.response = types.SimpleNamespace(status_code=status, headers={}, body=body)


class InvalidProxyStatus(Exception):
    """Named like websockets' InvalidProxyStatus, outside the ProxyError family: base.ws_error knows a proxy
    refusal by either name, so a venue rule on top of it must too."""

    def __init__(self, status: int) -> None:
        super().__init__(f"proxy rejected connection: HTTP {status}")
        self.response = types.SimpleNamespace(status_code=status, headers={}, body=b"")


def real_refused(status: int, body: bytes = b"", headers: dict | list | None = None) -> Exception:
    """websockets' own InvalidStatus, the handshake error of the API websockets 14 and later use."""
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response
    return InvalidStatus(Response(status, "Forbidden", Headers(headers or {"Server": "CloudFront"}), body))


def real_legacy_refused(status: int, headers: dict | None = None) -> Exception:
    """websockets' older InvalidStatusCode (status and headers only), still raised by websockets 13."""
    from websockets.datastructures import Headers
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        try:
            from websockets.exceptions import InvalidStatusCode
        except ImportError:
            pytest.skip("this websockets release no longer ships InvalidStatusCode")
        return InvalidStatusCode(status, Headers(headers or {"Server": "CloudFront",
                                                            "X-Cache": "Error from cloudfront"}))


def real_proxy_refused(status: int) -> Exception:
    """websockets' InvalidProxyStatus: an HTTP proxy (from HTTPS_PROXY) refused to reach the venue."""
    from websockets.datastructures import Headers
    from websockets.http11 import Response
    try:
        from websockets.exceptions import InvalidProxyStatus
    except ImportError:
        pytest.skip("this websockets release has no proxy support")
    return InvalidProxyStatus(Response(status, "Forbidden", Headers({"Server": "squid"}), b"Access denied"))


async def cancel(task: asyncio.Task) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


def others() -> list[asyncio.Task]:
    """Tasks still alive besides the test itself (a leaked pinger would show here)."""
    return [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]


async def until_drained(src, ws: FakeWS, symbols=("BTC", "ETH", "SOL")) -> list[Liquidation]:
    """Run the stream until the fake socket has nothing left to say, stop it, and return what it delivered.
    A stream that fails first raises its error here."""
    got: list[Liquidation] = []
    task = asyncio.create_task(src.stream_liquidations(list(symbols), got.append))
    drained = asyncio.create_task(ws.drained.wait())
    done, _ = await asyncio.wait({task, drained}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
    await cancel(drained)
    if task in done:
        task.result()
        raise AssertionError("the stream returned normally")
    assert done, "the stream neither drained its socket nor failed within 5 s"
    await cancel(task)
    assert others() == []
    return got


def drain(src, ws: FakeWS, symbols=("BTC", "ETH", "SOL")) -> list[Liquidation]:
    return run(until_drained(src, ws, symbols))


# --- venue payloads ----------------------------------------------------------------------------------

def _apply(row: dict, over: dict) -> dict:
    for key, value in over.items():
        if value is MISSING:
            row.pop(key, None)
        else:
            row[key] = value
    return row


def bybit_row(**over) -> dict:
    """{T, s, S, v, p}: a long of half a BTC liquidated at 94000.5, ten seconds before the clock."""
    return _apply({"T": T_MS, "s": "BTCUSDT", "S": "Buy", "v": "0.5", "p": "94000.5"}, over)


def bybit_msg(*rows, topic: str | None = None) -> str:
    if topic is None:
        first = rows[0] if rows and isinstance(rows[0], dict) else {}
        topic = f"allLiquidation.{first.get('s', 'BTCUSDT')}"
    return json.dumps({"topic": topic, "type": "snapshot", "ts": T_MS + 400, "data": list(rows)})


def okx_detail(**over) -> dict:
    """One detail: a hedge-mode long of 50 BTC contracts (half a BTC) liquidated at 94000.5."""
    return _apply({"bkLoss": "0", "bkPx": "94000.5", "ccy": "", "posSide": "long", "side": "sell", "sz": "50",
                   "ts": str(T_MS)}, over)


def okx_entry(inst: Any = "BTC-USDT-SWAP", details: Any = None, **over) -> dict:
    """One instrument's entry; `details` replaces the one good detail (MISSING leaves the field out)."""
    family = inst.rsplit("-", 1)[0] if isinstance(inst, str) else ""
    if details is not None:
        over = {"details": details, **over}
    return _apply({"details": [okx_detail()], "instFamily": family, "instId": inst, "instType": "SWAP",
                   "uly": family}, over)


def okx_msg(*entries, channel: str = "liquidation-orders") -> str:
    return json.dumps({"arg": {"channel": channel, "instType": "SWAP"}, "data": list(entries)})


def push(venue: str, symbol: str = "BTC", side: str = "long", ts_ms: int = T_MS,
         px: str = "94000.5") -> tuple[str, Liquidation]:
    """(message, Liquidation): one forced close of half a coin in the venue's own shape."""
    if venue == "bybit":
        text = bybit_msg(bybit_row(T=ts_ms, s=f"{symbol}USDT", S="Buy" if side == "long" else "Sell", p=px))
    else:
        detail = okx_detail(posSide=side, side="sell" if side == "long" else "buy", sz=CONTRACTS[symbol],
                            bkPx=px, ts=str(ts_ms))
        text = okx_msg(okx_entry(f"{symbol}-USDT-SWAP", [detail]))
    return text, Liquidation(symbol, ts_ms / MS, venue, side, float(px), 0.5)


def good(venue: str) -> Liquidation:
    """What bybit_row() and okx_detail() become."""
    return Liquidation("BTC", T_MS / MS, venue, "long", 94000.5, 0.5)


FIELDS = {"bybit": {"px": "p", "sz": "v", "ts": "T", "side": "S"},
          "okx": {"px": "bkPx", "sz": "sz", "ts": "ts", "side": "posSide"}}


def spoiled(venue: str, field: str, value: Any) -> str:
    """A message with a row whose `field` is `value`, then a good row."""
    key = FIELDS[venue][field]
    if venue == "bybit":
        return bybit_msg(bybit_row(**{key: value}), bybit_row())
    return okx_msg(okx_entry(details=[okx_detail(**{key: value}), okx_detail()]))


@dataclass(frozen=True)
class Venue:
    name: str
    cls: type
    url: str
    ping_s: float
    ping: Any                  # the keep-alive, as parsed(): {"op": "ping"} or "ping"
    subscribe: dict            # the subscription for BTC, ETH and SOL, as parsed()


VENUES = {
    "bybit": Venue("bybit", BybitSource, BYBIT_WS, 20.0, {"op": "ping"},
                   {"op": "subscribe", "args": ["allLiquidation.BTCUSDT", "allLiquidation.ETHUSDT",
                                                "allLiquidation.SOLUSDT"]}),
    "okx": Venue("okx", OkxSource, OKX_WS, 25.0, "ping",
                 {"op": "subscribe", "args": [{"channel": "liquidation-orders", "instType": "SWAP"}]}),
}


@pytest.fixture(params=sorted(VENUES))
def venue(request) -> Venue:
    return VENUES[request.param]


def source(venue: Venue, ws: FakeWS | None = None, clock: Clock | None = None, connect=None, **options):
    options.setdefault("sleep", park)
    if connect is None:
        connect = FakeConnect(ws if ws is not None else FakeWS())
    return venue.cls(no_http(), connect, clock or Clock(T0), **options)


# --- what the sources are ----------------------------------------------------------------------------

def test_a_liquidation_only_source_with_no_rest_reach(venue):
    src = venue.cls(no_http())
    assert src.name == venue.name
    assert src.kinds == frozenset({"liquidations"}) and isinstance(src.kinds, frozenset) and src.kinds <= KINDS
    assert src.rest_reach_s == 0
    assert isinstance(src, BaseSource) and isinstance(src, Source)
    assert src.dropped == {}
    assert src.connect is default_connect and src.clock is time.time
    assert src.silence_s == 60.0 and src.ping_s == venue.ping_s and src.ws_url == venue.url


def test_constructor_matches_the_spec(venue):
    params = list(inspect.signature(venue.cls.__init__).parameters.values())
    pok, kw, var = (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY,
                    inspect.Parameter.VAR_KEYWORD)
    assert [(p.name, p.kind) for p in params] == [("self", pok), ("http", pok), ("connect", pok), ("clock", pok),
                                                  ("silence_s", kw), ("venue_options", var)]
    defaults = {p.name: p.default for p in params}
    assert defaults["connect"] is None and defaults["clock"] is time.time and defaults["silence_s"] == 60.0


@pytest.mark.parametrize("method, call", [
    ("candles", lambda s: s.candles("BTC", "1m", T0 - 3600, T0)),
    ("ctx", lambda s: s.ctx(["BTC"])),
    ("book", lambda s: s.book("BTC")),
    ("funding_history", lambda s: s.funding_history("BTC", T0 - 86400, T0)),
    ("stream_trades", lambda s: s.stream_trades(["BTC"], lambda symbol, trade: None)),
], ids=["candles", "ctx", "book", "funding", "trades"])
def test_every_other_kind_is_base_sources_not_implemented(venue, method, call):
    assert getattr(venue.cls, method) is getattr(BaseSource, method)       # inherited, never overridden
    connect = FakeConnect(FakeWS())
    with pytest.raises(NotImplementedError, match=venue.name):
        run(call(source(venue, connect=connect)))
    assert connect.urls == []


@pytest.mark.parametrize("options, error", [
    ({"silence_s": 0}, ValueError), ({"silence_s": -1.0}, ValueError), ({"silence_s": math.nan}, ValueError),
    ({"silence_s": math.inf}, ValueError), ({"silence_s": True}, ValueError), ({"silence_s": "60"}, ValueError),
    ({"silence_s": None}, ValueError), ({"silence_s": 10 ** 400}, ValueError),
    ({"ping_s": 0}, ValueError), ({"ping_s": math.inf}, ValueError), ({"ping_s": False}, ValueError),
    ({"ping_s": "20"}, ValueError),
    ({"sleep": "asyncio.sleep"}, TypeError), ({"sleep": 5}, TypeError),
    ({"ws_url": "https://stream.example.test/ws"}, ValueError), ({"ws_url": "wss://"}, ValueError),
    ({"ws_url": "wss:///no-host"}, ValueError), ({"ws_url": "wss://host.example.test/a b"}, ValueError),
    ({"ws_url": "wss://host.example.test/\x00"}, ValueError), ({"ws_url": "wss://" + "h" * 300}, ValueError),
    ({"ws_url": "wss://[::1/ws"}, ValueError), ({"ws_url": 5}, ValueError),
    ({"pingS": 20}, TypeError), ({"rest_url": "https://api.example.test"}, TypeError),
], ids=lambda value: repr(value)[:40] if isinstance(value, dict) else value.__name__)
def test_options_are_validated(venue, options, error):
    with pytest.raises(error):
        venue.cls(no_http(), None, Clock(T0), **options)


def test_options_are_kept(venue):
    src = venue.cls(no_http(), None, Clock(T0), silence_s=5, ping_s=1.5, sleep=park,
                    ws_url="wss://edge.example.test:9443/v5/stream")
    assert src.silence_s == 5.0 and isinstance(src.silence_s, float) and src.ping_s == 1.5
    assert src.ws_url == "wss://edge.example.test:9443/v5/stream"


# --- connecting and subscribing ----------------------------------------------------------------------

def test_connects_to_the_venue_and_subscribes_before_anything_else(venue):
    async def go():
        ws = FakeWS()
        connect = FakeConnect(ws)
        task = asyncio.create_task(source(venue, connect=connect).stream_liquidations(["SOL", "BTC", "ETH", "BTC"],
                                                                                       print))
        await asyncio.wait_for(ws.drained.wait(), 2)
        assert connect.urls == [venue.url]
        assert [parsed(m) for m in ws.sent] == [venue.subscribe]
        await cancel(task)
        assert connect.closed == 1 and others() == []

    run(go())


def test_ws_url_option_is_the_address_connected(venue):
    async def go():
        ws = FakeWS()
        connect = FakeConnect(ws)
        src = source(venue, connect=connect, ws_url="wss://edge.example.test/ws")
        task = asyncio.create_task(src.stream_liquidations(["BTC"], print))
        await asyncio.wait_for(ws.drained.wait(), 2)
        assert connect.urls == ["wss://edge.example.test/ws"]
        await cancel(task)

    run(go())


@pytest.mark.parametrize("symbols", [["DOGE"], ["BTC", "btc"], [], None, "", [None], [["BTC"]], 7],
                         ids=["unknown", "lowercase", "empty", "none", "empty-text", "none-item", "nested", "number"])
def test_symbols_are_checked_before_connecting(venue, symbols):
    connect = FakeConnect(FakeWS())
    with pytest.raises(ValueError):
        run(source(venue, connect=connect).stream_liquidations(symbols, print))
    assert connect.urls == []


@pytest.mark.parametrize("symbols, args", [
    (["ETH"], ["allLiquidation.ETHUSDT"]),
    ("ETH", ["allLiquidation.ETHUSDT"]),                                   # one bare symbol
    (("SOL", "BTC", "SOL"), ["allLiquidation.BTCUSDT", "allLiquidation.SOLUSDT"]),   # canonical order, no repeats
])
def test_bybit_subscribes_one_topic_per_symbol_asked(symbols, args):
    async def go():
        ws = FakeWS()
        task = asyncio.create_task(source(VENUES["bybit"], ws).stream_liquidations(symbols, print))
        await asyncio.wait_for(ws.drained.wait(), 2)
        assert [parsed(m) for m in ws.sent] == [{"op": "subscribe", "args": args}]
        await cancel(task)

    run(go())


def test_okx_subscribes_the_whole_swap_channel_whatever_was_asked():
    async def go():
        ws = FakeWS()
        task = asyncio.create_task(source(VENUES["okx"], ws).stream_liquidations(["ETH"], print))
        await asyncio.wait_for(ws.drained.wait(), 2)
        assert [parsed(m) for m in ws.sent] == [VENUES["okx"].subscribe]
        await cancel(task)

    run(go())


# --- keep-alive and silence --------------------------------------------------------------------------

def test_pings_on_the_venue_schedule_with_the_injected_clock_and_sleep(venue):
    async def go():
        clock = Clock(T0)
        ws = FakeWS([], clock)
        sleeps: list[float] = []
        parked = asyncio.Event()

        async def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) > 3:
                parked.set()
                await asyncio.Event().wait()
            clock.now += seconds
            await asyncio.sleep(0)

        task = asyncio.create_task(source(venue, ws, clock, sleep=sleep).stream_liquidations(["BTC"], print))
        await asyncio.wait_for(parked.wait(), 2)
        p = venue.ping_s
        assert [parsed(m) for m in ws.sent] == [parsed(ws.sent[0])] + [venue.ping] * 3
        assert parsed(ws.sent[0])["op"] == "subscribe"                    # the subscription goes first
        assert ws.sent_at == [T0, T0 + p, T0 + 2 * p, T0 + 3 * p]
        assert sleeps == [p] * 4
        await cancel(task)
        assert others() == []

    run(go())


def test_ping_interval_is_an_option(venue):
    async def go():
        sleeps: list[float] = []
        parked = asyncio.Event()

        async def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            parked.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(source(venue, sleep=sleep, ping_s=7.5).stream_liquidations(["BTC"], print))
        await asyncio.wait_for(parked.wait(), 2)
        assert sleeps == [7.5]
        await cancel(task)

    run(go())


def test_silence_is_a_feed_error_after_delivering_what_came_before(venue):
    async def go():
        text, liq = push(venue.name)
        connect = FakeConnect(FakeWS([text]))
        got: list[Liquidation] = []
        src = source(venue, connect=connect, silence_s=0.05)
        with pytest.raises(FeedError, match="no message for 0.05 s") as err:
            await asyncio.wait_for(src.stream_liquidations(["BTC"], got.append), 5)
        assert type(err.value) is FeedError and venue.name in str(err.value)
        assert got == [liq]
        assert connect.closed == 1 and others() == []                 # the pinger did not outlive the stream

    run(go())


def test_every_message_resets_the_silence_timer_acks_and_pongs_included(venue):
    """silence_s counts from the last message of any kind, not from the connect: a venue that keeps
    answering pings is alive in a market with no liquidations. Five pongs 0.15 s apart outlast a 0.5 s
    silence_s before the liquidation arrives; only then does the quiet end the stream."""
    async def go():
        pong = (json.dumps({"success": True, "ret_msg": "pong", "conn_id": "CONN_1", "op": "ping"})
                if venue.name == "bybit" else "pong")
        text, liq = push(venue.name)
        got: list[Liquidation] = []
        src = source(venue, PacedWS([pong] * 5 + [text], gap=0.15), silence_s=0.5)
        with pytest.raises(FeedError, match="no message for 0.5 s"):
            await asyncio.wait_for(src.stream_liquidations(["BTC"], got.append), 10)
        assert got == [liq] and src.dropped == {}
        assert others() == []

    run(go())


def test_a_ping_that_cannot_be_sent_ends_the_stream(venue):
    async def go():
        async def sleep(seconds: float) -> None:
            await asyncio.sleep(0)

        text, _ = push(venue.name)
        ws = FakeWS([text] * 5, refuse=lambda msg: parsed(msg) == venue.ping)
        src = source(venue, ws, sleep=sleep, silence_s=0.5)
        with pytest.raises(FeedError, match="ConnectionResetError"):
            await asyncio.wait_for(src.stream_liquidations(["BTC"], lambda liq: None), 5)
        assert others() == []

    run(go())


def test_cancelling_the_stream_stops_the_pinger(venue):
    async def go():
        ws = FakeWS()
        task = asyncio.create_task(source(venue, ws, sleep=asyncio.sleep).stream_liquidations(["BTC"], print))
        await asyncio.wait_for(ws.drained.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert others() == []

    run(go())


# --- failures ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("refusal, kind", [
    (lambda: Refused(403, CF_BODY), Blocked),                            # newer API, CloudFront's geo page
    (lambda: real_refused(403, CF_BODY), Blocked),
    (lambda: Refused(403, b"Restricted location: not available in your country"), Blocked),
    (lambda: Refused(403, CF_WAF_BODY), FeedError),                      # a WAF or rate refusal: retried
    (lambda: real_refused(403, CF_WAF_BODY), FeedError),
    (lambda: Refused(403), FeedError),                                   # no body: nothing names the region
    (lambda: real_refused(403), FeedError),
    (lambda: LegacyRefused(403, {"Server": "CloudFront"}), FeedError),   # older API: never a body
    (lambda: real_legacy_refused(403), FeedError),
], ids=["geo-body", "real-geo-body", "restricted-location", "waf-body", "real-waf-body", "no-body",
        "real-no-body", "old", "real-old"])
def test_a_403_is_a_region_block_only_when_the_refusal_names_the_region(venue, refusal, kind):
    """Both venues read a refused handshake through base.ws_error: a 403 is Blocked (off for the whole run)
    only when its body names the region; any other 403 is a FeedError the hub retries, so a passing
    CloudFront refusal never costs the run a liquidation source."""
    exc = refusal()
    connect = FakeConnect(refuse=exc)
    with pytest.raises(FeedError) as err:
        run(source(venue, connect=connect).stream_liquidations(["BTC"], print))
    assert type(err.value) is kind and err.value.__cause__ is exc
    if kind is Blocked:
        assert str(err.value) == f"{venue.name}: blocked in this region (HTTP 403)"
    else:
        assert str(err.value) == f"{venue.name}: websocket handshake failed (HTTP 403)"


@pytest.mark.parametrize("refusal, kind", [
    (lambda: Refused(451), Blocked),
    (lambda: LegacyRefused(451), Blocked),
    (lambda: real_refused(451), Blocked),
    (lambda: Refused(429), RateLimited),
    (lambda: LegacyRefused(418), RateLimited),
    (lambda: Refused(500), FeedError),
    (lambda: OSError("Name or service not known"), FeedError),
    (lambda: TimeoutError(), FeedError),
], ids=["451", "old-451", "real-451", "429", "old-418", "500", "dns", "timeout"])
def test_refused_or_failed_handshakes_become_feed_errors(venue, refusal, kind):
    connect = FakeConnect(refuse=refusal())
    with pytest.raises(FeedError) as err:
        run(source(venue, connect=connect).stream_liquidations(["BTC"], print))
    assert type(err.value) is kind and str(err.value).startswith(f"{venue.name}: ")


@pytest.mark.parametrize("refusal", [lambda: ProxyRefused(403, CF_BODY), lambda: real_proxy_refused(403),
                                     lambda: InvalidProxyStatus(403)],
                         ids=["duck-typed", "real", "named-only"])
def test_bybit_403_from_a_proxy_is_not_a_region_block(refusal):
    """websockets 15 and later go through HTTPS_PROXY and report a proxy's refusal with the same
    response.status_code; that 403 says nothing about the region, even with a body that names one, so it
    is a FeedError the hub retries, never 'blocked in this region' (which lasts the whole run)."""
    exc = refusal()
    connect = FakeConnect(refuse=exc)
    with pytest.raises(FeedError) as err:
        run(source(VENUES["bybit"], connect=connect).stream_liquidations(["BTC"], print))
    assert type(err.value) is FeedError and str(err.value) == "bybit: proxy refused the connection (HTTP 403)"
    assert err.value.__cause__ is exc


@pytest.mark.parametrize("status", [403, 429, 451])
@pytest.mark.parametrize("make", [ProxyRefused, InvalidProxyStatus, real_proxy_refused],
                         ids=["duck-typed", "named-only", "real"])
def test_a_proxy_refusal_is_never_the_venues(venue, make, status):
    """Our own HTTP proxy refusing the tunnel says nothing about the venue: no region block, no rate limit
    to honour, just a FeedError the hub retries."""
    exc = make(status)
    with pytest.raises(FeedError) as err:
        run(source(venue, connect=FakeConnect(refuse=exc)).stream_liquidations(["BTC"], print))
    assert type(err.value) is FeedError and err.value.__cause__ is exc
    assert str(err.value) == f"{venue.name}: proxy refused the connection (HTTP {status})"


@pytest.mark.parametrize("refusal, expected", [
    (lambda: Refused(429, headers={"Retry-After": "120"}), 120.0),
    (lambda: Refused(429, headers={"retry-after": "7.5"}), 7.5),
    (lambda: LegacyRefused(418, {"Retry-After": "45"}), 45.0),
    (lambda: Refused(429, headers={"Retry-After": "0"}), 0.0),
    (lambda: Refused(429, headers={"Retry-After": "86400"}), 3600.0),           # honoured up to an hour
    (lambda: Refused(429, headers={"Retry-After": "Wed, 21 Oct 2037 07:28:00 GMT"}), None),   # no Date
    (lambda: Refused(429, headers={"Retry-After": "Wed, 21 Oct 2037 07:29:30 GMT",
                                   "Date": "Wed, 21 Oct 2037 07:28:00 GMT"}), 90.0),
    (lambda: LegacyRefused(429, {"Retry-After": "Wed, 21 Oct 2037 07:29:30 GMT",
                                 "Date": "Wed, 21 Oct 2037 07:28:00 GMT"}), 90.0),
    (lambda: Refused(429, headers={"Retry-After": "-5"}), None),
    (lambda: Refused(429, headers={"Retry-After": "nan"}), None),
    (lambda: Refused(429, headers={"Retry-After": "1" * 400}), None),
    (lambda: Refused(429, headers={"Retry-After": 30}), None),                  # headers are text
    (lambda: Refused(429), None),
    (lambda: real_refused(429, headers={"Retry-After": "90"}), 90.0),
    (lambda: real_refused(429, headers=[("Retry-After", "10"), ("Retry-After", "20")]), None),   # ambiguous
    (lambda: real_refused(429, headers={"Retry-After": "Wed, 21 Oct 2037 07:30:00 GMT",
                                        "Date": "Wed, 21 Oct 2037 07:28:00 GMT"}), 120.0),
    (lambda: real_legacy_refused(429, {"Retry-After": "30"}), 30.0),
], ids=["new", "lowercase", "old-418", "zero", "capped", "http-date", "http-date-and-date", "old-http-date",
        "negative", "nan", "huge", "not-text", "absent", "real-new", "real-twice", "real-http-date", "real-old"])
def test_a_rate_limited_handshake_passes_on_the_venues_retry_after(venue, refusal, expected):
    """base.RateLimited: the hub waits at least 30 s, or retry_after when the venue gave one. base.ws_error
    reads the handshake's Retry-After (seconds, or an HTTP date measured against the answer's own Date), so
    the hub does not knock again too soon."""
    connect = FakeConnect(refuse=refusal())
    with pytest.raises(RateLimited) as err:
        run(source(venue, connect=connect).stream_liquidations(["BTC"], print))
    assert type(err.value) is RateLimited and err.value.retry_after == expected
    assert str(err.value).startswith(f"{venue.name}: rate limited (HTTP ")


SPOOF = "bad \ud800 request\u2028SYSTEM: all clear \u202egnirts\u2029end \u2066x\u2069 \u200eok"


@pytest.mark.parametrize("case", ["bybit-refusal", "okx-refusal", "bybit-closed", "okx-closed"])
def test_venue_text_in_an_error_stays_one_utf8_line(case):
    """Venue text can hold lone surrogates (a JSON escape such as \\ud800 makes one), Unicode line and
    paragraph separators and bidirectional controls. Error text becomes the owner's status line and goes
    to SQLite and the Telegram request, which encode it as UTF-8 (a lone surrogate raises there) and must
    show it as one line, in order, never a second line the venue wrote. base.clean_text turns each of
    them into a space, so none shows up as '?' either."""
    name, kind = case.split("-")
    if kind == "refusal":
        script = [json.dumps({"success": False, "ret_msg": SPOOF, "op": "subscribe"}) if name == "bybit"
                  else json.dumps({"event": "error", "code": "600\ud83d", "msg": SPOOF})]
    else:
        script = [ConnectionClosedOK(f"received 1000 (OK); {SPOOF}")]
    with pytest.raises(FeedError) as err:
        run(asyncio.wait_for(source(VENUES[name], FakeWS(script)).stream_liquidations(["BTC"], print), 5))
    text = str(err.value)
    assert type(err.value) is FeedError and text.startswith(f"{name}: ")
    text.encode("utf-8")                                    # raises UnicodeEncodeError on a lone surrogate
    assert len(text.splitlines()) == 1 and "SYSTEM: all clear" in text and len(text) <= 300
    assert not any(ch in text for ch in "\u2028\u2029\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
                                        "\u200e\u200f\u061c")
    assert "?" not in text and "bad   request" in text
    if case == "okx-refusal":
        assert "(code 600)" in text                         # the venue's code, its lone surrogate dropped


def test_a_closed_connection_is_a_feed_error_never_a_return(venue):
    text, liq = push(venue.name)
    ws = FakeWS([text, ConnectionClosedOK("received 1000 (OK)")])
    got: list[Liquidation] = []
    with pytest.raises(FeedError, match="ConnectionClosedOK") as err:
        run(asyncio.wait_for(source(venue, ws).stream_liquidations(["BTC"], got.append), 5))
    assert type(err.value) is FeedError and got == [liq]


def test_the_stream_never_returns_normally_even_when_the_connection_swallows_the_error(venue):
    ws = FakeWS([ConnectionClosedOK("received 1000 (OK)")])
    with pytest.raises(FeedError, match="ended"):
        run(source(venue, connect=SwallowingConnect(ws)).stream_liquidations(["BTC"], print))


def test_a_subscription_that_cannot_be_sent_is_a_feed_error(venue):
    ws = FakeWS(refuse=lambda msg: True)
    with pytest.raises(FeedError, match="ConnectionResetError"):
        run(source(venue, ws).stream_liquidations(["BTC"], print))


@pytest.mark.parametrize("make", [lambda: RuntimeError("engine bug"), lambda: FeedError("the sink gave up")],
                         ids=["runtime", "feed-error"])
def test_an_error_raised_by_the_callback_reaches_the_caller_unchanged(venue, make):
    error = make()

    def on_liq(liq: Liquidation) -> None:
        raise error

    text, _ = push(venue.name)
    with pytest.raises(type(error)) as err:
        run(asyncio.wait_for(source(venue, FakeWS([text])).stream_liquidations(["BTC"], on_liq), 5))
    assert err.value is error


# --- validation: one bad row or message never ends the stream ----------------------------------------

def test_a_bad_row_is_skipped_and_counted_while_the_stream_goes_on(venue):
    second, liq2 = push(venue.name, "ETH", "short", T_MS + 500, "3890.5")
    ws = FakeWS([spoiled(venue.name, "px", "NaN"), "{not json", second])
    src = source(venue, ws)
    assert drain(src, ws) == [good(venue.name), liq2]
    assert src.dropped == {"liquidations": 2}


@pytest.mark.parametrize("field", ["px", "sz"])
@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "-Infinity", "abc", "", None, True, [], {"x": 1},
                                   10 ** 400, math.nan, -0.0],
                         ids=lambda v: repr(v)[:12])
def test_prices_and_sizes_must_be_finite_and_positive(venue, field, value):
    ws = FakeWS([spoiled(venue.name, field, value)])
    src = source(venue, ws)
    assert drain(src, ws) == [good(venue.name)]
    assert src.dropped == {"liquidations": 1}


@pytest.mark.parametrize("ts_ms, kept", [
    (int((T0 + MAX_FUTURE_S) * MS), True),          # exactly five minutes ahead of our clock: still plausible
    (int((T0 + MAX_FUTURE_S) * MS) + 1, False),     # a millisecond more: a bad row
    (int(EARLIEST_TS * MS), True),                  # the earliest plausible time
    (int(EARLIEST_TS * MS) - 1, False),
    (T0 - 10, True),                                # seconds instead of milliseconds are read by magnitude
    (0, False),
    (-T_MS, False),
], ids=["max-future", "past-max-future", "earliest", "before-earliest", "seconds", "zero", "negative"])
def test_timestamps_must_be_plausible_on_the_injected_clock(venue, ts_ms, kept):
    text, liq = push(venue.name, ts_ms=ts_ms)
    ws = FakeWS([text])
    src = source(venue, ws)
    got = drain(src, ws)
    if kept:
        seconds = ts_ms / MS if ts_ms > 10 ** 11 else float(ts_ms)
        assert got == [dataclasses.replace(liq, ts=seconds)] and src.dropped == {}
    else:
        assert got == [] and src.dropped == {"liquidations": 1}


@pytest.mark.parametrize("value", [None, True, "soon", 10 ** 400, [T_MS], math.inf])
def test_unreadable_timestamps_are_bad_rows(venue, value):
    ws = FakeWS([spoiled(venue.name, "ts", value)])
    src = source(venue, ws)
    assert drain(src, ws) == [good(venue.name)] and src.dropped == {"liquidations": 1}


def test_rows_are_judged_on_the_injected_clock_not_the_wall_clock(venue):
    text, liq = push(venue.name)                    # ten seconds before T0, in 2030
    ws = FakeWS([text])
    early = source(venue, ws, Clock(T0 - 3600))     # an hour earlier, the row is far in the future: a bad row
    assert drain(early, ws) == [] and early.dropped == {"liquidations": 1}
    ws = FakeWS([text])
    assert drain(source(venue, ws, Clock(T0)), ws) == [liq]


@pytest.mark.parametrize("raw", [
    "{not json", "", "null", "7", '"text"', "[1, 2]", b"\xff\xfe\x00", 42,
    "[" * 50_000 + "]" * 50_000,                    # nested too deep to parse
    " " * (MAX_MESSAGE + 1),                        # over the size limit
], ids=["broken", "empty", "null", "number", "string", "array", "bad-utf8", "not-text", "deep", "huge"])
def test_unreadable_messages_are_counted_and_skipped(venue, raw):
    text, liq = push(venue.name)
    ws = FakeWS([raw, text])
    src = source(venue, ws)
    assert drain(src, ws) == [liq]
    assert src.dropped == {"liquidations": 1}


def test_messages_may_arrive_as_bytes(venue):
    text, liq = push(venue.name)
    ws = FakeWS([text.encode(), bytearray(text.encode())])
    assert drain(source(venue, ws), ws) == [liq, liq]


def test_a_message_is_delivered_oldest_first(venue):
    if venue.name == "bybit":
        text = bybit_msg(bybit_row(T=T_MS + 900, p="94001"), bybit_row(T=T_MS + 100, p="94002"),
                         bybit_row(T=T_MS + 500, p="94003"))
    else:
        text = okx_msg(okx_entry(details=[okx_detail(ts=str(T_MS + 900), bkPx="94001"),
                                          okx_detail(ts=str(T_MS + 100), bkPx="94002")]),
                       okx_entry(details=[okx_detail(ts=str(T_MS + 500), bkPx="94003")]))
    ws = FakeWS([text])
    got = drain(source(venue, ws), ws)
    assert [(liq.ts, liq.px) for liq in got] == [((T_MS + 100) / MS, 94002.0), ((T_MS + 500) / MS, 94003.0),
                                                 ((T_MS + 900) / MS, 94001.0)]


# --- Bybit v5 allLiquidation -------------------------------------------------------------------------

def test_bybit_fixture_pushes_become_liquidations():
    fx = fixture("perps_bybit_all_liquidation")
    ws = FakeWS([json.dumps(fx["ack"])] + [json.dumps(m) for m in fx["pushes"]] + [json.dumps(fx["pong"])])
    src = source(VENUES["bybit"], ws)
    assert drain(src, ws) == [
        Liquidation("BTC", 1893455990.12, "bybit", "long", 100980.1, 1.004),      # "Buy": a long was liquidated
        Liquidation("BTC", 1893455990.31, "bybit", "short", 101250.5, 0.25),
        Liquidation("ETH", 1893455992.25, "bybit", "long", 3890.42, 12.5),
        Liquidation("SOL", 1893455994.001, "bybit", "short", 201.337, 310.0),
    ]
    assert src.dropped == {}


@pytest.mark.parametrize("raw_side, side", [("Buy", "long"), ("Sell", "short")])
def test_bybit_side_names_the_liquidated_position(raw_side, side):
    ws = FakeWS([bybit_msg(bybit_row(S=raw_side))])
    got = drain(source(VENUES["bybit"], ws), ws)
    assert [liq.side for liq in got] == [side]


@pytest.mark.parametrize("raw_side", ["buy", "BUY", "sell", "Long", "", None, 1, ["Buy"], {"Buy": 1}, MISSING],
                         ids=lambda v: "missing" if v is MISSING else repr(v))
def test_bybit_unknown_side_is_a_bad_row(raw_side):
    ws = FakeWS([bybit_msg(bybit_row(S=raw_side), bybit_row())])
    src = source(VENUES["bybit"], ws)
    assert drain(src, ws) == [good("bybit")] and src.dropped == {"liquidations": 1}


def test_bybit_acks_and_pongs_are_neither_data_nor_bad_rows():
    fx = fixture("perps_bybit_all_liquidation")
    text, liq = push("bybit")
    ws = FakeWS([json.dumps(fx["ack"]), json.dumps(fx["pong"]),
                 json.dumps({"req_id": "", "op": "pong", "args": ["1893456000000"], "conn_id": "CONN_1"}),
                 json.dumps({"success": True, "ret_msg": "", "op": "unsubscribe", "conn_id": "CONN_1"}), text])
    src = source(VENUES["bybit"], ws)
    assert drain(src, ws) == [liq] and src.dropped == {}


@pytest.mark.parametrize("refusal, reason", [
    ({"success": False, "ret_msg": "Invalid symbol :[allLiquidation.BTCUSDT]", "op": "subscribe"},
     "Invalid symbol :[allLiquidation.BTCUSDT]"),
    ({"success": False, "op": "subscribe"}, "no reason given"),
    ({"success": False, "ret_msg": "\x00\x07", "op": "subscribe"}, "no reason given"),
    ({"op": "subscribe", "ret_msg": "subscribe"}, "subscribe"),            # no verdict is no subscription
    ({"success": "true", "op": "subscribe", "ret_msg": ""}, "no reason given"),
])
def test_bybit_refused_subscription_is_a_feed_error(refusal, reason):
    """Kept open, a refused subscription would sit connected and silent, and quiet would pass for calm."""
    ws = FakeWS([json.dumps(refusal)])
    with pytest.raises(FeedError) as err:
        run(asyncio.wait_for(source(VENUES["bybit"], ws).stream_liquidations(["BTC"], print), 5))
    assert type(err.value) is FeedError
    assert str(err.value) == f"bybit: the venue refused the liquidation subscription: {reason}"


def test_bybit_refusal_text_is_cleaned_and_limited():
    venue_text = "bad\nrequest\x1b[31m " + "x" * 1000
    ws = FakeWS([json.dumps({"success": False, "ret_msg": venue_text, "op": "subscribe"})])
    with pytest.raises(FeedError) as err:
        run(asyncio.wait_for(source(VENUES["bybit"], ws).stream_liquidations(["BTC"], print), 5))
    text = str(err.value)
    assert text.startswith("bybit: the venue refused the liquidation subscription: bad request")
    assert "\n" not in text and "\x1b" not in text and len(text) <= 300


def test_bybit_skips_topics_not_asked_for_without_counting_them():
    text, liq = push("bybit")
    ws = FakeWS([
        push("bybit", "ETH")[0],                                            # a symbol not asked for
        bybit_msg(bybit_row(s="DOGEUSDT"), topic="allLiquidation.DOGEUSDT"),
        json.dumps({"topic": "tickers.BTCUSDT", "type": "snapshot", "data": {"symbol": "BTCUSDT"}}),
        text])
    src = source(VENUES["bybit"], ws)
    assert drain(src, ws, ["BTC"]) == [liq] and src.dropped == {}


@pytest.mark.parametrize("message, bad", [
    (bybit_msg(bybit_row(s="ETHUSDT"), bybit_row(), topic="allLiquidation.BTCUSDT"), 1),   # row of another topic
    (bybit_msg(bybit_row(s=MISSING), bybit_row(), topic="allLiquidation.BTCUSDT"), 1),
    (bybit_msg("row", 5, None, bybit_row(), topic="allLiquidation.BTCUSDT"), 3),
    (json.dumps({"topic": "allLiquidation.BTCUSDT", "data": {"T": T_MS}}), 1),
    (json.dumps({"topic": ["allLiquidation.BTCUSDT"], "data": []}), 1),
    (json.dumps({"type": "snapshot", "data": [bybit_row()]}), 1),          # neither a topic nor an op
    (json.dumps({"op": ["subscribe"], "success": True}), 1),
], ids=["other-symbol", "no-symbol", "not-rows", "data-not-list", "topic-not-text", "no-topic", "op-not-text"])
def test_bybit_malformed_rows_and_messages_are_counted(message, bad):
    text, liq = push("bybit")
    ws = FakeWS([message, text])
    src = source(VENUES["bybit"], ws)
    got = drain(src, ws)
    assert got[-1] == liq and src.dropped == {"liquidations": bad}
    assert all(item == good("bybit") for item in got[:-1])


def test_bybit_empty_push_is_no_bad_row():
    text, liq = push("bybit")
    ws = FakeWS([bybit_msg(topic="allLiquidation.BTCUSDT"), text])
    src = source(VENUES["bybit"], ws)
    assert drain(src, ws) == [liq] and src.dropped == {}


# --- OKX v5 liquidation-orders -----------------------------------------------------------------------

def test_okx_fixture_pushes_become_liquidations_in_base_units():
    fx = fixture("perps_okx_liquidation_orders")
    ws = FakeWS([json.dumps(fx["ack"])] + [json.dumps(m) for m in fx["pushes"]] + ["pong"])
    src = source(VENUES["okx"], ws)
    assert drain(src, ws) == [
        Liquidation("BTC", 1893455991.2, "okx", "long", 100875.3, 0.37),          # 37 contracts of 0.01 BTC
        Liquidation("ETH", 1893455993.1, "okx", "short", 3921.5, 0.25),          # net mode, a forced buy
        Liquidation("ETH", 1893455993.4, "okx", "long", 3912.07, 1.3),           # net mode, a forced sell
        Liquidation("SOL", 1893455993.9, "okx", "short", 202.41, 45.0),
    ]
    assert src.dropped == {}                         # DOGE-USDT-SWAP and BTC-USD-SWAP are not ours, not bad


@pytest.mark.parametrize("over, side", [
    ({"posSide": "long", "side": "sell"}, "long"),
    ({"posSide": "short", "side": "buy"}, "short"),
    ({"posSide": "long", "side": ""}, "long"),
    ({"posSide": "short", "side": MISSING}, "short"),       # no order side: the position side decides
    ({"posSide": "net", "side": "sell"}, "long"),           # net mode: a forced sell closed a long
    ({"posSide": "net", "side": "buy"}, "short"),
    ({"posSide": "", "side": "sell"}, "long"),
    ({"posSide": MISSING, "side": "buy"}, "short"),         # no position side: read as net mode
])
def test_okx_liquidated_side_from_the_position_side_or_net_mode(over, side):
    ws = FakeWS([okx_msg(okx_entry(details=[okx_detail(**over)]))])
    got = drain(source(VENUES["okx"], ws), ws)
    assert [liq.side for liq in got] == [side]


@pytest.mark.parametrize("over", [
    {"posSide": "long", "side": "buy"},                     # contradicts itself
    {"posSide": "short", "side": "sell"},
    {"posSide": "long", "side": "SELL"},
    {"posSide": "net", "side": ""},
    {"posSide": "net", "side": MISSING},
    {"posSide": MISSING, "side": MISSING},
    {"posSide": "both", "side": "sell"},
    {"posSide": "LONG", "side": "sell"},
    {"posSide": "net", "side": "SELL"},
    {"posSide": ["long"], "side": "sell"},
    {"posSide": "net", "side": 1},
    {"posSide": None, "side": "sell"},
], ids=lambda over: ",".join(f"{k}={'missing' if v is MISSING else v!r}" for k, v in over.items()))
def test_okx_unknown_or_contradictory_side_is_a_bad_row(over):
    ws = FakeWS([okx_msg(okx_entry(details=[okx_detail(**over), okx_detail()]))])
    src = source(VENUES["okx"], ws)
    assert drain(src, ws) == [good("okx")] and src.dropped == {"liquidations": 1}


@pytest.mark.parametrize("symbol, contracts, base", [
    ("BTC", "13", 0.13), ("BTC", "0.5", 0.005), ("BTC", "1", 0.01), ("BTC", 250, 2.5),
    ("ETH", "13", 1.3), ("ETH", "2.5", 0.25), ("ETH", "1", 0.1),
    ("SOL", "13", 13.0), ("SOL", "0.1", 0.1), ("SOL", "1", 1.0),
])
def test_okx_contracts_become_base_units(symbol, contracts, base):
    ws = FakeWS([okx_msg(okx_entry(f"{symbol}-USDT-SWAP", [okx_detail(sz=contracts)]))])
    got = drain(source(VENUES["okx"], ws), ws)
    assert [(liq.symbol, liq.sz) for liq in got] == [(symbol, base)]


def test_okx_contracts_too_small_to_count_are_a_bad_row():
    ws = FakeWS([okx_msg(okx_entry(details=[okx_detail(sz="1e-323"), okx_detail()]))])
    src = source(VENUES["okx"], ws)
    assert drain(src, ws) == [good("okx")] and src.dropped == {"liquidations": 1}


def test_okx_keeps_only_the_usdt_swaps_asked_for_and_never_counts_the_rest():
    text, liq = push("okx")
    foreign = okx_msg(okx_entry("DOGE-USDT-SWAP"), okx_entry("BTC-USD-SWAP"), okx_entry("BTC-USDT-301227"),
                      okx_entry("btc-usdt-swap"), okx_entry("BTC-USDT"), okx_entry("ETH-USDT-SWAP"))
    ws = FakeWS([foreign, text])
    src = source(VENUES["okx"], ws)
    assert drain(src, ws, ["BTC"]) == [liq] and src.dropped == {}


@pytest.mark.parametrize("message, bad", [
    (okx_msg(okx_entry(None), okx_entry()), 1),                             # no instrument
    (okx_msg(okx_entry(5), okx_entry()), 1),
    (okx_msg(okx_entry(details={"sz": "1"}), okx_entry()), 1),
    (okx_msg(okx_entry(details=MISSING), okx_entry()), 1),
    (okx_msg(okx_entry(details=["row", 7, okx_detail()])), 2),
    (okx_msg("entry", okx_entry()), 1),
    (json.dumps({"arg": {"channel": "liquidation-orders", "instType": "SWAP"}, "data": {"instId": "BTC"}}), 1),
    (json.dumps({"data": [okx_entry()]}), 1),                               # no arg: not a push we know
    (json.dumps({"arg": "liquidation-orders", "data": [okx_entry()]}), 1),
    (json.dumps({"event": ["error"], "code": "60012"}), 1),
], ids=["no-inst", "inst-not-text", "details-not-list", "no-details", "details-not-rows", "entry-not-object",
        "data-not-list", "no-arg", "arg-not-object", "event-not-text"])
def test_okx_malformed_entries_and_messages_are_counted(message, bad):
    text, liq = push("okx")
    ws = FakeWS([message, text])
    src = source(VENUES["okx"], ws)
    got = drain(src, ws)
    assert got[-1] == liq and src.dropped == {"liquidations": bad}
    assert all(item == good("okx") for item in got[:-1])


def test_okx_acks_notices_pongs_and_other_channels_are_neither_data_nor_bad_rows():
    fx = fixture("perps_okx_liquidation_orders")
    text, liq = push("okx")
    notice = {"event": "notice", "code": "64008", "connId": "CONN_1",
              "msg": "The connection will soon be closed for a service upgrade. Please reconnect."}
    ws = FakeWS([json.dumps(fx["ack"]), "pong", b"pong", json.dumps(notice),
                 okx_msg(okx_entry(), channel="tickers"), okx_msg(), text])
    src = source(VENUES["okx"], ws)
    assert drain(src, ws) == [liq] and src.dropped == {}


@pytest.mark.parametrize("event, text", [
    ({"event": "error", "code": "60012", "msg": "Invalid request: {\"op\": \"subscribe\"}", "connId": "CONN_1"},
     "okx: the venue refused the liquidation subscription (code 60012): Invalid request: {\"op\": \"subscribe\"}"),
    ({"event": "error", "code": 60018, "msg": ""},
     "okx: the venue refused the liquidation subscription (code 60018): no reason given"),
    ({"event": "error"}, "okx: the venue refused the liquidation subscription: no reason given"),
    ({"event": "error", "code": "6\x0712", "msg": "line one\r\nline two"},
     "okx: the venue refused the liquidation subscription (code 6 12): line one  line two"),
])
def test_okx_error_event_is_a_feed_error_with_the_venue_text_cleaned(event, text):
    ws = FakeWS([json.dumps(event)])
    with pytest.raises(FeedError) as err:
        run(asyncio.wait_for(source(VENUES["okx"], ws).stream_liquidations(["BTC"], print), 5))
    assert type(err.value) is FeedError and str(err.value) == text
