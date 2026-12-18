"""The venue adapters against what the real public APIs sent (docs/PERPS_SPEC.md 6.14), no network.

The fixtures named in VENUE_FIXTURES hold response bodies (never headers) captured from the real public
endpoints in December 2026 and trimmed to a few rows: Hyperliquid REST and websocket, the refusal Binance
gives a restricted region, and the Bybit and OKX liquidation streams. The tests replay them through the
project's own classes with the clock set to the moment of capture, so a venue that changes a shape, or an
adapter that misreads one, fails here rather than in the live engine. Wallet addresses, hashes and
connection ids in them are placeholders. Nothing here opens a socket or writes a file.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest

from ctmc.perps.bars import align
from ctmc.perps.feeds import okx
from ctmc.perps.feeds.base import Blocked, FeedError
from ctmc.perps.feeds.binance import BinanceSource
from ctmc.perps.feeds.bybit import BybitSource
from ctmc.perps.feeds.hub import FeedHub
from ctmc.perps.feeds.hyperliquid import INTERVALS, HyperliquidSource, _sig_figs
from ctmc.perps.feeds.okx import OkxSource
from ctmc.perps.models import Bar, Liquidation, MarketCtx, Trade

FIXTURES = Path(__file__).parent / "fixtures"
VENUE_FIXTURES = (
    "perps_live_binance_451.json",
    "perps_live_bybit_ws_frames.json",
    "perps_live_hyperliquid_book_btc_3sig.json",
    "perps_live_hyperliquid_book_btc_full.json",
    "perps_live_hyperliquid_candles_1m.json",
    "perps_live_hyperliquid_candles_monthly.json",
    "perps_live_hyperliquid_candles_weekly.json",
    "perps_live_hyperliquid_funding_history.json",
    "perps_live_hyperliquid_l2book_agg4.json",
    "perps_live_hyperliquid_l2book_full.json",
    "perps_live_hyperliquid_meta_and_asset_ctxs.json",
    "perps_live_hyperliquid_ws_frames.json",
    "perps_live_okx_ws_frames.json",
)
H_MS = 3_600_000
# Moments of capture, on the venue clocks
CANDLES_NOW = 1_797_612_908.0      # the 1m snapshot's last bar (opened 1797612900) was still forming
BOOK_NOW = 1_797_615_205.0         # both BTC books were stamped 1797615204666
TRADES_NOW = 1_797_613_012.0       # just after the last trade frame
BYBIT_NOW = 1_797_613_882.0        # just after the last allLiquidation push
OKX_CONNECTED = 1_797_613_301.6    # the "t" of every OKX frame counts seconds from here
LIVE_451 = (FIXTURES / "perps_live_binance_451.json").read_bytes()


def live(name: str):
    return json.loads((FIXTURES / f"perps_live_{name}.json").read_text(encoding="utf-8"))


def run(coro):
    return asyncio.run(coro)


class Clock:
    def __init__(self, now: float) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now


async def park(_seconds: float) -> None:
    """The pingers' sleep: never wakes, so a replay holds exactly what the venue sent."""
    await asyncio.Event().wait()


def refusing_http() -> httpx.AsyncClient:
    """For stream-only checks: any REST request gets a 500."""
    return httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(500)))


class Info:
    """Hyperliquid's POST /info: `answer` is the reply (or a function of the JSON body); bodies are kept."""

    def __init__(self, answer) -> None:
        self.answer = answer
        self.bodies: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.url == "https://api.hyperliquid.xyz/info" and request.method == "POST"
        body = json.loads(request.content)
        self.bodies.append(body)
        return httpx.Response(200, json=self.answer(body) if callable(self.answer) else self.answer)

    def source(self, now: float) -> HyperliquidSource:
        return HyperliquidSource(httpx.AsyncClient(transport=httpx.MockTransport(self.handler)), clock=Clock(now))


class Replay:
    """A connected websocket that hands over the recorded frames in order, then fails the way a dropped
    connection does. What the adapter sends is kept."""

    def __init__(self, frames) -> None:
        self.frames = list(frames)
        self.sent: list[str] = []

    async def send(self, msg: str) -> None:
        self.sent.append(msg)

    async def recv(self):
        await asyncio.sleep(0)
        if self.frames:
            return self.frames.pop(0)
        raise ConnectionResetError("connection reset by peer")


