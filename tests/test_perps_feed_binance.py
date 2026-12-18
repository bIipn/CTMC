"""Binance USD-M source (docs/PERPS_SPEC.md 6.14): REST through httpx.MockTransport, websockets through
an injected fake connect, an injected clock. No real network anywhere; nothing is written to disk."""
from __future__ import annotations

import asyncio
import contextlib
import json
import math
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from ctmc.perps.feeds import base
from ctmc.perps.feeds.base import KINDS, BaseSource, Blocked, FeedError, RateLimited, Source
from ctmc.perps.feeds.binance import MAX_BODY, REFUSAL_BODY, WAF_BACKOFF_S, BinanceSource
from ctmc.perps.models import Bar, BookSnapshot, Liquidation, MarketCtx, Trade

FIXTURES = Path(__file__).parent / "fixtures"
NOW = 1797595230.0            # Friday 2026-12-18 12:00:30 UTC
T1155 = 1797594900            # 2026-12-18 11:55 UTC
DAY0 = 1797552000             # 2026-12-18 00:00 UTC
HOUR = 3600
MINUTE_MS = 60_000


def load(name):
    return json.loads((FIXTURES / f"perps_binance_{name}.json").read_text(encoding="utf-8"))


def run(coro):
    return asyncio.run(coro)


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


class Rest:
    """A fake Binance REST server: routes by path and records every request."""

    def __init__(self, routes=None, default=None):
        self.routes = dict(routes or {})
        self.default = default
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        route = self.routes.get(request.url.path, self.default)
        if route is None:
            return httpx.Response(404, json={"code": -1, "msg": "no such route in this test"})
        if callable(route):
            return route(request)
        return httpx.Response(200, json=route)

    def calls(self, path):
        return [dict(r.url.params) for r in self.requests if r.url.path == path]


def call(rest, fn, clock=None, **options):
    """Run fn(source) against the fake server and return (source, result)."""
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(rest)) as http:
            src = BinanceSource(http, clock=clock or Clock(), **options)
            return src, await fn(src)
    return run(go())


def fails(rest, fn, clock=None, **options):
    """Run fn(source) expecting a FeedError (or subclass) and return (source, error)."""
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(rest)) as http:
            src = BinanceSource(http, clock=clock or Clock(), **options)
            with pytest.raises(FeedError) as info:
                await fn(src)
            return src, info.value
    return run(go())


# ---------------------------------------------------------------- helpers: klines, funding, ctx

def kline(open_s, o=100.0, h=101.0, l=99.0, c=100.5, v=10.0, n=7, buy=4.0, tf_s=60):
    """One kline row in Binance's shape: 12 values, numbers as strings, times in ms."""
    open_ms = int(open_s) * 1000
    return [open_ms, str(o), str(h), str(l), str(c), str(v), open_ms + tf_s * 1000 - 1,
            str(round(v * c, 4)), n, str(buy), str(round(buy * c, 4)), "0"]


def kline_server(rows):
    """Serves klines like Binance: rows with open time in [startTime, endTime], at most `limit`."""
    def route(request):
        p = request.url.params
        lo, hi, limit = int(p["startTime"]), int(p["endTime"]), int(p["limit"])
        return httpx.Response(200, json=[r for r in rows if lo <= r[0] <= hi][:limit])
    return route


def funding_row(ts_s, rate="0.00010000", symbol="BTCUSDT", offset_ms=0):
    return {"symbol": symbol, "fundingRate": rate, "fundingTime": int(ts_s) * 1000 + offset_ms}


def funding_server(rows):
    def route(request):
        p = request.url.params
        lo, hi, limit = int(p["startTime"]), int(p["endTime"]), int(p["limit"])
        return httpx.Response(200, json=[r for r in rows if lo <= r["fundingTime"] <= hi][:limit])
    return route


def by_symbol(rows):
    """Answers like Binance's per-symbol endpoints: the row for ?symbol=, else HTTP 400."""
    def route(request):
        for row in rows:
            if row.get("symbol") == request.url.params.get("symbol"):
                return httpx.Response(200, json=row)
        return httpx.Response(400, json={"code": -1121, "msg": "Invalid symbol."})
    return route


def answers(table):
    """?symbol= -> whatever JSON the test wants returned for it (malformed on purpose)."""
    def route(request):
        return httpx.Response(200, json=table[request.url.params["symbol"]])
    return route


def ctx_rest(premium=None, oi=None, info=None):
    return Rest({
        "/fapi/v1/premiumIndex": premium or by_symbol(load("premium_index")),
        "/fapi/v1/openInterest": oi or by_symbol(load("open_interest")),
        "/fapi/v1/fundingInfo": load("funding_info") if info is None else info,
    })


def premium(symbol, next_s, time_s, rate="0.00010000", mark="212.36"):
    return {"symbol": symbol, "markPrice": mark, "indexPrice": mark, "lastFundingRate": rate,
            "nextFundingTime": int(next_s * 1000), "time": int(time_s * 1000)}


# ---------------------------------------------------------------- helpers: websockets

SILENT = object()     # a recv that never returns: only the silence timeout ends it


class FakeWS:
    def __init__(self, script):
        self.script = list(script)
        self.sent = []

    async def send(self, msg):
        self.sent.append(msg)

    async def recv(self):
        if not self.script:
            raise ConnectionError("closed by the test")
        item = self.script.pop(0)
        if item is SILENT:
            await asyncio.Event().wait()
        if isinstance(item, BaseException):
            raise item
        return item


class FakeConnect:
    def __init__(self, script=(), error=None):
        self.ws = FakeWS(script)
        self.error = error
        self.urls = []
        self.entered = self.exited = 0

    def __call__(self, url):
        self.urls.append(url)
        return self._session()

    @contextlib.asynccontextmanager
    async def _session(self):
        if self.error is not None:
            raise self.error
        self.entered += 1
        try:
            yield self.ws
        finally:
            self.exited += 1


class Handshake(Exception):
    """Shaped like websockets' InvalidStatus: the refused handshake's response on .response."""

    def __init__(self, status, body=b"", headers=None):
        super().__init__(f"server rejected WebSocket connection: HTTP {status}")
        self.response = SimpleNamespace(status_code=status, body=body, headers={} if headers is None else headers)


class LegacyHandshake(Exception):
    """Shaped like websockets' older InvalidStatusCode: .status_code and .headers."""

    def __init__(self, status, headers=None):
        super().__init__(f"server rejected WebSocket connection: HTTP {status}")
        self.status_code = status
        self.headers = {} if headers is None else headers


class ProxyError(Exception):
    """Named like websockets' ProxyError: our own HTTP proxy failed, not Binance."""


class ProxyRefused(ProxyError):
    """Shaped like websockets' InvalidProxyStatus: the proxy refused the tunnel."""

    def __init__(self, status, body=b""):
        super().__init__(f"proxy rejected connection: HTTP {status}")
        self.response = SimpleNamespace(status_code=status, body=body, headers={"Retry-After": "30"})


def run_stream(script, method="stream_trades", symbols=("BTC", "ETH", "SOL"), clock=None,
               silence_s=5.0, error=None, rest=None):
    """Run a stream until it fails; return (source, connect, delivered, error). `rest` answers the REST
    ping each stream sends first (default: 404 for everything, which lets the stream connect)."""
    conn = FakeConnect(script, error)
    got = []

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(rest or Rest())) as http:
            src = BinanceSource(http, conn, clock or Clock(), silence_s=silence_s)
            if method == "stream_trades":
                callback = lambda symbol, trade: got.append((symbol, trade))   # noqa: E731
            else:
                callback = got.append
            with pytest.raises(FeedError) as info:
                await getattr(src, method)(list(symbols), callback)
            return src, info.value

    src, err = run(go())
    return src, conn, got, err


def msg(obj):
    return json.dumps(obj)


def agg(symbol="BTCUSDT", p="97050.10", q="0.015", t=1797595229001, m=False, stream=None, e="aggTrade"):
    data = {"e": e, "s": symbol, "p": p, "q": q, "T": t, "m": m}
    return {"stream": stream if stream is not None else f"{symbol.lower()}@aggTrade", "data": data}


def force(symbol="BTCUSDT", side="SELL", q="0.250", p="96900.00", ap="96950.50", z="0.250",
          t=1797595229095, e="forceOrder"):
    order = {"s": symbol, "S": side, "q": q, "p": p, "ap": ap, "z": z, "T": t}
    return {"e": e, "E": t + 5, "o": {k: v for k, v in order.items() if v is not None}}


# ---------------------------------------------------------------- identity and options

def test_identity_kinds_and_reach():
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(Rest())) as http:
            return BinanceSource(http)
    src = run(go())
    assert src.name == "binance"
    assert src.kinds == KINDS == frozenset({"candles", "trades", "ctx", "book", "funding", "liquidations"})
    assert src.rest_reach_s == 30 * 86400
    assert isinstance(src, BaseSource) and isinstance(src, Source)
    assert src.connect is base.default_connect           # websockets only when a stream really starts
    assert src.silence_s == 60.0 and src.dropped == {}


def test_options_beyond_http_connect_clock_are_keyword_only():
    with pytest.raises(TypeError):
        BinanceSource(object(), None, Clock(), 30.0)


@pytest.mark.parametrize("bad", [0, -5, math.nan, math.inf, True, "60", None, 10 ** 400],
                         ids=lambda v: repr(v)[:12])
def test_silence_s_must_be_a_positive_finite_number(bad):
    with pytest.raises(ValueError):
        BinanceSource(object(), silence_s=bad)


def test_unknown_venue_option_is_refused():
    with pytest.raises(TypeError):
        BinanceSource(object(), testnet=True)


@pytest.mark.parametrize("bad", [7, 100.0, True, "100", 0, 5000])
def test_depth_limit_must_be_one_binance_serves(bad):
    with pytest.raises(ValueError):
        BinanceSource(object(), depth_limit=bad)