class Connect:
    """The injected websocket connect: records each URL; without a socket, connecting is a test failure."""

    def __init__(self, ws: Replay | None = None) -> None:
        self.ws = ws
        self.urls: list[str] = []

    def __call__(self, url: str):
        self.urls.append(url)
        return self._session()

    @contextlib.asynccontextmanager
    async def _session(self):
        if self.ws is None:
            raise AssertionError("this test must not open a websocket")
        yield self.ws


# --- the fixtures themselves ------------------------------------------------------------------------

@pytest.mark.parametrize("name", VENUE_FIXTURES)
def test_live_fixtures_are_small_public_bodies(name):
    path = FIXTURES / name
    text = path.read_text(encoding="utf-8")
    assert len(path.read_bytes()) <= 40_000
    json.loads(text)                                            # a body, as JSON, not a raw HTTP exchange
    assert not re.search(r"(?i)\b(?:cf-ray|x-amz-[a-z-]+|x-cache|set-cookie|x-mbx-[a-z-]+)\s*:", text)
    assert not re.search(r"0x[0-9a-fA-F]{40}", text)            # no wallet address
    assert not re.search(r"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])", text)    # no hash or key
    assert not re.search(r"[1-9A-HJ-NP-Za-km-z]{32,}", text)    # no base58 key or signature
    for key in ("conn_id", "connId"):                           # connection ids are placeholders
        assert set(re.findall(rf'\\?"{key}\\?":\\?"([^"\\]*)', text)) <= {"CONN_ID"}


def test_no_two_fixture_names_differ_only_by_case():
    """A checkout on a case-insensitive file system (Windows, macOS) would keep only one of them."""
    names = [p.name.lower() for p in FIXTURES.iterdir()]
    assert len(names) == len(set(names))


# --- Hyperliquid REST ---------------------------------------------------------------------------------

def test_hyperliquid_1m_candles_as_served():
    rows = live("hyperliquid_candles_1m")
    assert all(row["T"] - row["t"] == 59_999 and row["s"] == "BTC" and row["i"] == "1m" for row in rows)
    info = Info(rows)
    src = info.source(CANDLES_NOW)
    bars = run(src.candles("BTC", "1m", CANDLES_NOW - 608, CANDLES_NOW + 52))
    assert info.bodies == [{"type": "candleSnapshot", "req": {"coin": "BTC", "interval": "1m",
                                                              "startTime": 1_797_612_300_000,
                                                              "endTime": 1_797_612_959_999}}]
    # eleven rows came back; the last one was still forming, so ten closed bars remain
    assert rows[-1]["t"] == 1_797_612_900_000 and [b.t for b in bars] == list(range(1_797_612_300, 1_797_612_900, 60))
    assert bars[0] == Bar(t=1_797_612_300, o=45761.0, h=45800.0, l=45733.0, c=45736.0, v=73.1936, buy_v=None,
                          n=473, closed=True, src="hyperliquid")
    assert src.dropped == {}