@pytest.mark.parametrize("option, bad", [
    ("rest_url", "http://fapi.binance.com"), ("rest_url", "https://fapi.binance.com/ x"),
    ("rest_url", "https://" + "a" * 300), ("rest_url", 7),
    ("ws_url", "ws://fstream.binance.com"), ("ws_url", "wss://fstream\n.binance.com"),
])
def test_base_url_options_are_checked(option, bad):
    with pytest.raises(ValueError):
        BinanceSource(object(), **{option: bad})


def test_base_url_options_are_used():
    rest = Rest({"/alt/fapi/v1/depth": load("depth")})
    _, book = call(rest, lambda s: s.book("BTC"), rest_url="https://example.test/alt/")
    assert rest.requests[0].url.host == "example.test" and book.bids
    conn = FakeConnect([])

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(Rest())) as http:
            src = BinanceSource(http, conn, Clock(), ws_url="wss://example.test/market")
            with pytest.raises(FeedError):
                await src.stream_liquidations(["BTC"], lambda liq: None)
    run(go())
    assert conn.urls == ["wss://example.test/market/ws/!forceOrder@arr"]


# ---------------------------------------------------------------- candles

def test_candles_fixture_closed_bars_only_with_binance_params():
    rest = Rest({"/fapi/v1/klines": kline_server(load("klines"))})
    src, bars = call(rest, lambda s: s.candles("BTC", "1m", T1155, T1155 + 360))
    assert [b.t for b in bars] == [T1155 + 60 * k for k in range(5)]        # 12:00 is still forming
    assert bars[0] == Bar(T1155, 97012.40, 97055.00, 96990.10, 97040.20, 152.311, buy_v=80.12, n=2841,
                          closed=True, src="binance")
    assert all(b.closed and b.src == "binance" for b in bars)
    assert rest.calls("/fapi/v1/klines") == [{
        "symbol": "BTCUSDT", "interval": "1m", "startTime": str(T1155 * 1000),
        "endTime": str(int(NOW * 1000) - 1), "limit": "1500"}]               # never past our clock
    assert src.dropped == {}                                                # forming is not malformed


def test_forming_bar_boundary_is_the_close_time_on_our_clock():
    rows = load("klines")
    rest = Rest({"/fapi/v1/klines": kline_server(rows)})
    _, bars = call(rest, lambda s: s.candles("BTC", "1m", T1155, T1155 + 360), clock=Clock(T1155 + 360))
    assert [b.t for b in bars][-1] == T1155 + 300                          # closed exactly at its end
    src, bars = call(rest, lambda s: s.candles("BTC", "1m", T1155, T1155 + 360),
                     clock=Clock(T1155 + 360 - 0.001))
    assert [b.t for b in bars][-1] == T1155 + 240 and src.dropped == {}


def test_candles_range_is_half_open_even_when_the_server_is_sloppy():
    t = T1155 - 900                                                         # every row below is closed
    rows = [kline(t + 60 * k) for k in range(-2, 8)]
    rest = Rest({"/fapi/v1/klines": rows})                                  # ignores the range entirely
    src, bars = call(rest, lambda s: s.candles("BTC", "1m", t, t + 300))
    assert [b.t for b in bars] == [t + 60 * k for k in range(5)]            # the bar opening at end is out
    assert src.dropped == {}


def test_candles_page_by_open_time():
    start = DAY0 - 3200 * 60
    rows = [kline(start + 60 * k) for k in range(3200)]
    rest = Rest({"/fapi/v1/klines": kline_server(rows)})
    _, bars = call(rest, lambda s: s.candles("ETH", "1m", start, DAY0))
    assert [b.t for b in bars] == [start + 60 * k for k in range(3200)]
    sent = rest.calls("/fapi/v1/klines")
    lo = start * 1000
    assert [int(p["startTime"]) for p in sent] == [lo, lo + 1499 * MINUTE_MS + 1, lo + 2999 * MINUTE_MS + 1]
    assert {p["limit"] for p in sent} == {"1500"} and {p["symbol"] for p in sent} == {"ETHUSDT"}
    assert {p["endTime"] for p in sent} == {str(DAY0 * 1000 - 1)}


def test_overlapping_pages_are_deduplicated_first_answer_wins():
    start = DAY0 - 1600 * 60
    served = []

    def route(request):
        p = request.url.params
        lo, hi, limit = int(p["startTime"]) - 3 * MINUTE_MS, int(p["endTime"]), int(p["limit"])
        n = 7 if not served else 999                                        # the repeat answers differ
        served.append(1)
        return httpx.Response(200, json=[kline(start + 60 * k, n=n) for k in range(1600)
                                         if lo <= (start + 60 * k) * 1000 <= hi][:limit])

    rest = Rest({"/fapi/v1/klines": route})
    _, bars = call(rest, lambda s: s.candles("BTC", "1m", start, DAY0))
    assert [b.t for b in bars] == [start + 60 * k for k in range(1600)]
    assert [b.n for b in bars[1497:1500]] == [7, 7, 7] and bars[-1].n == 999


def test_a_server_that_ignores_start_time_is_a_feed_error_not_a_loop():
    start = DAY0 - 3000 * 60
    page = [kline(start + 60 * k) for k in range(1500)]
    rest = Rest({"/fapi/v1/klines": page})
    _, err = fails(rest, lambda s: s.candles("BTC", "1m", start, DAY0))
    assert "progress" in str(err) and len(rest.requests) == 2


def test_a_dribbling_server_hits_the_page_cap():
    start = DAY0 - 3000 * 60

    def route(request):                                                     # 1 ms of progress per page
        t = int(request.url.params["startTime"])
        return httpx.Response(200, json=[[t] + kline(start)[1:]] * 1500)

    rest = Rest({"/fapi/v1/klines": route})
    _, err = fails(rest, lambda s: s.candles("BTC", "1m", start, DAY0))
    assert "finish" in str(err) and len(rest.requests) == 4                 # 2 pages needed + 2 slack


WILD_MS = 9_000_000_000_000_000        # a time far in the future: what a corrupt row might carry


@pytest.mark.parametrize("where", [700, 1499])                 # inside the first full page, and its last row
def test_one_row_with_a_wild_time_costs_that_row_not_the_rest_of_the_backfill(where):
    """Spec 6.14: a bad row is dropped and counted. It must never move the paging cursor past the end,
    or the rest of the range vanishes silently and the hub reports those minutes as empty."""
    start = DAY0 - 3000 * 60
    rows = [kline(start + 60 * k) for k in range(3000)]
    wild = kline(start)
    wild[0] = WILD_MS
    served = []

    def route(request):
        p = request.url.params
        lo, hi, limit = int(p["startTime"]), int(p["endTime"]), int(p["limit"])
        page = [r for r in rows if lo <= r[0] <= hi][:limit]
        if not served:
            page[where] = wild
        served.append(1)
        return httpx.Response(200, json=page)

    src, bars = call(Rest({"/fapi/v1/klines": route}), lambda s: s.candles("BTC", "1m", start, DAY0))
    lost = {where} if where != 1499 else set()                   # the last row is asked for again next page
    assert [b.t for b in bars] == [start + 60 * k for k in range(3000) if k not in lost]
    assert src.dropped == {"candles": 1}


def test_a_server_that_answers_past_the_range_end_still_finishes():
    """A server that ignores endTime and fills pages with later rows has covered the range: done, no error."""
    start, end = DAY0 - 4000 * 60, DAY0 - 2000 * 60
    rows = [kline(start + 60 * k) for k in range(4000)]

    def route(request):
        p = request.url.params
        lo, limit = int(p["startTime"]), int(p["limit"])
        return httpx.Response(200, json=[r for r in rows if r[0] >= lo][:limit])

    src, bars = call(Rest({"/fapi/v1/klines": route}), lambda s: s.candles("BTC", "1m", start, end))
    assert [b.t for b in bars] == [start + 60 * k for k in range(2000)] and src.dropped == {}


def test_malformed_klines_are_dropped_and_counted():
    t = T1155
    good = kline(t)
    bad_rows = [
        "not a row", [t * 1000, "1"], {"open": 1},
        [t * 1000, "abc"] + good[2:], [t * 1000, "-1", "101", "99", "100", "10"] + good[6:],
        [t * 1000, "NaN"] + good[2:], [t * 1000, "100", "Infinity"] + good[3:],
        kline(t, h=98.0), kline(t, v=-1.0), [t * 1000 + 7] + good[1:],
        [t * 1000] + good[1:6] + [t * 1000 + 299_999] + good[7:],             # a 5m row in a 1m answer
        [1000] + good[1:6] + [60_999] + good[7:], [True] + good[1:],
    ]
    rows = bad_rows + [kline(t + 60), kline(t + 120)]
    rest = Rest({"/fapi/v1/klines": rows})
    src, bars = call(rest, lambda s: s.candles("BTC", "1m", t, t + 180))
    assert [b.t for b in bars] == [t + 60, t + 120]
    assert src.dropped == {"candles": len(bad_rows)}


def test_flow_fields_we_cannot_trust_are_unknown_not_fatal():
    t = T1155 - 600
    unreadable = kline(t + 300)
    unreadable[9] = "x"
    rows = [kline(t, buy=11.0), kline(t + 60, n=-1), kline(t + 120, n="12"), kline(t + 180, n=None),
            kline(t + 240)[:8], unreadable, kline(t + 360, n=2.5)]
    rest = Rest({"/fapi/v1/klines": rows})
    src, bars = call(rest, lambda s: s.candles("BTC", "1m", t, t + 420))
    assert [(b.buy_v, b.n) for b in bars] == [(None, 7), (4.0, None), (4.0, 12), (4.0, None), (None, None),
                                              (None, 7), (4.0, None)]
    assert src.dropped == {}


@pytest.mark.parametrize("tf", ["1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w", "1M"])
def test_native_intervals_are_passed_through(tf):
    rest = Rest({"/fapi/v1/klines": []})
    call(rest, lambda s: s.candles("SOL", tf, DAY0 - 86400 * 40, DAY0))
    assert rest.calls("/fapi/v1/klines")[0]["interval"] == tf
    assert rest.calls("/fapi/v1/klines")[0]["symbol"] == "SOLUSDT"


@pytest.mark.parametrize("tf", ["10m", "3m", "2h", "1W", "1D", "", None, 60])
def test_other_intervals_raise_value_error_without_a_request(tf):
    rest = Rest({"/fapi/v1/klines": []})
    with pytest.raises(ValueError):
        call(rest, lambda s: s.candles("BTC", tf, DAY0 - 3600, DAY0))
    assert rest.requests == []


def test_weekly_bars_open_on_monday():
    mondays = [1795392000, 1795996800, 1796601600]                          # Nov 23, Nov 30, Dec 7 2026
    rows = [kline(m, tf_s=604800) for m in mondays] + [kline(1797206400, tf_s=604800)]   # Dec 14
    rows += [kline(DAY0, tf_s=604800)]                                       # a Friday: not a week open
    rest = Rest({"/fapi/v1/klines": rows})
    src, bars = call(rest, lambda s: s.candles("BTC", "1w", mondays[0], DAY0 + 86400))
    assert [b.t for b in bars] == mondays          # the week of Dec 14 closes Dec 21: forming at NOW
    assert src.dropped == {"candles": 1}


def test_monthly_bars_follow_calendar_months():
    oct1, nov1, dec1, jan1 = 1790812800, 1793491200, 1796083200, 1798761600

    def month(open_s, next_s):
        row = kline(open_s)
        row[6] = next_s * 1000 - 1
        return row

    rows = [month(oct1, nov1), month(nov1, dec1), month(dec1, jan1), month(oct1 + 86400, nov1 + 86400)]
    rest = Rest({"/fapi/v1/klines": rows})
    src, bars = call(rest, lambda s: s.candles("BTC", "1M", oct1, jan1))
    assert [b.t for b in bars] == [oct1, nov1]                                # December is still forming
    assert src.dropped == {"candles": 1}                                     # Oct 2 is no month open
    feb1, mar1 = 1769904000, 1772323200
    rest = Rest({"/fapi/v1/klines": [month(feb1, mar1)]})
    _, bars = call(rest, lambda s: s.candles("BTC", "1M", feb1, mar1))
    assert [b.t for b in bars] == [feb1]                                     # a 28-day month


def test_month_with_wrong_close_time_is_dropped():
    nov1, dec1 = 1793491200, 1796083200
    row = kline(nov1)
    row[6] = (nov1 + 30 * 86400 + 86400) * 1000 - 1                         # a 31-day November
    rest = Rest({"/fapi/v1/klines": [row]})
    src, bars = call(rest, lambda s: s.candles("BTC", "1M", nov1, dec1))
    assert bars == [] and src.dropped == {"candles": 1}


@pytest.mark.parametrize("symbol", ["btc", "BTCUSDT", "DOGE", "", None])
def test_candles_unknown_symbol_raises(symbol):
    rest = Rest({"/fapi/v1/klines": []})
    with pytest.raises(ValueError):
        call(rest, lambda s: s.candles(symbol, "1m", DAY0 - 3600, DAY0))
    assert rest.requests == []


@pytest.mark.parametrize("start, end", [(math.nan, DAY0), (DAY0 - 60, math.inf), ("0", DAY0), (None, DAY0),
                                        (10 ** 400, DAY0), (DAY0 - 60, 10 ** 400)], ids=lambda v: repr(v)[:12])
def test_candles_bad_range_raises(start, end):
    with pytest.raises(ValueError):
        call(Rest(), lambda s: s.candles("BTC", "1m", start, end))
    with pytest.raises(ValueError):
        call(Rest(), lambda s: s.funding_history("BTC", start, end))


@pytest.mark.parametrize("start, end", [(DAY0, DAY0), (DAY0, DAY0 - 60), (NOW + 60, NOW + 600),
                                        (DAY0 + 0.0005, DAY0 + 0.0009)])     # inside one millisecond
def test_empty_range_makes_no_request(start, end):
    rest = Rest({"/fapi/v1/klines": []})
    _, bars = call(rest, lambda s: s.candles("BTC", "1m", start, end))
    assert bars == [] and rest.requests == []


def test_candles_answer_that_is_not_a_list_is_a_feed_error():
    rest = Rest({"/fapi/v1/klines": {"code": -1121, "msg": "Invalid symbol."}})
    _, err = fails(rest, lambda s: s.candles("BTC", "1m", DAY0 - 3600, DAY0))
    assert type(err) is FeedError


# ---------------------------------------------------------------- ctx

def test_ctx_fixture_fills_market_ctx():
    rest = ctx_rest()
    src, out = call(rest, lambda s: s.ctx(["BTC", "ETH", "SOL"]))
    assert list(out) == ["BTC", "ETH", "SOL"]
    btc = out["BTC"]
    assert btc == MarketCtx("BTC", 1797595229.0, "binance", mark=97050.12, index=97031.55813953, mid=None,
                            funding_rate=0.0001, funding_interval_h=8.0, open_interest=81234.567,
                            day_volume_usd=None)
    assert out["ETH"].funding_rate == -0.000025 and out["ETH"].funding_interval_h == 8.0
    assert out["SOL"].funding_interval_h == 4.0                             # listed in fundingInfo
    assert out["SOL"].funding_8h == pytest.approx(0.0001) and btc.funding_8h == pytest.approx(0.0001)
    assert out["SOL"].open_interest == 9876543.2
    assert [p["symbol"] for p in rest.calls("/fapi/v1/premiumIndex")] == ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
    assert [p["symbol"] for p in rest.calls("/fapi/v1/openInterest")] == ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
    assert len(rest.calls("/fapi/v1/fundingInfo")) == 1 and src.dropped == {}


def test_symbol_absent_from_funding_info_has_the_default_8h_interval():
    rest = ctx_rest(info=[{"symbol": "DOGEUSDT", "fundingIntervalHours": 4}])
    _, out = call(rest, lambda s: s.ctx(["BTC", "SOL"]))
    assert out["BTC"].funding_interval_h == 8.0 and out["SOL"].funding_interval_h == 8.0
    rest = ctx_rest(info=[])
    _, out = call(rest, lambda s: s.ctx(["ETH"]))
    assert out["ETH"].funding_interval_h == 8.0


def test_malformed_funding_info_row_makes_that_interval_unknown():
    rest = ctx_rest(info=[{"symbol": "SOLUSDT", "fundingIntervalHours": "NaN"},
                          {"symbol": "BTCUSDT", "fundingIntervalHours": 48}, "junk",
                          {"symbol": ["ETHUSDT"], "fundingIntervalHours": 4}])
    src, out = call(rest, lambda s: s.ctx(["BTC", "ETH", "SOL"]))
    assert out["SOL"].funding_interval_h is None and out["SOL"].funding_8h is None
    assert out["BTC"].funding_interval_h is None and out["ETH"].funding_interval_h == 8.0
    assert src.dropped == {"ctx": 2}


def test_funding_info_is_cached_for_an_hour():
    clock = Clock()
    rest = ctx_rest()

    async def steps(src):
        await src.ctx(["SOL"])
        clock.now = NOW + 3599
        await src.ctx(["SOL"])
        first = len(rest.calls("/fapi/v1/fundingInfo"))
        clock.now = NOW + 3600
        out = await src.ctx(["SOL"])
        return first, out

    _, (first, out) = call(rest, steps, clock=clock)
    assert first == 1 and len(rest.calls("/fapi/v1/fundingInfo")) == 2
    assert out["SOL"].funding_interval_h == 4.0


def test_funding_info_failure_means_unknown_interval_and_a_retry_after_a_minute():
    clock = Clock()
    rest = ctx_rest(info=lambda request: httpx.Response(503, text="busy"))

    async def steps(src):
        out = await src.ctx(["BTC"])
        clock.now = NOW + 59
        await src.ctx(["BTC"])
        before = len(rest.calls("/fapi/v1/fundingInfo"))
        clock.now = NOW + 60
        await src.ctx(["BTC"])
        return out, before

    _, (out, before) = call(rest, steps, clock=clock)
    assert out["BTC"].mark == 97050.12 and out["BTC"].funding_rate == 0.0001
    assert out["BTC"].funding_interval_h is None and out["BTC"].funding_8h is None   # unknown, not 8
    assert before == 1 and len(rest.calls("/fapi/v1/fundingInfo")) == 2


def test_funding_info_failure_keeps_the_last_good_answer():
    clock = Clock()
    state = {"ok": True}

    def info(request):
        if state["ok"]:
            return httpx.Response(200, json=load("funding_info"))
        return httpx.Response(429, json={"code": -1003})

    rest = ctx_rest(info=info)

    async def steps(src):
        await src.ctx(["SOL"])
        state["ok"] = False
        clock.now = NOW + 7200
        return await src.ctx(["SOL"])

    _, out = call(rest, steps, clock=clock)
    assert out["SOL"].funding_interval_h == 4.0 and len(rest.calls("/fapi/v1/fundingInfo")) == 2


def test_next_funding_time_that_disagrees_with_the_cache_forces_a_refresh():
    clock = Clock()
    table = {"SOLUSDT": premium("SOLUSDT", 1797609600, NOW - 1)}            # next 16:00: fits 8 h
    infos = [[], [{"symbol": "SOLUSDT", "fundingIntervalHours": 1}]]

    def info(request):
        return httpx.Response(200, json=infos[min(len(rest.calls("/fapi/v1/fundingInfo")) - 1, 1)])

    rest = ctx_rest(premium=answers(table), info=info)

    async def steps(src):
        first = await src.ctx(["SOL"])
        clock.now = NOW + 600
        table["SOLUSDT"] = premium("SOLUSDT", 1797598800, NOW + 599)         # next 13:00: not 8 h
        return first, await src.ctx(["SOL"])

    _, (first, second) = call(rest, steps, clock=clock)
    assert first["SOL"].funding_interval_h == 8.0
    assert second["SOL"].funding_interval_h == 1.0 and len(rest.calls("/fapi/v1/fundingInfo")) == 2