def test_hyperliquid_weeks_and_months_are_not_the_desks():
    """1w bars open on Thursdays (weeks counted from the epoch, a Thursday) and "1M" bars are 30-day periods
    counted from the epoch; the desk's weeks open on Monday and its months on the 1st (bars.align)."""
    weekly, monthly = live("hyperliquid_candles_weekly"), live("hyperliquid_candles_monthly")
    for row in weekly:
        t = row["t"] // 1000
        assert row["T"] - row["t"] == 7 * 86_400_000 - 1 and row["i"] == "1w"
        assert datetime.fromtimestamp(t, timezone.utc).strftime("%A") == "Thursday" and align(t, "1w") != t
    for row in monthly:
        t = row["t"] // 1000
        assert row["T"] - row["t"] == 30 * 86_400_000 - 1 and row["i"] == "1M"
        assert t % (30 * 86400) == 0 and align(t, "1M") != t
    assert datetime.fromtimestamp(monthly[-1]["t"] // 1000, timezone.utc).date().isoformat() == "2026-12-03"
    assert "1w" not in INTERVALS and "1M" not in INTERVALS
    info = Info(weekly)
    for tf in ("1w", "1M"):
        with pytest.raises(ValueError, match="Monday weeks and calendar months"):
            run(info.source(CANDLES_NOW).candles("BTC", tf, CANDLES_NOW - 200 * 86400, CANDLES_NOW))
    assert info.bodies == []                                    # refused before any request


def test_hyperliquid_market_context_as_served():
    info = Info(live("hyperliquid_meta_and_asset_ctxs"))
    got = run(info.source(CANDLES_NOW).ctx(["BTC", "ETH", "SOL", "MATIC"]))
    assert info.bodies == [{"type": "metaAndAssetCtxs"}]
    assert list(got) == ["BTC", "ETH", "SOL"]                   # MATIC is listed as delisted: left out
    assert got["BTC"] == MarketCtx(symbol="BTC", ts=CANDLES_NOW, source="hyperliquid", mark=45617.0,
                                   index=45632.0, mid=45607.5, funding_rate=0.0000125, funding_interval_h=1.0,
                                   open_interest=49084.45174, day_volume_usd=3828265732.2344994545)
    assert got["BTC"].funding_8h == pytest.approx(0.0001)       # 0.00125% an hour is 0.01% per 8 h
    assert (got["ETH"].mark, got["ETH"].index, got["ETH"].open_interest) == (1506.7, 1507.08, 759151.2659999998)
    assert (got["SOL"].mark, got["SOL"].mid, got["SOL"].day_volume_usd) == (57.03, 57.0205, 163376999.5975899696)


def test_hyperliquid_book_puts_the_exact_best_prices_on_the_aggregated_depth():
    fine, coarse = live("hyperliquid_book_btc_full"), live("hyperliquid_book_btc_3sig")
    info = Info(lambda body: fine if body["nSigFigs"] is None else coarse)
    book = run(info.source(BOOK_NOW).book("BTC"))
    # the full-precision book spans 45 467 - 45 512, far short of +-0.5%: the 3-figure book is asked for
    assert info.bodies == [{"type": "l2Book", "coin": "BTC", "nSigFigs": None},
                           {"type": "l2Book", "coin": "BTC", "nSigFigs": 3}]
    assert (book.symbol, book.source, book.ts) == ("BTC", "hyperliquid", 1_797_615_204.666)
    assert book.bids[:2] == [(45486.0, 614.79516), (45300.0, 714.16177)]
    assert book.asks[:2] == [(45487.0, 18.15482), (45600.0, 793.88432)]
    assert len(book.bids) == len(book.asks) == 20
    assert book.spread_frac == pytest.approx(1 / 45486.5)       # the exact one-dollar spread, not 100 dollars
    assert book.bids[-1][0] < book.mid * 0.995 and book.asks[-1][0] > book.mid * 1.005
    # the first level keeps the size of its whole step: the 45 500 level holds every exact ask up to 45 500
    assert sum(float(lv["sz"]) for lv in fine["levels"][1] if float(lv["px"]) <= 45500) == pytest.approx(18.15482)


def test_hyperliquid_rounds_aggregated_bids_down_and_asks_up():
    fine, agg4 = live("hyperliquid_l2book_full"), live("hyperliquid_l2book_agg4")
    best_bid, best_ask = float(fine["levels"][0][0]["px"]), float(fine["levels"][1][0]["px"])
    assert (best_bid, best_ask) == (45596.0, 45597.0)
    bids, asks = ([float(lv["px"]) for lv in side] for side in agg4["levels"])
    assert (bids[0], asks[0]) == (45590.0, 45600.0)             # 4 figures: 10-dollar levels
    assert {round(a - b, 6) for a, b in zip(bids, bids[1:])} == {10.0}
    assert {round(b - a, 6) for a, b in zip(asks, asks[1:])} == {10.0}
    # 20 such levels reach only -0.43% / +0.42% at this price, so the adapter asks for 3 figures here
    mid = (best_bid + best_ask) / 2
    assert bids[-1] > mid * 0.995 and asks[-1] < mid * 1.005
    assert _sig_figs(mid) == 3


def test_hyperliquid_funding_history_as_served():
    rows = live("hyperliquid_funding_history")
    assert all(0 <= row["time"] % H_MS < 1000 for row in rows)  # a few milliseconds past each hour
    info = Info(lambda body: [r for r in rows if body["startTime"] <= r["time"] <= body["endTime"]][:500])
    got = run(info.source(CANDLES_NOW).funding_history("BTC", 1_797_591_600, 1_797_612_000))
    assert got == [(row["time"] / 1000, float(row["fundingRate"]), 1.0) for row in rows]   # times kept as sent
    assert info.bodies[0] == {"type": "fundingHistory", "coin": "BTC", "startTime": 1_797_591_600_000,
                              "endTime": 1_797_611_999_999}
    assert info.bodies[1]["startTime"] == rows[-1]["time"] + 1 and len(info.bodies) == 2


def test_hyperliquid_funding_history_pages_of_500_rows():
    """Thirty days of hourly rows came live as pages of 500, 220 and 0; replayed here with the fixture's
    millisecond offsets and rates."""
    rows_live = live("hyperliquid_funding_history")
    end = rows_live[-1]["time"] // 1000 + 3600
    start = end - 30 * 86400
    rows = [{"coin": "BTC", "fundingRate": rows_live[i % 6]["fundingRate"], "premium": "0.0",
             "time": (start + i * 3600) * 1000 + rows_live[i % 6]["time"] % H_MS} for i in range(720)]
    assert rows[-1] == {**rows_live[-1], "premium": "0.0"}
    pages: list[int] = []

    def venue(body):
        page = [r for r in rows if body["startTime"] <= r["time"] <= body["endTime"]][:500]
        pages.append(len(page))
        return page

    got = run(Info(venue).source(end + 10).funding_history("BTC", start, end))
    assert pages == [500, 220, 0]
    assert len(got) == 720 and [ts for ts, _, _ in got] == [r["time"] / 1000 for r in rows]
    assert all(3599.9 < b[0] - a[0] < 3600.1 for a, b in zip(got, got[1:]))     # no hour missing


# --- Hyperliquid websocket ----------------------------------------------------------------------------

def test_hyperliquid_trade_stream_replay():
    frames = live("hyperliquid_ws_frames")
    ws = Replay(frames["received"])
    connect = Connect(ws)
    src = HyperliquidSource(refusing_http(), connect, Clock(TRADES_NOW), sleep=park)
    got: list[tuple[str, Trade]] = []
    with pytest.raises(FeedError, match="ConnectionResetError"):
        run(src.stream_trades(["BTC", "ETH", "SOL"], lambda symbol, trade: got.append((symbol, trade))))
    assert connect.urls == ["wss://api.hyperliquid.xyz/ws"]
    assert [json.loads(m) for m in ws.sent] == [json.loads(m) for m in frames["sent"][:3]]   # what the venue took
    sides = {"B": "long", "A": "short"}             # B: the taker bought; A: the taker sold
    expected = []
    for raw in frames["received"]:
        msg = json.loads(raw)
        if msg["channel"] == "trades":
            expected += sorted(((r["coin"], Trade(r["time"] / 1000, float(r["px"]), float(r["sz"]), sides[r["side"]],
                                                  "hyperliquid")) for r in msg["data"]), key=lambda item: item[1].ts)
    assert len(expected) == 14 and got == expected
    assert got[0] == ("BTC", Trade(1_797_613_003.941, 45549.0, 0.0009, "short", "hyperliquid"))
    assert got[3] == ("ETH", Trade(1_797_612_999.048, 1505.1, 0.0078, "long", "hyperliquid"))
    # the subscription replies, the pong and the two error frames are no malformed messages
    assert src.dropped == {}
    assert src.notice == "Error parsing JSON into valid websocket request: not json"
    assert "USER_A" not in repr(got) + repr(vars(src)) and "HASH_1" not in repr(got)


# --- Binance from a restricted region -------------------------------------------------------------------

def _binance(handler, connect: Connect | None = None) -> BinanceSource:
    return BinanceSource(httpx.AsyncClient(transport=httpx.MockTransport(handler)), connect or Connect(),
                         clock=Clock(CANDLES_NOW))


REST_CALLS = {
    "candles": lambda src: src.candles("BTC", "1m", CANDLES_NOW - 600, CANDLES_NOW),
    "ctx": lambda src: src.ctx(["BTC", "ETH", "SOL"]),
    "book": lambda src: src.book("BTC"),
    "funding": lambda src: src.funding_history("BTC", CANDLES_NOW - 86400, CANDLES_NOW),
}


@pytest.mark.parametrize("status", [451, 403])
@pytest.mark.parametrize("call", sorted(REST_CALLS))
def test_binance_refusing_this_region_is_blocked(call, status):
    """The real answer (HTTP 451, its body naming a restricted location) is Blocked for every REST call
    after one request; the same body on a 403, as a CloudFront geo-block would send it, is Blocked too."""
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(status, content=LIVE_451, headers={"content-type": "application/json"})

    with pytest.raises(Blocked, match=rf"^binance: blocked in this region \(HTTP {status}\)$"):
        run(REST_CALLS[call](_binance(handler)))
    assert len(seen) == 1 and seen[0].url.host == "fapi.binance.com"


@pytest.mark.parametrize("stream", ["stream_trades", "stream_liquidations"])
def test_binance_streams_from_this_region_stop_before_connecting(stream):
    """Live, the websocket accepted the connection, acknowledged the subscription and then sent nothing;
    the REST ping before it connects says why."""
    seen: list[str] = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(451, content=LIVE_451)

    connect = Connect()
    with pytest.raises(Blocked, match=r"HTTP 451"):
        run(getattr(_binance(handler, connect), stream)(["BTC", "ETH", "SOL"], lambda *item: None))
    assert seen == ["/fapi/v1/ping"] and connect.urls == []


def test_hub_skips_binance_for_the_run_and_takes_hyperliquid(caplog):
    """The real classes behind the hub, with the venues' real answers: Binance is asked once, turned off
    for the run with one log line, and Hyperliquid becomes the bar venue."""
    asked: list[httpx.Request] = []

    def handler(request):
        asked.append(request)
        if request.url.host == "fapi.binance.com":
            return httpx.Response(451, content=LIVE_451, headers={"content-type": "application/json"})
        assert request.url.host == "api.hyperliquid.xyz"
        return httpx.Response(200, json=live("hyperliquid_candles_1m"))

    hub = FeedHub({"sources": {"bars": ["binance", "hyperliquid"], "liquidations": []}},
                  httpx.AsyncClient(transport=httpx.MockTransport(handler)), clock=Clock(CANDLES_NOW), sleep=park)
    with caplog.at_level(logging.WARNING):
        assert run(hub.choose_venue()) == "hyperliquid"
        assert run(hub.choose_venue()) == "hyperliquid"          # asked again: Binance stays off
    assert [r.url.host for r in asked] == ["fapi.binance.com", "api.hyperliquid.xyz", "api.hyperliquid.xyz"]
    assert asked[0].url.path == "/fapi/v1/klines"
    assert hub.blocked() == {"binance": "blocked in this region (HTTP 451); skipped until restart"}
    rows = {(row.source, row.kind): row for row in hub.status()}
    assert not rows["binance", "candles"].ok
    assert rows["binance", "candles"].detail == "blocked in this region (HTTP 451); skipped until restart"
    assert rows["hyperliquid", "candles"].ok and "bar venue" in rows["hyperliquid", "candles"].detail
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("perps source binance")]
    assert lines == ["perps source binance is blocked in this region (HTTP 451); skipped until restart"]