def test_a_contradiction_between_funding_info_and_next_funding_time_is_unknown():
    clock = Clock()
    table = {"SOLUSDT": premium("SOLUSDT", 1797609600, NOW - 1)}
    rest = ctx_rest(premium=answers(table), info=[])

    async def steps(src):
        await src.ctx(["SOL"])
        clock.now = NOW + 600
        table["SOLUSDT"] = premium("SOLUSDT", 1797598800, NOW + 599)
        out = await src.ctx(["SOL"])
        clock.now = NOW + 630
        again = await src.ctx(["SOL"])                                      # refreshes at most once a minute
        return out, again

    _, (out, again) = call(rest, steps, clock=clock)
    assert out["SOL"].funding_interval_h is None and again["SOL"].funding_interval_h is None
    assert out["SOL"].mark == 212.36 and len(rest.calls("/fapi/v1/fundingInfo")) == 2


def test_next_funding_time_just_after_a_settlement_still_fits():
    table = {"BTCUSDT": premium("BTCUSDT", 1797580800, 1797580800 + 0.5)}    # next not yet rolled past 08:00
    rest = ctx_rest(premium=answers(table))
    _, out = call(rest, lambda s: s.ctx(["BTC"]), clock=Clock(1797580801.0))
    assert out["BTC"].funding_interval_h == 8.0 and len(rest.calls("/fapi/v1/fundingInfo")) == 1


def test_malformed_premium_rows_are_dropped_and_counted():
    table = {"BTCUSDT": premium("ETHUSDT", 1797609600, NOW - 1),
             "ETHUSDT": premium("ETHUSDT", 1797609600, NOW - 1, mark="NaN"),
             "SOLUSDT": premium("SOLUSDT", 1797609600, 1000)}
    rest = ctx_rest(premium=answers(table))
    src, out = call(rest, lambda s: s.ctx(["BTC", "ETH", "SOL"]))
    assert out == {} and src.dropped == {"ctx": 3}
    assert rest.calls("/fapi/v1/openInterest") == []


def test_bad_optional_premium_fields_become_unknown():
    row = premium("BTCUSDT", 1797609600, NOW - 1, rate="abc")
    row["indexPrice"] = "0"
    row["nextFundingTime"] = "soon"
    rest = ctx_rest(premium=answers({"BTCUSDT": row}))
    src, out = call(rest, lambda s: s.ctx(["BTC"]))
    btc = out["BTC"]
    assert btc.mark == 212.36 and btc.index is None and btc.funding_rate is None and btc.funding_8h is None
    assert btc.funding_interval_h == 8.0 and src.dropped == {}
    rest = ctx_rest(premium=answers({"BTCUSDT": premium("BTCUSDT", 1797609600, NOW - 1, rate="1.5")}))
    _, out = call(rest, lambda s: s.ctx(["BTC"]))
    assert out["BTC"].funding_rate is None                                  # 150% per interval is not a rate


@pytest.mark.parametrize("oi", [
    {"openInterest": "-5", "symbol": "BTCUSDT", "time": 1797595229500},
    {"openInterest": "0", "symbol": "BTCUSDT", "time": 1797595229500},
    {"openInterest": "81234.5", "symbol": "ETHUSDT", "time": 1797595229500},
    {"openInterest": "81234.5", "symbol": "BTCUSDT", "time": 5},
    ["81234.5"],
])
def test_malformed_open_interest_is_unknown_and_counted(oi):
    rest = ctx_rest(oi=answers({"BTCUSDT": oi}))
    src, out = call(rest, lambda s: s.ctx(["BTC"]))
    assert out["BTC"].open_interest is None and out["BTC"].mark == 97050.12
    assert src.dropped == {"ctx": 1}


def test_premium_index_list_answer_is_searched_for_the_symbol():
    rest = ctx_rest(premium=load("premium_index"))                          # the all-symbols shape
    _, out = call(rest, lambda s: s.ctx(["ETH"]))
    assert out["ETH"].mark == 3605.42


def test_ctx_symbols():
    rest = ctx_rest()
    _, out = call(rest, lambda s: s.ctx([]))
    assert out == {} and rest.requests == []
    _, out = call(rest, lambda s: s.ctx("SOL"))                             # one symbol given as a str
    assert list(out) == ["SOL"]
    _, out = call(rest, lambda s: s.ctx(["SOL", "BTC", "SOL"]))
    assert list(out) == ["BTC", "SOL"]
    with pytest.raises(ValueError):
        call(rest, lambda s: s.ctx(["BTC", "DOGE"]))


@pytest.mark.parametrize("symbols", [None, 5, [None], [["BTC"]]])
def test_ctx_symbols_that_are_not_a_list_of_names_raise(symbols):
    rest = ctx_rest()
    with pytest.raises(ValueError):
        call(rest, lambda s: s.ctx(symbols))
    assert rest.requests == []


# ---------------------------------------------------------------- book

def test_book_fixture():
    rest = Rest({"/fapi/v1/depth": load("depth")})
    src, book = call(rest, lambda s: s.book("BTC"))
    assert isinstance(book, BookSnapshot)
    assert (book.symbol, book.ts, book.source) == ("BTC", 1797595229.123, "binance")
    assert book.bids[0] == (97049.90, 1.204) and book.bids[-1] == (97048.70, 5.5) and len(book.bids) == 5
    assert book.asks[0] == (97050.00, 0.812) and len(book.asks) == 5
    assert book.mid == pytest.approx(97049.95) and book.spread_frac == pytest.approx(0.1 / 97049.95)
    assert rest.calls("/fapi/v1/depth") == [{"symbol": "BTCUSDT", "limit": "1000"}]
    assert src.dropped == {}


def test_book_depth_limit_option_and_truncation():
    deep = {"E": 1797595229123, "T": 1797595229117,
            "bids": [[str(100 - k / 100), "1"] for k in range(30)],
            "asks": [[str(101 + k / 100), "1"] for k in range(30)]}
    rest = Rest({"/fapi/v1/depth": deep})
    src, book = call(rest, lambda s: s.book("ETH"), depth_limit=20)
    assert rest.calls("/fapi/v1/depth") == [{"symbol": "ETHUSDT", "limit": "20"}]
    assert len(book.bids) == 20 and len(book.asks) == 20 and src.dropped == {}


def test_bad_book_levels_are_dropped_and_counted():
    data = load("depth")
    data["bids"] = [["97049.90", "1.0"], ["NaN", "1"], ["97049.95", "1"], ["97049.80", "0"], ["97049.70"],
                    "junk", ["97049.60", "2"], ["97049.60", "3"]]
    src, book = call(Rest({"/fapi/v1/depth": data}), lambda s: s.book("BTC"))
    assert book.bids == [(97049.90, 1.0), (97049.60, 2.0)]
    assert src.dropped == {"book": 6}


@pytest.mark.parametrize("bid", ["97050.50", "97050.00"])
def test_crossed_or_locked_book_is_a_feed_error(bid):
    data = load("depth")
    data["bids"][0] = [bid, "1"]
    _, err = fails(Rest({"/fapi/v1/depth": data}), lambda s: s.book("BTC"))
    assert type(err) is FeedError


@pytest.mark.parametrize("answer", [[], {"bids": "x", "asks": []}, {"bids": [], "E": 1797595229123}])
def test_book_answer_with_the_wrong_shape_is_a_feed_error(answer):
    _, err = fails(Rest({"/fapi/v1/depth": answer}), lambda s: s.book("BTC"))
    assert type(err) is FeedError


def test_book_time_falls_back_to_transaction_time():
    data = load("depth")
    data["E"] = 0
    _, book = call(Rest({"/fapi/v1/depth": data}), lambda s: s.book("BTC"))
    assert book.ts == 1797595229.117
    data["T"] = (NOW + 3600) * 1000
    _, err = fails(Rest({"/fapi/v1/depth": data}), lambda s: s.book("BTC"))
    assert type(err) is FeedError


def test_book_with_one_empty_side_is_allowed():
    data = load("depth")
    data["asks"] = []
    _, book = call(Rest({"/fapi/v1/depth": data}), lambda s: s.book("SOL"))
    assert book.asks == [] and book.mid is None and len(book.bids) == 5


def test_book_unknown_symbol_raises():
    with pytest.raises(ValueError):
        call(Rest(), lambda s: s.book("DOGE"))


# ---------------------------------------------------------------- funding history

def test_funding_history_fixture():
    start, end = 1797408000, 1797595200                                     # Dec 16 08:00 .. Dec 18 12:00
    rest = Rest({"/fapi/v1/fundingRate": funding_server(load("funding_rate"))})
    src, out = call(rest, lambda s: s.funding_history("BTC", start, end))
    assert [round(ts) for ts, _, _ in out] == [start + 8 * HOUR * k for k in range(7)]
    assert out[0] == (1797408000.0, 0.00008512, 8.0)
    assert out[1] == (1797436800.003, 0.0001, 8.0)                          # a few ms late is still 8 h
    assert {h for _, _, h in out} == {8.0} and out[3][1] == -0.0000125
    assert rest.calls("/fapi/v1/fundingRate") == [{
        "symbol": "BTCUSDT", "startTime": str((start - 8 * HOUR - 60) * 1000), "endTime": str(end * 1000 - 1),
        "limit": "1000"}]
    assert rest.calls("/fapi/v1/fundingInfo") == [] and src.dropped == {}


def test_funding_history_end_is_exclusive_and_clamped():
    rows = [funding_row(DAY0 - 16 * HOUR), funding_row(DAY0 - 8 * HOUR), funding_row(DAY0),
            funding_row(DAY0 + 8 * HOUR)]
    rest = Rest({"/fapi/v1/fundingRate": funding_server(rows)})
    _, out = call(rest, lambda s: s.funding_history("BTC", DAY0 - 8 * HOUR, DAY0 + 8 * HOUR))
    assert [ts for ts, _, _ in out] == [DAY0 - 8 * HOUR, DAY0]
    sloppy = Rest({"/fapi/v1/fundingRate": rows})                           # ignores the range entirely
    _, out = call(sloppy, lambda s: s.funding_history("BTC", DAY0 - 8 * HOUR, DAY0 + 8 * HOUR))
    assert [ts for ts, _, _ in out] == [DAY0 - 8 * HOUR, DAY0]
    rest = Rest({"/fapi/v1/fundingRate": funding_server(rows)})
    call(rest, lambda s: s.funding_history("BTC", DAY0, NOW + 86400 * 30))
    assert rest.calls("/fapi/v1/fundingRate")[0]["endTime"] == str(int((NOW + 300) * 1000) - 1)


def test_funding_interval_change_is_read_from_the_spacing():
    times = [DAY0 - 16 * HOUR, DAY0 - 8 * HOUR, DAY0, DAY0 + 4 * HOUR, DAY0 + 8 * HOUR]
    rest = Rest({"/fapi/v1/fundingRate": funding_server([funding_row(t) for t in times])})
    _, out = call(rest, lambda s: s.funding_history("BTC", DAY0 - 8 * HOUR, NOW))
    assert [(ts, h) for ts, _, h in out] == [(DAY0 - 8 * HOUR, 8.0), (DAY0, 8.0), (DAY0 + 4 * HOUR, 4.0),
                                             (DAY0 + 8 * HOUR, 4.0)]


def test_first_row_without_a_neighbour_uses_funding_info():
    btc = Rest({"/fapi/v1/fundingRate": funding_server([funding_row(DAY0)]),
                "/fapi/v1/fundingInfo": load("funding_info")})
    _, out = call(btc, lambda s: s.funding_history("BTC", DAY0, NOW))
    assert out == [(float(DAY0), 0.0001, 8.0)]                              # absent from fundingInfo
    sol = Rest({"/fapi/v1/fundingRate": funding_server([funding_row(DAY0, symbol="SOLUSDT")]),
                "/fapi/v1/fundingInfo": load("funding_info")})
    _, out = call(sol, lambda s: s.funding_history("SOL", DAY0, NOW))
    assert out == [(float(DAY0), 0.0001, 4.0)]
    odd = Rest({"/fapi/v1/fundingRate": funding_server([funding_row(DAY0 - 3 * HOUR), funding_row(DAY0)]),
                "/fapi/v1/fundingInfo": load("funding_info")})
    _, out = call(odd, lambda s: s.funding_history("BTC", DAY0, NOW))
    assert out == [(float(DAY0), 0.0001, 8.0)]                              # 3 h is no Binance interval


def test_funding_row_with_no_known_interval_is_dropped_and_counted():
    rest = Rest({"/fapi/v1/fundingRate": funding_server([funding_row(DAY0)]),
                 "/fapi/v1/fundingInfo": lambda request: httpx.Response(500)})
    src, out = call(rest, lambda s: s.funding_history("BTC", DAY0, NOW))
    assert out == [] and src.dropped == {"funding": 1}


def test_funding_history_pages():
    start = DAY0 - 1500 * HOUR
    rows = [funding_row(start - HOUR + HOUR * k, symbol="ETHUSDT") for k in range(1501)]
    rest = Rest({"/fapi/v1/fundingRate": funding_server(rows)})
    _, out = call(rest, lambda s: s.funding_history("ETH", start, DAY0))
    assert len(out) == 1500 and {h for _, _, h in out} == {1.0}
    assert out[0][0] == start and out[-1][0] == DAY0 - HOUR
    sent = rest.calls("/fapi/v1/fundingRate")
    assert len(sent) == 2 and int(sent[1]["startTime"]) == rows[999]["fundingTime"] + 1


def test_one_funding_row_with_a_wild_time_never_cuts_the_history_short():
    start = DAY0 - 1500 * HOUR
    rows = [funding_row(start - HOUR + HOUR * k, symbol="ETHUSDT") for k in range(1501)]
    served = []

    def route(request):
        p = request.url.params
        lo, hi, limit = int(p["startTime"]), int(p["endTime"]), int(p["limit"])
        page = [r for r in rows if lo <= r["fundingTime"] <= hi][:limit]
        if not served:
            page[-1] = dict(page[-1], fundingTime=WILD_MS)        # the last row of a full page
        served.append(1)
        return httpx.Response(200, json=page)

    rest = Rest({"/fapi/v1/fundingRate": route, "/fapi/v1/fundingInfo": []})
    src, out = call(rest, lambda s: s.funding_history("ETH", start, DAY0))
    assert [ts for ts, _, _ in out] == [start + HOUR * k for k in range(1500)]
    assert {h for _, _, h in out} == {1.0} and src.dropped == {"funding": 1}


def sol_rows_with_04_00_replaced_by(bad):
    """SOL settling every 4 h (fundingInfo says so) from DAY0 - 12 h to DAY0 + 8 h, oldest first."""
    rows = [funding_row(DAY0 + HOUR * k, symbol="SOLUSDT") for k in (-12, -8, -4, 0, 4, 8)]
    rows[2] = bad
    return rows


UNUSABLE_04_00 = {
    "unreadable rate": funding_row(DAY0 - 4 * HOUR, rate="NaN", symbol="SOLUSDT"),
    "unreadable time": {"symbol": "SOLUSDT", "fundingRate": "0.0001", "fundingTime": "later"},
    "wild time": {"symbol": "SOLUSDT", "fundingRate": "0.0001", "fundingTime": WILD_MS},
    "another market": funding_row(DAY0 - 4 * HOUR, symbol="BTCUSDT"),
    "not a row": "junk",
}


@pytest.mark.parametrize("bad", sorted(UNUSABLE_04_00))
def test_a_row_we_cannot_use_never_doubles_the_interval_of_the_next(bad):
    """With the 04:00 settlement unusable, 00:00 to 08:00 spans two 4 h settlements: the 08:00 rate must
    not be reported as one 8 h rate (its funding_8h would come out at half the real cost)."""
    rest = Rest({"/fapi/v1/fundingRate": sol_rows_with_04_00_replaced_by(UNUSABLE_04_00[bad]),
                 "/fapi/v1/fundingInfo": load("funding_info")})
    src, out = call(rest, lambda s: s.funding_history("SOL", DAY0 - 8 * HOUR, NOW))
    assert [(ts - DAY0, h) for ts, _, h in out] == [(-8 * HOUR, 4.0), (0, 4.0), (4 * HOUR, 4.0),
                                                    (8 * HOUR, 4.0)]
    assert src.dropped == {"funding": 1}


@pytest.mark.parametrize("bad", ["unreadable rate", "not a row"])
def test_with_no_interval_to_fall_back_on_the_row_after_an_unusable_one_is_dropped_not_guessed(bad):
    rest = Rest({"/fapi/v1/fundingRate": sol_rows_with_04_00_replaced_by(UNUSABLE_04_00[bad]),
                 "/fapi/v1/fundingInfo": lambda request: httpx.Response(500)})
    src, out = call(rest, lambda s: s.funding_history("SOL", DAY0 - 8 * HOUR, NOW))
    assert [(ts - DAY0, h) for ts, _, h in out] == [(-8 * HOUR, 4.0), (4 * HOUR, 4.0), (8 * HOUR, 4.0)]
    assert src.dropped == {"funding": 2}


def test_an_unusable_last_row_of_a_page_never_doubles_the_interval_of_the_next_page_first_row():
    start = DAY0 - 1500 * HOUR
    rows = [funding_row(start - HOUR + HOUR * k, symbol="ETHUSDT") for k in range(1501)]
    rows[999] = dict(rows[999], fundingRate="NaN")                 # the last row of the first full page
    rest = Rest({"/fapi/v1/fundingRate": funding_server(rows),
                 "/fapi/v1/fundingInfo": [{"symbol": "ETHUSDT", "fundingIntervalHours": 1}]})
    src, out = call(rest, lambda s: s.funding_history("ETH", start, DAY0))
    assert [ts for ts, _, _ in out] == [start + HOUR * k for k in range(1500) if k != 998]
    assert {h for _, _, h in out} == {1.0} and src.dropped == {"funding": 1}
    assert len(rest.calls("/fapi/v1/fundingRate")) == 2


def test_malformed_funding_rows_are_dropped_and_counted():
    rows = [funding_row(DAY0 - 16 * HOUR), funding_row(DAY0 - 8 * HOUR, rate="abc"),
            funding_row(DAY0 - 4 * HOUR, rate="2"), funding_row(DAY0 - 2 * HOUR, symbol="ETHUSDT"),
            {"symbol": "BTCUSDT", "fundingRate": "0.0001", "fundingTime": "later"}, "junk",
            funding_row(DAY0)]
    rest = Rest({"/fapi/v1/fundingRate": rows, "/fapi/v1/fundingInfo": []})
    src, out = call(rest, lambda s: s.funding_history("BTC", DAY0 - 20 * HOUR, NOW))
    assert [ts for ts, _, _ in out] == [DAY0 - 16 * HOUR, DAY0]
    assert out[1][2] == 8.0                       # a 16 h gap full of unusable rows: fundingInfo's (default) 8 h
    assert src.dropped == {"funding": 5}


def test_funding_history_input_checks():
    with pytest.raises(ValueError):
        call(Rest(), lambda s: s.funding_history("XRP", DAY0, NOW))
    with pytest.raises(ValueError):
        call(Rest(), lambda s: s.funding_history("BTC", math.nan, NOW))
    rest = Rest({"/fapi/v1/fundingRate": []})
    _, out = call(rest, lambda s: s.funding_history("BTC", NOW, NOW - 60))
    assert out == [] and rest.requests == []


def test_funding_answer_that_is_not_a_list_is_a_feed_error():
    _, err = fails(Rest({"/fapi/v1/fundingRate": {"code": -1}}), lambda s: s.funding_history("BTC", DAY0, NOW))
    assert type(err) is FeedError


# ---------------------------------------------------------------- HTTP errors, every REST call

REST_CALLS = {
    "candles": lambda s: s.candles("BTC", "1m", NOW - 3600, NOW),
    "ctx": lambda s: s.ctx(["BTC"]),
    "book": lambda s: s.book("BTC"),
    "funding": lambda s: s.funding_history("BTC", NOW - 86400, NOW),
}


@pytest.mark.parametrize("kind", sorted(REST_CALLS))
def test_http_451_means_blocked(kind):
    rest = Rest(default=lambda request: httpx.Response(451, text="Unavailable For Legal Reasons"))
    _, err = fails(rest, REST_CALLS[kind])
    assert isinstance(err, Blocked) and "451" in str(err)