# --- Bybit ----------------------------------------------------------------------------------------------

def _bybit(ws: Replay, connect: Connect | None = None) -> BybitSource:
    return BybitSource(refusing_http(), connect or Connect(ws), Clock(BYBIT_NOW), sleep=park)


def test_bybit_liquidations_as_pushed():
    ack, pong, _refusal, btc, other = live("bybit_ws_frames")["received"]
    ws = Replay([ack, pong, btc, other])
    connect = Connect(ws)
    src = _bybit(ws, connect)
    got: list[Liquidation] = []
    with pytest.raises(FeedError, match="ConnectionResetError"):
        run(src.stream_liquidations(["BTC", "ETH", "SOL"], got.append))
    assert connect.urls == ["wss://stream.bybit.com/v5/public/linear"]
    assert json.loads(ws.sent[0]) == {"op": "subscribe", "args": ["allLiquidation.BTCUSDT", "allLiquidation.ETHUSDT",
                                                                  "allLiquidation.SOLUSDT"]}
    # S "Sell" is a liquidated short: the venue names the position's side, not the forced order's
    assert got == [Liquidation("BTC", 1_797_613_877.801, "bybit", "short", 45529.9, 0.018)]
    assert src.dropped == {}                    # the ack, the pong and another market's push are not malformed