WAF_BODIES = {
    "cloudfront": "Request blocked. Generated by cloudfront",
    "empty": "",
    "forbidden": "Forbidden",
}
GEO_403_BODIES = {
    "geo-words": '{"code":0,"msg":"Service unavailable from a restricted location (your country or region)."}',
    "cloudfront-geo": "The Amazon CloudFront distribution is configured to block access from your country.",
    # the body Binance sent with its HTTP 451 in December 2026, should it ever come with a 403
    "binance-text": json.dumps(json.loads((FIXTURES / "perps_live_binance_451.json").read_text(encoding="utf-8"))),
}


@pytest.mark.parametrize("kind", sorted(REST_CALLS))
@pytest.mark.parametrize("body", sorted(WAF_BODIES))
def test_http_403_without_a_region_is_the_waf_limit(kind, body):
    """Binance documents HTTP 403 as its WAF limit, so a 403 is a rate limit (with a 2 minute wait when no
    Retry-After came) unless its body names a restricted region."""
    rest = Rest(default=lambda request: httpx.Response(403, text=WAF_BODIES[body]))
    _, err = fails(rest, REST_CALLS[kind])
    assert type(err) is RateLimited
    assert str(err) == "binance: rate limited by Binance's WAF (HTTP 403)"
    assert err.retry_after == WAF_BACKOFF_S == 120.0


@pytest.mark.parametrize("kind", sorted(REST_CALLS))
@pytest.mark.parametrize("body", sorted(GEO_403_BODIES))
def test_http_403_naming_a_restricted_region_means_blocked(kind, body):
    """A 403 whose body names a restricted location, country or region (a CloudFront geo-block page) says
    Binance is unavailable from here: Blocked, so the hub turns Binance off for the run."""
    rest = Rest(default=lambda request: httpx.Response(403, text=GEO_403_BODIES[body]))
    _, err = fails(rest, REST_CALLS[kind])
    assert type(err) is Blocked and str(err) == "binance: blocked in this region (HTTP 403)"


class Refusal403(httpx.AsyncByteStream):
    """A 403 body of `chunks` x 4 KiB of filler and then `tail`, counting the bytes the client pulled."""

    def __init__(self, chunks, tail):
        self.chunks, self.tail, self.pulled = chunks, tail, 0

    async def __aiter__(self):
        for _ in range(self.chunks):
            self.pulled += 4096
            yield b"x" * 4096
        self.pulled += len(self.tail)
        yield self.tail


@pytest.mark.parametrize("kind", sorted(REST_CALLS))
def test_only_the_start_of_a_403_body_is_read(kind):
    """The region words must come in the first REFUSAL_BODY bytes: a 40 MiB body is never read whole, and
    words after the start do not make a WAF 403 a block."""
    body = Refusal403(10_000, b" restricted location: your country ")
    _, err = fails(Rest(default=lambda request: httpx.Response(403, stream=body)), REST_CALLS[kind])
    assert type(err) is RateLimited and err.retry_after == WAF_BACKOFF_S
    assert body.pulled <= REFUSAL_BODY + 4096
    near = Refusal403(0, b"configured to block access from your country")
    _, err = fails(Rest(default=lambda request: httpx.Response(403, stream=near)), REST_CALLS[kind])
    assert type(err) is Blocked


def test_a_403_body_that_breaks_off_is_the_waf_limit():
    """A 403 whose body cannot be read (the connection drops) is judged without it: the WAF limit."""
    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self):
            raise httpx.ReadError("connection reset")
            yield b""                                   # pragma: no cover
    _, err = fails(Rest(default=lambda request: httpx.Response(403, stream=Broken())), REST_CALLS["ctx"])
    assert type(err) is RateLimited and str(err) == "binance: rate limited by Binance's WAF (HTTP 403)"


@pytest.mark.parametrize("kind", sorted(REST_CALLS))
@pytest.mark.parametrize("header, wait", [("300", 300.0), (" 45 ", 45.0), ("0", 0.0), ("86400", 3600.0),
                                          ("soon", 120.0), ("-5", 120.0), ("nan", 120.0), ("", 120.0)])
def test_a_waf_403_honours_the_retry_after_it_sent(kind, header, wait):
    rest = Rest(default=lambda request: httpx.Response(403, headers={"Retry-After": header}))
    _, err = fails(rest, REST_CALLS[kind])
    assert type(err) is RateLimited and err.retry_after == wait


def http_date(ts: float) -> str:
    return format_datetime(datetime.fromtimestamp(ts, timezone.utc), usegmt=True)


@pytest.mark.parametrize("kind", sorted(REST_CALLS))
def test_an_http_date_retry_after_is_measured_against_the_answers_date(kind):
    rest = Rest(default=lambda request: httpx.Response(
        429, headers={"Retry-After": http_date(NOW + 90), "Date": http_date(NOW)}))
    _, err = fails(rest, REST_CALLS[kind])
    assert type(err) is RateLimited and err.retry_after == 90.0


WAF_DATED = {
    "dated": ({"Retry-After": http_date(NOW + 300), "Date": http_date(NOW)}, 300.0),
    "capped": ({"Retry-After": http_date(NOW + 86400), "Date": http_date(NOW)}, 3600.0),
    "in-the-past": ({"Retry-After": http_date(NOW - 60), "Date": http_date(NOW)}, WAF_BACKOFF_S),
    "no-date": ({"Retry-After": http_date(NOW + 300)}, WAF_BACKOFF_S),
}


@pytest.mark.parametrize("kind", sorted(REST_CALLS))
@pytest.mark.parametrize("case", sorted(WAF_DATED))
def test_a_waf_403_reads_an_http_date_retry_after_like_a_429_does(kind, case):
    """Retry-After may be an HTTP date (RFC 9110). On the WAF's 403 it is measured against the answer's
    own Date header, as on a 429; without a Date to measure from, the WAF's two minutes apply."""
    headers, wait = WAF_DATED[case]
    rest = Rest(default=lambda request: httpx.Response(403, headers=headers))
    _, err = fails(rest, REST_CALLS[kind])
    assert type(err) is RateLimited and err.retry_after == wait
    for method in ("stream_trades", "stream_liquidations"):
        _, _, _, err = run_stream([], method=method, error=Handshake(403, headers=dict(headers)))
        assert type(err) is RateLimited and err.retry_after == wait
        assert str(err) == "binance: rate limited by Binance's WAF (HTTP 403)"


class Untouchable(httpx.AsyncByteStream):
    """An error body that must not be read: a refusal is judged by its status alone (only a 403's first
    REFUSAL_BODY bytes are read, to tell a geo-block page from the WAF limit; tested above)."""

    async def __aiter__(self):
        raise AssertionError("the error body was read")
        yield b""                                       # pragma: no cover


@pytest.mark.parametrize("status, expected", [(418, RateLimited), (429, RateLimited),
                                              (451, Blocked), (404, FeedError), (503, FeedError)])
def test_an_error_body_is_never_read(status, expected):
    rest = Rest(default=lambda request: httpx.Response(status, stream=Untouchable()))
    _, err = fails(rest, REST_CALLS["candles"])
    assert type(err) is expected and str(err).startswith("binance")


@pytest.mark.parametrize("kind", sorted(REST_CALLS))
@pytest.mark.parametrize("status, wait", [(429, "7"), (418, "120")])
def test_http_429_and_418_mean_rate_limited_with_retry_after(kind, status, wait):
    rest = Rest(default=lambda request: httpx.Response(status, headers={"Retry-After": wait},
                                                       json={"code": -1003, "msg": "Too many requests"}))
    _, err = fails(rest, REST_CALLS[kind])
    assert isinstance(err, RateLimited) and err.retry_after == float(wait)


def _refused(request):
    raise httpx.ConnectError("connection refused", request=request)


FAILURES = {
    "http_500": lambda request: httpx.Response(500, text="internal error"),
    "transport": _refused,
    "not_json": lambda request: httpx.Response(200, text="<html>maintenance</html>"),
    "wrong_shape": lambda request: httpx.Response(200, json=7),
    "too_deep": lambda request: httpx.Response(200, text="[" * 100_000),
}


@pytest.mark.parametrize("kind", sorted(REST_CALLS))
@pytest.mark.parametrize("failure", sorted(FAILURES))
def test_other_failures_are_plain_feed_errors(kind, failure):
    _, err = fails(Rest(default=FAILURES[failure]), REST_CALLS[kind])
    assert type(err) is FeedError and str(err).startswith("binance")


CHUNK = 65_536


class Hose(httpx.AsyncByteStream):
    """A response body far larger than any real answer (64 MiB), counting the bytes the client pulled."""

    def __init__(self, chunks=1024):
        self.chunks, self.pulled = chunks, 0

    async def __aiter__(self):
        yield b"["
        for _ in range(self.chunks):
            self.pulled += CHUNK
            yield b"1," * (CHUNK // 2)
        yield b"1]"


@pytest.mark.parametrize("status, expected", [(200, FeedError), (451, Blocked), (500, FeedError)])
def test_an_oversized_answer_is_refused_without_reading_it_all(status, expected):
    """Rule 8, small machine: the size cap must bound memory, so a body is read only up to the cap."""
    hose = Hose()
    rest = Rest({"/fapi/v1/depth": lambda request: httpx.Response(status, stream=hose)})
    _, err = fails(rest, lambda s: s.book("BTC"))
    assert type(err) is expected and str(err).startswith("binance")
    assert hose.pulled <= MAX_BODY + CHUNK
    if status == 200:
        assert "too large" in str(err)


# ---------------------------------------------------------------- region check before a stream

LIVE_451 = json.loads((FIXTURES / "perps_live_binance_451.json").read_text(encoding="utf-8"))


def _ping_refused(request):
    raise httpx.ConnectError("connection refused", request=request)


PING_ANSWERS = {
    "ok": lambda request: httpx.Response(200, json={}),
    "not-found": None,                                                  # Rest's 404
    "http-500": lambda request: httpx.Response(500, text="internal error"),
    "waf-403": lambda request: httpx.Response(403, text="Request blocked. Generated by cloudfront"),
    "rate-limited": lambda request: httpx.Response(429, headers={"Retry-After": "7"}),
    "transport": _ping_refused,
}


@pytest.mark.parametrize("method", ["stream_trades", "stream_liquidations"])
@pytest.mark.parametrize("status", [451, 403])
def test_a_stream_from_a_restricted_region_is_blocked_before_it_connects(method, status):
    """Seen live in December 2026: from a restricted region the websocket accepts the connection, answers
    the subscription and then sends nothing, while REST answers HTTP 451 with the body saved in
    perps_live_binance_451.json. So each stream pings REST once first: a 451, or a 403 naming a restricted
    location, raises Blocked and no websocket is opened (the hub then turns Binance off for the run)."""
    rest = Rest({"/fapi/v1/ping": lambda request: httpx.Response(status, json=LIVE_451)})
    _, conn, got, err = run_stream([], method=method, rest=rest)
    assert type(err) is Blocked and str(err) == f"binance: blocked in this region (HTTP {status})"
    assert conn.urls == [] and got == []
    assert [(r.method, r.url.path, dict(r.url.params)) for r in rest.requests] == [("GET", "/fapi/v1/ping", {})]


@pytest.mark.parametrize("method", ["stream_trades", "stream_liquidations"])
@pytest.mark.parametrize("ping", sorted(PING_ANSWERS))
def test_a_ping_that_does_not_say_blocked_lets_the_stream_connect(method, ping):
    """Only a block stops the stream: a ping that times out, fails or is rate limited says nothing about
    the websocket, which may work while REST does not."""
    route = PING_ANSWERS[ping]
    rest = Rest({"/fapi/v1/ping": route} if route is not None else {})
    _, conn, got, err = run_stream([], method=method, rest=rest)
    assert len(conn.urls) == 1 and len(rest.requests) == 1
    assert type(err) is FeedError and "closed by the test" in str(err)


# ---------------------------------------------------------------- trade stream

def test_trade_stream_fixture_url_and_taker_side():
    script = [msg(m) for m in load("agg_trade")]
    src, conn, got, err = run_stream(script)
    assert conn.urls == ["wss://fstream.binance.com/stream?streams="
                         "btcusdt@aggTrade/ethusdt@aggTrade/solusdt@aggTrade"]
    assert got == [("BTC", Trade(1797595229.001, 97050.10, 0.015, "long", "binance")),    # m false: taker bought
                   ("ETH", Trade(1797595229.002, 3605.21, 1.25, "short", "binance")),     # m true: taker sold
                   ("SOL", Trade(1797595229.003, 212.345, 40.0, "long", "binance"))]
    assert conn.ws.sent == []                       # keepalive needs no client message
    assert type(err) is FeedError and "closed by the test" in str(err)
    assert conn.exited == 1 and src.dropped == {}


def test_trade_stream_url_lists_symbols_in_canonical_order_once():
    _, conn, _, _ = run_stream([], symbols=("SOL", "BTC", "SOL"))
    assert conn.urls == ["wss://fstream.binance.com/stream?streams=btcusdt@aggTrade/solusdt@aggTrade"]


def test_trade_stream_accepts_bytes_and_raw_events():
    script = [msg(agg()).encode("utf-8"), msg(agg("ETHUSDT", m=True)["data"])]
    _, _, got, _ = run_stream(script)
    assert [(s, t.side) for s, t in got] == [("BTC", "long"), ("ETH", "short")]


def test_bad_trade_messages_are_skipped_and_counted_and_the_stream_goes_on():
    bad = [
        "not json {", b"\xff\xfe\xfd", msg([1, 2, 3]), msg({"stream": "btcusdt@aggTrade"}),
        msg(agg(e="trade")), msg(agg("DOGEUSDT")), msg(agg(stream="ethusdt@aggTrade")),
        msg(agg(p="NaN")), msg(agg(q="0")), msg(agg(q="-1")), msg(agg(t=1000)),
        msg(agg(t=int((NOW + 301) * 1000))), msg(agg(m="true")),
        msg(agg(symbol=["BTCUSDT"], stream="btcusdt@aggTrade")),
        "[" * 100_000, " " * 300_000 + "{}",
    ]
    script = [msg(agg())] + bad + [msg(agg("ETHUSDT", m=True))]
    src, conn, got, err = run_stream(script)
    assert [(s, t.side) for s, t in got] == [("BTC", "long"), ("ETH", "short")]
    assert src.dropped == {"trades": len(bad)}
    assert type(err) is FeedError and conn.urls and len(conn.urls) == 1


def test_trade_stream_silence_is_a_feed_error():
    src, conn, got, err = run_stream([SILENT], silence_s=0.05)
    assert type(err) is FeedError and "no trade messages for 0.05 s" in str(err)
    assert conn.exited == 1 and got == []
    src, conn, got, err = run_stream([msg(agg()), msg(agg("SOLUSDT")), SILENT], silence_s=0.05)
    assert type(err) is FeedError and "0.05 s" in str(err) and len(got) == 2


@pytest.mark.parametrize("method", ["stream_trades", "stream_liquidations"])
@pytest.mark.parametrize("error, expected", [
    (Handshake(451), Blocked), (Handshake(429), RateLimited), (Handshake(418), RateLimited),
    (Handshake(403, b"blocked by CloudFront"), RateLimited),            # the WAF limit
    (Handshake(403, b"not available in your country or region"), Blocked),   # a geo-block page
    (Handshake(403), RateLimited), (LegacyHandshake(403), RateLimited), (LegacyHandshake(451), Blocked),
    (ProxyRefused(403), FeedError), (ProxyRefused(451), FeedError), (ProxyRefused(429), FeedError),
    (OSError("network is unreachable"), FeedError), (Handshake(502), FeedError),
])
def test_stream_handshake_errors(method, error, expected):
    _, conn, _, err = run_stream([], method=method, error=error)
    assert type(err) is expected and conn.entered == 0


@pytest.mark.parametrize("error, wait", [
    (Handshake(403), 120.0), (Handshake(403, headers={"Retry-After": "600"}), 600.0),
    (Handshake(403, headers={"retry-after": "90"}), 90.0), (Handshake(403, headers={"Retry-After": "86400"}), 3600.0),
    (Handshake(403, headers={"Retry-After": "soon"}), 120.0), (Handshake(403, headers=None), 120.0),
    (LegacyHandshake(403, {"Retry-After": "60"}), 60.0),
], ids=["none", "seconds", "lowercase", "capped", "unreadable", "no-headers", "legacy"])
def test_a_waf_403_handshake_waits_as_told_or_two_minutes(error, wait):
    for method in ("stream_trades", "stream_liquidations"):
        _, _, _, err = run_stream([], method=method, error=error)
        assert type(err) is RateLimited and err.retry_after == wait
        assert str(err) == "binance: rate limited by Binance's WAF (HTTP 403)"


def test_a_proxy_refusal_is_not_binances():
    """Our own HTTP proxy refusing the tunnel says nothing about Binance: no wait, no block."""
    _, _, _, err = run_stream([], error=ProxyRefused(403, b"blocked by CloudFront"))
    assert type(err) is FeedError and str(err) == "binance: proxy refused the connection (HTTP 403)"


def test_the_real_websockets_refusals():
    exceptions = pytest.importorskip("websockets.exceptions")
    http11 = pytest.importorskip("websockets.http11")
    datastructures = pytest.importorskip("websockets.datastructures")
    waf = http11.Response(403, "Forbidden", datastructures.Headers({"Retry-After": "300"}), b"blocked")
    _, _, _, err = run_stream([], error=exceptions.InvalidStatus(waf))
    assert type(err) is RateLimited and err.retry_after == 300.0
    geo = http11.Response(451, "Unavailable For Legal Reasons", datastructures.Headers(), b"restricted location")
    _, _, _, err = run_stream([], error=exceptions.InvalidStatus(geo))
    assert type(err) is Blocked
    if hasattr(exceptions, "InvalidProxyStatus"):
        proxy = http11.Response(403, "Forbidden", datastructures.Headers(), b"")
        _, _, _, err = run_stream([], error=exceptions.InvalidProxyStatus(proxy))
        assert type(err) is FeedError and "proxy refused the connection (HTTP 403)" in str(err)


class TwoValues(dict):
    """Like websockets' Headers when a header came twice: reading it raises."""

    def get(self, key, default=None):
        raise LookupError("Retry-After appears twice")


@pytest.mark.parametrize("headers, expected", [
    ({"Retry-After": "30"}, 30.0), ({"retry-after": "120"}, 120.0), ({"Retry-After": "86400"}, 3600.0),
    ({"Retry-After": "soon"}, None), ({"Retry-After": "-5"}, None), ({"Retry-After": "nan"}, None),
    ({}, None), (TwoValues(), None),
])
def test_a_rate_limited_handshake_passes_on_the_venues_retry_after(headers, expected):
    """The venue's own wait reaches the hub (base.ws_error reads the handshake's Retry-After)."""
    for method in ("stream_trades", "stream_liquidations"):
        _, _, _, err = run_stream([], method=method, error=Handshake(429, headers=headers))
        assert type(err) is RateLimited and err.retry_after == expected


def test_stream_recv_error_is_a_feed_error():
    _, conn, _, err = run_stream([msg(agg()), RuntimeError("socket broke")])
    assert type(err) is FeedError and "socket broke" in str(err) and conn.exited == 1


def test_a_failing_callback_is_not_disguised_as_a_feed_error():
    conn = FakeConnect([msg(agg())])

    class SinkBug(Exception):
        pass

    def on_trade(symbol, trade):
        raise SinkBug("bug in the sink")

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(Rest())) as http:
            src = BinanceSource(http, conn, Clock())
            with pytest.raises(SinkBug):
                await src.stream_trades(["BTC"], on_trade)
    run(go())
    assert conn.exited == 1