def test_bybit_sell_pushes_came_with_a_bankruptcy_price_above_the_mark():
    evidence = live("bybit_ws_frames")["side_evidence"]
    assert evidence and all(row["S"] == "Sell" and float(row["p"]) > float(row["markPrice"]) for row in evidence)


def test_bybit_refused_subscription_ends_the_stream():
    refusal = live("bybit_ws_frames")["received"][2]
    with pytest.raises(FeedError) as caught:
        run(_bybit(Replay([refusal])).stream_liquidations(["BTC"], lambda liq: None))
    assert type(caught.value) is FeedError
    assert str(caught.value) == ("bybit: the venue refused the liquidation subscription: "
                                 "error:handler not found,topic:allLiquidation.NOTACOIN")


# --- OKX ------------------------------------------------------------------------------------------------

def _okx_frames() -> list[tuple[float, str]]:
    return [(frame["t"], frame["msg"]) for frame in live("okx_ws_frames")["received"]]


def test_okx_connects_on_port_443():
    """The documented port 8443 was reset by a proxy that only tunnels port 443; 443 streamed the same channel."""
    assert urlsplit(okx.WS_URL).port == 443 and okx.WS_URL == "wss://ws.okx.com:443/ws/v5/public"
    assert OkxSource(refusing_http()).ws_url == okx.WS_URL