def test_cancelling_a_stream_closes_the_connection():
    conn = FakeConnect([SILENT])

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(Rest())) as http:
            src = BinanceSource(http, conn, Clock(), silence_s=30.0)
            task = asyncio.create_task(src.stream_trades(["BTC"], lambda symbol, trade: None))
            await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    run(go())
    assert conn.entered == 1 and conn.exited == 1


@pytest.mark.parametrize("method", ["stream_trades", "stream_liquidations"])
@pytest.mark.parametrize("symbols", [[], ["DOGE"], ["BTC", "btc"], None])
def test_stream_symbols_are_checked_before_connecting(method, symbols):
    conn = FakeConnect([])

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(Rest())) as http:
            src = BinanceSource(http, conn, Clock())
            with pytest.raises(ValueError):
                await getattr(src, method)(symbols, lambda *args: None)
    run(go())
    assert conn.urls == []


# ---------------------------------------------------------------- liquidation stream

def test_liquidation_stream_fixture_sides_and_url():
    script = [msg(m) for m in load("force_order")]
    src, conn, got, err = run_stream(script, method="stream_liquidations")
    assert conn.urls == ["wss://fstream.binance.com/ws/!forceOrder@arr"]
    assert got == [Liquidation("BTC", 1797595229.095, "binance", "long", 96950.50, 0.25),    # SELL: a long
                   Liquidation("ETH", 1797595229.195, "binance", "short", 3640.10, 3.0)]     # BUY: a short
    assert src.dropped == {}                         # DOGEUSDT is another market, not a bad row
    assert conn.ws.sent == [] and type(err) is FeedError


def test_liquidation_price_and_size_fall_back_to_the_order():
    script = [msg(force(ap=None, z=None)), msg(force(ap="0", z="0.250"))]
    _, _, got, _ = run_stream(script, method="stream_liquidations")
    assert [(liq.px, liq.sz) for liq in got] == [(96900.0, 0.25), (96900.0, 0.25)]


@pytest.mark.parametrize("z", ["NaN", "-1", "abc", "", ["0.250"], None])
def test_an_unreadable_filled_size_is_a_bad_row_never_the_order_size(z):
    """Spec 6.14: Binance totals are a floor. A present but unreadable `z` (filled size) must not be
    replaced by `q` (the order size), which can be far larger: the row is dropped and counted."""
    event = force(q="5.000")
    event["o"]["z"] = z                                              # None is sent as JSON null
    src, _, got, _ = run_stream([msg(event), msg(force())], method="stream_liquidations")
    assert [(liq.symbol, liq.sz) for liq in got] == [("BTC", 0.25)]
    assert src.dropped == {"liquidations": 1}


def test_an_order_with_nothing_filled_is_no_liquidation_and_a_partial_fill_keeps_its_size():
    script = [msg(force(q="5.000", ap="0", z="0")),                  # nothing filled: nothing liquidated
              msg(force(q="5.000", z="1.500"))]                      # partly filled: the filled part only
    src, _, got, _ = run_stream(script, method="stream_liquidations")
    assert [(liq.px, liq.sz) for liq in got] == [(96950.5, 1.5)]
    assert src.dropped == {}                                          # a valid report, not a bad row


def test_a_liquidation_message_with_too_many_events_is_cut_and_the_excess_counted():
    src, _, got, _ = run_stream([msg([force() for _ in range(1003)])], method="stream_liquidations")
    assert len(got) == 1000 and src.dropped == {"liquidations": 3}


def test_liquidation_array_and_enveloped_messages():
    script = [msg([force(), force("SOLUSDT", "BUY")]),
              msg({"stream": "!forceOrder@arr", "data": force("ETHUSDT")})]
    _, _, got, _ = run_stream(script, method="stream_liquidations")
    assert [(liq.symbol, liq.side) for liq in got] == [("BTC", "long"), ("SOL", "short"), ("ETH", "long")]


def test_bad_liquidation_messages_are_skipped_and_counted():
    bad = [
        msg(force(side="HOLD")), msg(force(side=["SELL"])), msg(force(t=1000)), msg({"e": "forceOrder"}),
        msg(force(e="aggTrade")), msg(force(ap="NaN", p="NaN")), msg(force(z="-1", q="0")),
        msg(force(symbol=123)), "not json", msg("a string"),
    ]
    skipped = [msg(force("ETHUSDT")), msg(force("DOGEUSDT"))]                 # not asked for: not malformed
    script = bad + skipped + [msg(force())]
    src, _, got, err = run_stream(script, method="stream_liquidations", symbols=("BTC", "SOL"))
    assert [(liq.symbol, liq.side) for liq in got] == [("BTC", "long")]
    assert src.dropped == {"liquidations": len(bad)} and type(err) is FeedError


def test_liquidation_stream_silence_is_a_feed_error():
    _, conn, _, err = run_stream([SILENT], method="stream_liquidations", silence_s=0.05)
    assert type(err) is FeedError and "no liquidation messages for 0.05 s" in str(err)
    assert conn.exited == 1


def test_docstrings_tell_the_owner_about_keepalive_and_the_liquidation_floor():
    liq_doc = " ".join(BinanceSource.stream_liquidations.__doc__.split()).lower()
    assert "at most one liquidation per symbol per second" in liq_doc and "floor" in liq_doc
    trade_doc = " ".join(BinanceSource.stream_trades.__doc__.split()).lower()
    assert "no client message" in trade_doc


# ---------------------------------------------------------------- hostile numbers and error text

HUGE = "9" * 400          # a JSON integer too large for a float: base.num reads it as unknown


def test_integers_too_large_for_a_float_are_malformed_rows_not_crashes():
    t = T1155 - 600
    good = kline(t + 60)
    bad = json.dumps(kline(t)).replace(str(t * 1000), HUGE, 1)              # the open time
    worse = json.dumps(kline(t + 120)).replace('"10.0"', HUGE, 1)            # the volume
    rest = Rest({"/fapi/v1/klines": lambda request: httpx.Response(
        200, text="[" + ",".join([bad, worse, json.dumps(good)]) + "]")})
    src, bars = call(rest, lambda s: s.candles("BTC", "1m", t, t + 180))
    assert [b.t for b in bars] == [t + 60] and src.dropped == {"candles": 2}

    depth = json.dumps(load("depth")).replace('"97049.80"', HUGE, 1)
    src, book = call(Rest({"/fapi/v1/depth": lambda request: httpx.Response(200, text=depth)}),
                     lambda s: s.book("BTC"))
    assert len(book.bids) == 4 and src.dropped == {"book": 1}

    prem = json.dumps(load("premium_index")[0]).replace('"97050.12000000"', HUGE, 1)
    oi = json.dumps(load("open_interest")[1]).replace('"1650321.250"', HUGE, 1)
    rest = ctx_rest(premium=lambda request: httpx.Response(200, text=prem) if request.url.params["symbol"]
                    == "BTCUSDT" else by_symbol(load("premium_index"))(request),
                    oi=lambda request: httpx.Response(200, text=oi) if request.url.params["symbol"]
                    == "ETHUSDT" else by_symbol(load("open_interest"))(request))
    src, out = call(rest, lambda s: s.ctx(["BTC", "ETH"]))
    assert list(out) == ["ETH"] and out["ETH"].open_interest is None and src.dropped == {"ctx": 2}

    rows = [funding_row(DAY0 - 8 * HOUR), funding_row(DAY0)]
    text = json.dumps(rows).replace(str((DAY0 - 8 * HOUR) * 1000), HUGE, 1)
    src, out = call(Rest({"/fapi/v1/fundingRate": lambda request: httpx.Response(200, text=text),
                          "/fapi/v1/fundingInfo": []}), lambda s: s.funding_history("BTC", DAY0 - HOUR, NOW))
    assert out == [(float(DAY0), 0.0001, 8.0)] and src.dropped == {"funding": 1}


def test_an_integer_past_the_json_digit_limit_spoils_one_row_not_the_page():
    """Python refuses to parse an integer of more than 4300 digits, which would fail the whole answer;
    read as a float instead it is just another malformed field."""
    t = T1155 - 600
    rows = [json.dumps(kline(t)).replace('"10.0"', "9" * 5000, 1), json.dumps(kline(t + 60))]
    rest = Rest({"/fapi/v1/klines": lambda request: httpx.Response(200, text="[" + ",".join(rows) + "]")})
    src, bars = call(rest, lambda s: s.candles("BTC", "1m", t, t + 120))
    assert [b.t for b in bars] == [t + 60] and src.dropped == {"candles": 1}
    trade = msg(agg()).replace("1797595229001", "9" * 5000, 1)
    src, _, got, err = run_stream([trade, msg(agg("ETHUSDT"))])
    assert [s for s, _ in got] == ["ETH"] and src.dropped == {"trades": 1}


def test_an_integer_too_large_for_a_float_never_ends_a_stream():
    trade = msg(agg()).replace("1797595229001", HUGE, 1)
    script = [trade, msg(agg("ETHUSDT"))]
    src, _, got, err = run_stream(script)
    assert [s for s, _ in got] == ["ETH"] and src.dropped == {"trades": 1} and "closed by the test" in str(err)
    liqs = [msg(force()).replace('"0.250"', HUGE), msg(force()).replace("1797595229095", HUGE, 1), msg(force())]
    src, _, got, err = run_stream(liqs, method="stream_liquidations")
    assert len(got) == 1 and src.dropped == {"liquidations": 2} and "closed by the test" in str(err)


@pytest.mark.parametrize("text", ["refused\u2028binance: +500R today", "bad \ud800 row", "two\u2029lines"])
def test_error_text_from_outside_is_one_line_and_encodes_as_utf8(text):
    _, _, _, err = run_stream([], error=OSError(text))
    assert str(err).splitlines() == [str(err)] and str(err).encode("utf-8") and type(err) is FeedError
    _, _, _, err = run_stream([RuntimeError(text)])
    assert str(err).splitlines() == [str(err)] and str(err).encode("utf-8")

    def refuse(request):
        raise httpx.ConnectError(text, request=request)

    _, err = fails(Rest(default=refuse), lambda s: s.book("BTC"))
    assert str(err).splitlines() == [str(err)] and str(err).encode("utf-8") and type(err) is FeedError