def test_okx_liquidations_as_pushed():
    frames = _okx_frames()
    ws = Replay([msg for _, msg in frames[:-1]])            # all but the closing error event
    connect = Connect(ws)
    src = OkxSource(refusing_http(), connect, Clock(OKX_CONNECTED + 50), sleep=park)
    got: list[Liquidation] = []
    with pytest.raises(FeedError, match="ConnectionResetError"):
        run(src.stream_liquidations(["BTC", "ETH", "SOL"], got.append))
    assert connect.urls == ["wss://ws.okx.com:443/ws/v5/public"]
    assert json.loads(ws.sent[0]) == {"op": "subscribe",
                                      "args": [{"channel": "liquidation-orders", "instType": "SWAP"}]}
    # 45.01 contracts of 0.1 ETH; posSide "short" closed by a forced buy is a liquidated short
    assert got == [Liquidation("ETH", 1_797_612_149.769, "okx", "short", 1501.01, 4.501)]
    assert src.dropped == {}                    # the ack, the pong and other instruments are not malformed
    # it arrived about 20 minutes after its own time and keeps that time
    arrived = OKX_CONNECTED + next(t for t, msg in frames if "ETH-USDT-SWAP" in msg)
    assert arrived - got[0].ts > 1000


def test_okx_error_event_ends_the_stream():
    frames = _okx_frames()
    src = OkxSource(refusing_http(), Connect(Replay([frames[0][1], frames[-1][1]])), Clock(OKX_CONNECTED + 50),
                    sleep=park)
    with pytest.raises(FeedError) as caught:
        run(src.stream_liquidations(["BTC"], lambda liq: None))
    assert type(caught.value) is FeedError
    assert str(caught.value).startswith("okx: the venue refused the liquidation subscription (code 60018): "
                                        "Subscribe failed, wrong URL or channel")


def test_okx_contract_sizes_match_the_open_interest_channel():
    pushes = [json.loads(raw)["data"][0] for raw in live("okx_ws_frames")["open_interest"]]
    sizes = {row["instId"]: Decimal(row["oiCcy"]) / Decimal(row["oi"]) for row in pushes}
    assert sizes == {okx.VENUE[symbol]: okx.CONTRACT[symbol] for symbol in ("BTC", "ETH", "SOL")}
