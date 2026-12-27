"""HyperliquidSource (ctmc/perps/feeds/hyperliquid.py): Hyperliquid public market data, no network.

REST answers are served by httpx.MockTransport, from trimmed fixtures in the venue's real shapes
(tests/fixtures/perps_hyperliquid_*.json: prices as strings, times in ms) or from rows written inline.
The websocket is an injected connect whose fake socket records what is sent and replays a script, then
waits. Clocks and the ping sleep are injected, so every time below is a fixed number
(docs/PERPS_SPEC.md 6.14). Nothing here writes a file.
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import math
import re
import string
import time
import types
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from ctmc.perps.feeds.base import (KINDS, BaseSource, Blocked, FeedError, RateLimited, Source,
                                   default_connect)
from ctmc.perps.feeds.hyperliquid import HyperliquidSource, PerpMarket, _sig_figs
from ctmc.perps.models import Bar, MarketCtx, Trade

INFO = "https://api.hyperliquid.xyz/info"
WS = "wss://api.hyperliquid.xyz/ws"
FIXTURES = Path(__file__).parent / "fixtures"
MS, M, H, D = 1000, 60, 3600, 86400
T0 = 1_797_595_200                       # 2026-12-18 12:00:00 UTC, a Friday
T_MS = (T0 + 30) * MS
FAR = 1_893_456_000                      # 2030-01-01 UTC: years from the real clock, so only the fake one fits
HL_KINDS = frozenset({"candles", "trades", "ctx", "book", "funding"})


def fixture(name: str):
    return json.loads((FIXTURES / f"perps_hyperliquid_{name}.json").read_text(encoding="utf-8"))


def run(coro):
    return asyncio.run(coro)


class Clock:
    def __init__(self, now: float) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now


def refusing_http() -> httpx.AsyncClient:
    """An HTTP client for tests that must not use REST: every request gets a 500."""
    return httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(500)))


class Info:
    """POST /info: answers every request with `answer` (a value, a Response, or a function of the JSON
    body) and records each request and body."""

    def __init__(self, answer) -> None:
        self.answer = answer
        self.bodies: list[dict] = []
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.content)
        self.bodies.append(body)
        out = self.answer(body) if callable(self.answer) else self.answer
        return out if isinstance(out, httpx.Response) else httpx.Response(200, json=out)

    def source(self, now: float = T0 + 30, **options) -> HyperliquidSource:
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.handler))
        return HyperliquidSource(http, clock=Clock(now), **options)


def candle(open_s: int, px: float = 100.0, *, tf: str = "1m", coin: str = "BTC", **over) -> dict:
    """One candleSnapshot row in the venue's shape (prices as strings, times in ms)."""
    row = {"t": open_s * MS, "T": (open_s + 60) * MS - 1, "s": coin, "i": tf, "o": f"{px}", "c": f"{px + 1}",
           "h": f"{px + 2}", "l": f"{px - 1}", "v": "3.5", "n": 12}
    row.update(over)
    return row


# --- contract surface -------------------------------------------------------------------------------

def test_identity_kinds_and_reach():
    src = Info([]).source()
    assert src.name == "hyperliquid"
    assert src.kinds == HL_KINDS and src.kinds <= KINDS and "liquidations" not in src.kinds
    assert src.rest_reach_s == 5000 * 60                 # candleSnapshot serves the latest 5000 bars
    assert isinstance(src, BaseSource) and isinstance(src, Source)
    assert (src.silence_s, src.ping_s) == (60.0, 30.0)
    assert src.dropped == {}


def test_defaults_come_from_the_base_source():
    http = refusing_http()
    src = HyperliquidSource(http)
    assert src.http is http and src.connect is default_connect and src.clock is time.time


def test_signatures_match_the_contract():
    params = list(inspect.signature(HyperliquidSource.__init__).parameters.values())
    assert [p.name for p in params] == ["self", "http", "connect", "clock", "silence_s", "venue_options"]
    assert params[2].default is None and params[3].default is time.time
    assert params[4].kind is inspect.Parameter.KEYWORD_ONLY and params[4].default == 60.0
    assert params[5].kind is inspect.Parameter.VAR_KEYWORD
    expected = {"candles": ["symbol", "tf", "start", "end"], "ctx": ["symbols"], "book": ["symbol"],
                "funding_history": ["symbol", "start", "end"], "stream_trades": ["symbols", "on_trade"],
                "stream_liquidations": ["symbols", "on_liq"]}
    for name, args in expected.items():
        method = getattr(HyperliquidSource, name)
        assert inspect.iscoroutinefunction(method), name
        assert list(inspect.signature(method).parameters)[1:] == args, name


def test_options_beyond_the_clock_are_keyword_only():
    with pytest.raises(TypeError):
        HyperliquidSource(refusing_http(), None, time.time, 30.0)
    src = HyperliquidSource(refusing_http(), silence_s=20, ping_s=10)
    assert (src.silence_s, src.ping_s) == (20.0, 10.0)


def test_an_unknown_option_is_refused_not_ignored():
    with pytest.raises(TypeError, match="silence"):
        HyperliquidSource(refusing_http(), silence=5)        # a typo of silence_s must not pass silently


@pytest.mark.parametrize("bad", [0, -1, math.nan, math.inf, "soon", True, None, 10 ** 400],
                         ids=lambda v: repr(v)[:12])
@pytest.mark.parametrize("option", ["silence_s", "ping_s"])
def test_timing_options_must_be_positive_seconds(option, bad):
    with pytest.raises(ValueError, match=option):
        HyperliquidSource(refusing_http(), **{option: bad})


def test_the_injected_sleep_must_be_callable():
    with pytest.raises(TypeError, match="sleep"):
        HyperliquidSource(refusing_http(), sleep=5)


def test_there_is_no_liquidation_stream():
    with pytest.raises(NotImplementedError):
        run(Info([]).source().stream_liquidations(["BTC"], lambda liq: None))


# --- candles ----------------------------------------------------------------------------------------

def test_candles_parse_the_snapshot_rows():
    info = Info(fixture("candles"))
    src = info.source(T0 + 30)
    bars = run(src.candles("BTC", "1m", T0 - 4 * M, T0 + M))
    assert [r.method for r in info.requests] == ["POST"] and str(info.requests[0].url) == INFO
    assert info.bodies == [{"type": "candleSnapshot", "req": {"coin": "BTC", "interval": "1m",
                                                              "startTime": (T0 - 4 * M) * MS,
                                                              "endTime": (T0 + M) * MS - 1}}]
    assert bars[0] == Bar(t=T0 - 4 * M, o=104210.0, h=104251.0, l=104198.0, c=104236.0, v=12.48312,
                          buy_v=None, n=431, closed=True, src="hyperliquid")
    assert [b.t for b in bars] == [T0 - 4 * M, T0 - 3 * M, T0 - 2 * M, T0 - M]      # 12:00 is still forming
    assert all(isinstance(b.t, int) and b.buy_v is None and b.closed and b.src == "hyperliquid" for b in bars)
    assert src.dropped == {}


def test_the_forming_bar_closes_exactly_at_its_end():
    rows = fixture("candles")
    bars = run(Info(rows).source(T0 + M - 0.001).candles("BTC", "1m", T0 - 4 * M, T0 + M))
    assert bars[-1].t == T0 - M
    bars = run(Info(rows).source(T0 + M).candles("BTC", "1m", T0 - 4 * M, T0 + M))
    assert bars[-1].t == T0                                # at 12:01:00 sharp the 12:00 bar has closed


def test_candles_page_a_range_longer_than_5000_bars():
    start, end = T0 - 12_000 * M, T0                       # 12 000 closed 1m bars

    def answer(body):                                      # every bar the window covers, plus the one before it
        req = body["req"]
        return [candle(t // MS) for t in range(req["startTime"] - M * MS, req["endTime"] + 1, M * MS)]

    info = Info(answer)
    bars = run(info.source(T0 + 30).candles("BTC", "1m", start, end))
    windows = [(b["req"]["startTime"], b["req"]["endTime"]) for b in info.bodies]
    assert windows == [(start * MS, (start + 5000 * M) * MS - 1),
                       ((start + 5000 * M) * MS, (start + 10_000 * M) * MS - 1),
                       ((start + 10_000 * M) * MS, end * MS - 1)]
    assert all((last + 1 - first) // (M * MS) <= 5000 for first, last in windows)
    assert [b.t for b in bars] == list(range(start, end, M))     # in order, the overlaps de-duplicated


def test_exactly_5000_bars_fit_one_request():
    for start, requests in ((T0 - 5000 * M, 1), (T0 - 5000 * M + 30, 1), (T0 - 5001 * M, 2)):
        info = Info([])
        run(info.source(T0 + 30).candles("BTC", "1m", start, T0))
        assert len(info.bodies) == requests, start
        assert info.bodies[-1]["req"]["endTime"] == T0 * MS - 1


def test_a_huge_range_asks_only_for_the_newest_pages():
    info = Info([])
    run(info.source(T0 + 30).candles("BTC", "1m", 0, T0))       # years of 1m bars: the venue keeps 5000
    windows = [(b["req"]["startTime"], b["req"]["endTime"]) for b in info.bodies]
    assert 1 <= len(windows) <= 20 and windows[-1][1] == T0 * MS - 1
    assert all(nxt[0] == prev[1] + 1 for prev, nxt in zip(windows, windows[1:]))


def test_candles_drop_and_count_malformed_rows():
    rows = [
        candle(T0 - 5 * M),
        "not a row", None, [T0 * MS, "1.0"],
        candle(T0 - 4 * M, o="abc"),                        # not a number
        candle(T0 - 4 * M, h="NaN"),                        # not finite
        candle(T0 - 4 * M, l="-5"),                         # a price below zero
        candle(T0 - 4 * M, c=True),                         # a boolean is not a price
        candle(T0 - 4 * M, v="-1"),                         # negative volume
        {k: v for k, v in candle(T0 - 4 * M).items() if k != "o"},     # a field missing
        candle(T0 - 4 * M, h="99.0"),                       # high below the open
        candle(T0 - 4 * M, t=(T0 - 4 * M) * MS + 500),      # not on a minute boundary
        candle(T0 - 4 * M, t=1_400_000_000 * MS),           # before 2017
        candle(T0 - 4 * M, t=(T0 + H) * MS),                # an hour ahead of our clock
        candle(T0 - 4 * M, t="soon"),
        candle(T0 - 4 * M, s="ETH"),                        # another coin
        candle(T0 - 4 * M, i="5m"),                         # another interval
        candle(T0 - 4 * M, o=10 ** 400),                    # a JSON integer too large for a float
        candle(T0 - 4 * M, v=10 ** 400),
        candle(T0 - 4 * M, t=10 ** 400),
        candle(T0 - 3 * M),
    ]
    src = Info(rows).source(T0 + 30)
    bars = run(src.candles("BTC", "1m", T0 - 10 * M, T0))
    assert [b.t for b in bars] == [T0 - 5 * M, T0 - 3 * M]
    assert src.dropped == {"candles": len(rows) - 2}


def test_numbers_may_also_come_as_json_numbers():
    row = candle(T0 - M, o=100.0, h=102.0, l=99.0, c=101.0, v=3, n=7)
    bars = run(Info([row]).source().candles("BTC", "1m", T0 - M, T0))
    assert [(b.o, b.h, b.l, b.c, b.v, b.n) for b in bars] == [(100.0, 102.0, 99.0, 101.0, 3.0, 7)]


def test_candles_judge_time_on_the_injected_clock():
    rows = [candle(FAR - 2 * M), candle(FAR - M), candle(FAR)]
    bars = run(Info(rows).source(FAR + 30).candles("BTC", "1m", FAR - 2 * M, FAR + M))
    assert [b.t for b in bars] == [FAR - 2 * M, FAR - M]


def test_a_failed_page_fails_the_whole_call():
    def answer(body):                                      # the first page answers, the second does not
        if body["req"]["startTime"] == (T0 - 6000 * M) * MS:
            return [candle(T0 - 6000 * M)]
        return httpx.Response(502)

    info = Info(answer)
    with pytest.raises(FeedError):                         # never a silently partial history
        run(info.source(T0 + 30).candles("BTC", "1m", T0 - 6000 * M, T0))
    assert len(info.bodies) == 2


def test_an_unreadable_trade_count_is_unknown_not_a_dropped_bar():
    rows = [candle(T0 - 3 * M, n="many"), candle(T0 - 2 * M, n=-3), candle(T0 - M, n=2.5),
            {k: v for k, v in candle(T0 - 4 * M).items() if k != "n"}, candle(T0 - 5 * M, n=10 ** 400)]
    src = Info(rows).source()
    bars = run(src.candles("BTC", "1m", T0 - 6 * M, T0))
    assert [(b.t, b.n) for b in bars] == [(T0 - 5 * M, None), (T0 - 4 * M, None), (T0 - 3 * M, None),
                                          (T0 - 2 * M, None), (T0 - M, None)]
    assert src.dropped == {}


def test_candles_keep_the_range_in_time_order_without_duplicates():
    rows = [candle(T0 - 2 * M, px=200.0), candle(T0 - 6 * M), candle(T0 - 4 * M), candle(T0 - 2 * M, px=300.0),
            candle(T0 - 5 * M), candle(T0 - M), candle(T0 - 7 * M)]
    bars = run(Info(rows).source().candles("BTC", "1m", T0 - 6 * M, T0 - M))
    assert [b.t for b in bars] == [T0 - 6 * M, T0 - 5 * M, T0 - 4 * M, T0 - 2 * M]   # start kept, end left out
    assert bars[-1].o == 200.0                              # the first copy of a bar wins


@pytest.mark.parametrize("tf", ["1m", "5m", "15m", "30m", "1h", "4h", "1d"])
def test_candles_ask_for_every_venue_interval(tf):
    info = Info([])
    assert run(info.source(T0).candles("BTC", tf, T0 - 10 * D, T0)) == []
    assert info.bodies and all(b["req"]["interval"] == tf and b["req"]["coin"] == "BTC" for b in info.bodies)


@pytest.mark.parametrize("tf", ["10m", "3m", "2h", "1D", "", None, 60, ["1m"]], ids=repr)
def test_candles_refuse_other_intervals(tf):
    info = Info([])
    with pytest.raises(ValueError):
        run(info.source().candles("BTC", tf, T0 - H, T0))
    assert info.bodies == []


@pytest.mark.parametrize("tf", ["1w", "1M"])
def test_weekly_and_monthly_bars_are_refused_before_any_request(tf):
    """Seen live in December 2026 (tests/fixtures/perps_live_hyperliquid_candles_weekly.json and _monthly.json):
    the venue's 1w bars open on Thursdays (epoch weeks) and its 1M bars are 30-day periods counted from the epoch.
    The desk's weeks open Monday and its months are calendar months (models.TF_SECONDS), both built from 1d
    bars (bars.py), so such bars must never reach it as 1w or 1M."""
    info = Info([candle(T0 - 7 * D, tf=tf)])
    with pytest.raises(ValueError, match="Monday weeks and calendar months"):
        run(info.source(T0).candles("BTC", tf, T0 - 400 * D, T0))
    assert info.bodies == []


def test_daily_bars_stay_on_utc_midnight_across_a_dst_change():
    # Los Angeles leaves daylight time on 2026-11-01; venue days (and ours) are UTC days of 86 400 s
    oct31, nov1, nov2, nov3 = 1_793_404_800, 1_793_491_200, 1_793_577_600, 1_793_664_000
    la_midnight = 1_793_516_400                                        # 2026-11-01 07:00 UTC
    rows = [candle(oct31, tf="1d"), candle(nov1, tf="1d"), candle(la_midnight, tf="1d"), candle(nov2, tf="1d")]
    src = Info(rows).source(nov3)
    assert [b.t for b in run(src.candles("BTC", "1d", oct31, nov3))] == [oct31, nov1, nov2]
    assert src.dropped == {"candles": 1}                               # a day off UTC midnight is malformed


def test_an_empty_or_future_range_asks_nothing():
    info = Info([])
    src = info.source(T0)
    assert run(src.candles("BTC", "1m", T0 - H, T0 - H)) == []
    assert run(src.candles("BTC", "1m", T0, T0 - H)) == []
    assert run(src.candles("BTC", "1m", T0 + D, T0 + 2 * D)) == []    # no bar opens in the future
    assert info.bodies == []


@pytest.mark.parametrize("start, end", [(math.nan, T0), (T0 - H, math.inf), (None, T0), ("soon", T0),
                                        (10 ** 400, T0), (T0 - H, 10 ** 400)], ids=lambda v: repr(v)[:12])
def test_an_unreadable_range_is_refused(start, end):
    info = Info([])
    with pytest.raises(ValueError):
        run(info.source().candles("BTC", "1m", start, end))
    with pytest.raises(ValueError):
        run(info.source().funding_history("BTC", start, end))
    assert info.bodies == []


@pytest.mark.parametrize("symbol", ["", None, "BTC USD", "BTC\n", "BTC/USD", 7, "B" * 21], ids=repr)
def test_an_unusable_symbol_is_refused_before_any_request(symbol):
    info = Info([])
    src = info.source()
    for call in (src.candles(symbol, "1m", T0 - H, T0), src.book(symbol), src.funding_history(symbol, T0 - H, T0)):
        with pytest.raises(ValueError):
            run(call)
    assert info.bodies == []


@pytest.mark.parametrize("reply", [{"error": "x"}, None, "text", 5], ids=repr)
def test_candles_unexpected_reply_is_a_feed_error(reply):
    with pytest.raises(FeedError):
        run(Info(reply).source().candles("BTC", "1m", T0 - H, T0))


@pytest.mark.parametrize("content", [b"<html>maintenance</html>", b"[" * 100_000 + b"]" * 100_000, b"\xff\xfe"],
                         ids=["html", "deeply-nested", "not-utf8"])
def test_a_reply_that_is_not_json_is_a_feed_error(content):
    with pytest.raises(FeedError, match="not JSON"):
        run(Info(httpx.Response(200, content=content)).source().candles("BTC", "1m", T0 - H, T0))


# --- HTTP refusals ----------------------------------------------------------------------------------

CALLS = {
    "candles": lambda src: src.candles("BTC", "1m", T0 - H, T0),
    "ctx": lambda src: src.ctx(["BTC"]),
    "book": lambda src: src.book("BTC"),
    "funding_history": lambda src: src.funding_history("BTC", T0 - D, T0),
}


@pytest.mark.parametrize("call", list(CALLS))
def test_http_451_is_blocked(call):
    info = Info(httpx.Response(451, text="Unavailable For Legal Reasons"))
    with pytest.raises(Blocked, match="blocked in this region"):
        run(CALLS[call](info.source()))


@pytest.mark.parametrize("call", list(CALLS))
def test_http_429_is_rate_limited_with_retry_after(call):
    info = Info(httpx.Response(429, headers={"Retry-After": "7"}, text="slow down"))
    with pytest.raises(RateLimited) as err:
        run(CALLS[call](info.source()))
    assert err.value.retry_after == 7.0


@pytest.mark.parametrize("call", list(CALLS))
def test_an_http_server_error_is_a_plain_feed_error(call):
    with pytest.raises(FeedError) as err:
        run(CALLS[call](Info(httpx.Response(502, text="bad gateway")).source()))
    assert type(err.value) is FeedError


@pytest.mark.parametrize("call", list(CALLS))
def test_a_network_failure_is_a_feed_error(call):
    def refuse(body):
        raise httpx.ConnectError("connection refused")

    with pytest.raises(FeedError, match="network"):
        run(CALLS[call](Info(refuse).source()))


# --- every perp at once ------------------------------------------------------------------------------

def test_markets_lists_every_perp_with_its_price_volume_and_leverage():
    meta = {"universe": [{"name": "BTC", "maxLeverage": 40}, {"name": "kPEPE", "maxLeverage": 10},
                         {"name": "MATIC", "maxLeverage": 20, "isDelisted": True}]}
    ctxs = [{"markPx": "104251.0", "dayNtlVlm": "2318845123.4417"}, {"markPx": "0.0187", "dayNtlVlm": "0.0"},
            {"markPx": "0.37621", "dayNtlVlm": "0.0"}]
    info = Info([meta, ctxs])
    assert run(info.source().markets()) == {
        "BTC": PerpMarket(mark=104251.0, day_usd=2318845123.4417, max_leverage=40.0, delisted=False),
        "kPEPE": PerpMarket(mark=0.0187, day_usd=0.0, max_leverage=10.0, delisted=False),
        "MATIC": PerpMarket(mark=0.37621, day_usd=0.0, max_leverage=20.0, delisted=True)}     # its last price
    assert info.bodies == [{"type": "metaAndAssetCtxs"}]


def test_markets_leaves_out_what_cannot_be_read_and_counts_it():
    meta = {"universe": [{"name": "BTC", "maxLeverage": 40}, {"name": "NOPX", "maxLeverage": 5},
                         {"name": "NOLEV"}, {"name": "a/b", "maxLeverage": 5}, "junk",
                         {"name": "NOVOL", "maxLeverage": 5}, {"name": "BTC", "maxLeverage": 3}]}
    ctxs = [{"markPx": "1", "dayNtlVlm": "2"}, {"markPx": "0", "dayNtlVlm": "2"}, {"markPx": "1", "dayNtlVlm": "2"},
            {"markPx": "1", "dayNtlVlm": "2"}, {"markPx": "1"}, {"markPx": "1", "dayNtlVlm": None},
            {"markPx": "9", "dayNtlVlm": "2"}]
    src = Info([meta, ctxs]).source()
    out = run(src.markets())
    assert list(out) == ["BTC"] and out["BTC"].mark == 1.0        # the first listing of a name counts
    assert src.dropped == {"markets": 5}


def test_markets_refuses_a_reply_whose_lists_do_not_match():
    with pytest.raises(FeedError):
        run(Info([{"universe": [{"name": "BTC", "maxLeverage": 40}]}, []]).source().markets())


# --- market context ---------------------------------------------------------------------------------

def test_ctx_maps_asset_contexts_by_universe_index():
    info = Info(fixture("meta_and_asset_ctxs"))
    src = info.source(T0 + 5)
    out = run(src.ctx(["SOL", "DOGE", "BTC"]))
    assert info.bodies == [{"type": "metaAndAssetCtxs"}]
    assert list(out) == ["SOL", "BTC"]                      # the venue does not list DOGE: left out
    assert out["BTC"] == MarketCtx(symbol="BTC", ts=T0 + 5, source="hyperliquid", mark=104251.0, index=104263.0,
                                   mid=104250.5, funding_rate=0.0000125, funding_interval_h=1.0,
                                   open_interest=28734.51862, day_volume_usd=2318845123.4417)
    assert (out["SOL"].mark, out["SOL"].index, out["SOL"].mid) == (187.32, 187.35, 187.325)   # index 3, past ATOM
    assert out["BTC"].funding_8h == pytest.approx(0.0001)   # 0.00125% an hour is 0.01% per 8 h
    assert src.dropped == {}


def test_ctx_without_symbols_asks_nothing():
    info = Info(fixture("meta_and_asset_ctxs"))
    assert run(info.source().ctx([])) == {}
    assert run(info.source().ctx(None)) == {}
    assert run(info.source().ctx([None, 7])) == {}
    assert info.bodies == []


@pytest.mark.parametrize("symbols", [5, 2.5, True], ids=repr)
def test_ctx_symbols_that_are_not_a_list_ask_nothing(symbols):
    info = Info(fixture("meta_and_asset_ctxs"))
    assert run(info.source().ctx(symbols)) == {}              # an unknown input matches nothing; it never crashes
    assert info.bodies == []


def test_ctx_takes_a_single_symbol_string():
    out = run(Info(fixture("meta_and_asset_ctxs")).source().ctx("ETH"))
    assert list(out) == ["ETH"] and out["ETH"].funding_rate == -0.0000041


def test_ctx_unreadable_fields_are_unknown_never_zero():
    meta = {"universe": [{"name": "BTC"}, {"name": "ETH"}, {"name": "SOL"}]}
    ctxs = [{"markPx": "abc", "oraclePx": "104263.0", "midPx": None, "funding": "NaN", "openInterest": "-1",
             "dayNtlVlm": "0"},
            {"markPx": "3891.4", "funding": "0.5", "openInterest": 10 ** 400},   # 50% an hour cannot happen
            {"markPx": "187.32", "funding": "0", "openInterest": "0", "oraclePx": 10 ** 400,
             "dayNtlVlm": 10 ** 400}]
    out = run(Info([meta, ctxs]).source(T0).ctx(["BTC", "ETH", "SOL"]))
    btc = out["BTC"]
    assert (btc.mark, btc.index, btc.mid, btc.funding_rate, btc.open_interest, btc.day_volume_usd) == \
        (None, 104263.0, None, None, None, 0.0)
    assert out["ETH"].mark == 3891.4 and out["ETH"].funding_rate is None and out["ETH"].funding_8h is None
    assert out["ETH"].open_interest is None
    assert (out["SOL"].funding_rate, out["SOL"].open_interest, out["SOL"].index) == (0.0, 0.0, None)
    assert out["SOL"].day_volume_usd is None


def test_ctx_funding_past_ten_percent_an_hour_is_unknown():
    meta = {"universe": [{"name": name} for name in ("A", "B", "C", "D")]}
    ctxs = [{"markPx": "1", "funding": funding} for funding in ("0.1", "-0.1", "0.1000001", "-0.1000001")]
    out = run(Info([meta, ctxs]).source().ctx(["A", "B", "C", "D"]))
    assert [out[name].funding_rate for name in "ABCD"] == [0.1, -0.1, None, None]


def test_ctx_drops_and_counts_rows_with_nothing_usable():
    meta = {"universe": [{"name": "BTC"}, {"name": "ETH"}, {"name": "SOL"}]}
    src = Info([meta, ["not a row", {"markPx": "x", "funding": None}, {"markPx": "187.32"}]]).source()
    out = run(src.ctx(["BTC", "ETH", "SOL"]))
    assert list(out) == ["SOL"] and src.dropped == {"ctx": 2}


def test_ctx_skips_delisted_and_repeated_names():
    meta = {"universe": [{"name": "SOL", "isDelisted": True}, {"name": "BTC"}, {"name": "SOL"}, {"name": "BTC"},
                         {"name": 7}, {}, "x"]}
    ctxs = [{"markPx": "1.0"}, {"markPx": "104251.0"}, {"markPx": "187.32"}, {"markPx": "2.0"},
            {"markPx": "3.0"}, {"markPx": "4.0"}, {"markPx": "5.0"}]
    out = run(Info([meta, ctxs]).source().ctx(["BTC", "SOL", "SOL"]))
    assert (out["BTC"].mark, out["SOL"].mark) == (104251.0, 187.32)


@pytest.mark.parametrize("reply", [
    {"universe": []},
    [{"universe": [{"name": "BTC"}]}],
    [{"universe": [{"name": "BTC"}, {"name": "ETH"}]}, [{"markPx": "1.0"}]],     # lengths differ: no index is safe
    [{"coins": []}, []],
    [[], []],
    [{"universe": "BTC"}, []],
    None,
], ids=repr)
def test_ctx_reply_that_does_not_line_up_is_a_feed_error(reply):
    with pytest.raises(FeedError):
        run(Info(reply).source().ctx(["BTC"]))


# --- order book -------------------------------------------------------------------------------------

def l2(bids, asks, time_ms: int = T_MS, coin: str = "BTC") -> dict:
    """An l2Book reply: levels [[bids], [asks]] of {px, sz, n}, prices as strings."""
    side = lambda levels: [{"px": str(px), "sz": str(sz), "n": 1} for px, sz in levels]   # noqa: E731
    return {"coin": coin, "time": time_ms, "levels": [side(bids), side(asks)]}


def by_figures(fine, coarse):
    """l2Book answering `fine` for full precision (nSigFigs null) and `coarse` for any aggregation."""
    return lambda body: fine if body["nSigFigs"] is None else coarse


def test_book_keeps_aggregated_depth_with_the_exact_best_prices():
    info = Info(by_figures(fixture("l2book_full"), fixture("l2book_agg")))
    src = info.source(T0 + 31)
    book = run(src.book("BTC"))
    assert info.bodies == [{"type": "l2Book", "coin": "BTC", "nSigFigs": None},
                           {"type": "l2Book", "coin": "BTC", "nSigFigs": 4}]
    assert book.bids == [(104250.0, 12.70418), (104100.0, 18.33102), (104000.0, 31.05529), (103900.0, 14.88763),
                         (103800.0, 22.4019)]
    assert book.asks == [(104251.0, 9.41175), (104400.0, 16.02874), (104500.0, 27.6613), (104600.0, 11.2448),
                         (104700.0, 19.97305)]
    assert book.spread_frac == pytest.approx(1 / 104250.5)  # the true one-dollar spread, not a 100-dollar step
    assert book.ts == pytest.approx(1797595230.123)          # the older of the two snapshots
    assert (book.symbol, book.source) == ("BTC", "hyperliquid") and src.dropped == {}


@pytest.mark.parametrize("mid, figures", [(104250.5, 4), (61000.5, 3), (3000.05, 4), (3891.45, 3), (187.325, 4),
                                          (52.005, 3)])
def test_book_aggregates_so_20_levels_reach_half_a_percent(mid, figures):
    tick = mid * 1e-6
    fine = l2([(mid - tick, 1.0)], [(mid + tick, 1.0)])
    coarse = l2([(mid - 1.0, 5.0)], [(mid + 1.0, 5.0)])
    info = Info(by_figures(fine, coarse))
    run(info.source().book("BTC"))
    assert [b["nSigFigs"] for b in info.bodies] == [None, figures]


@pytest.mark.parametrize("px, figures", [(3800.0, 4), (3800.01, 3), (1000.0, 4), (999.99, 3), (104250.5, 4),
                                         (38.0, 4), (38.001, 3), (1.0, 4)])
def test_sig_figs_at_the_boundaries(px, figures):
    assert _sig_figs(px) == figures


def test_sig_figs_is_the_finest_that_reaches_half_a_percent():
    for px in (0.0123, 0.5, 1.0, 3.8, 3.81, 9.99, 10.0, 187.3, 999.99, 1000.0, 3800.0, 3800.01, 61000.0,
               104250.5, 999999.0):
        figures = _sig_figs(px)
        exponent = Decimal(repr(px)).adjusted()
        step = lambda k: 10.0 ** (exponent - k + 1)        # noqa: E731
        assert 19 * step(figures) >= 0.005 * px * (1 - 1e-9), px       # the 20th level sits 19 steps out
        assert figures == 5 or 19 * step(figures + 1) < 0.005 * px, px  # one figure finer would fall short


def test_book_already_wide_at_full_precision_needs_one_request():
    fine = l2([(100.0, 1.0), (99.4, 2.0)], [(100.2, 1.0), (100.7, 3.0)])
    info = Info(by_figures(fine, None))
    book = run(info.source().book("BTC"))
    assert len(info.bodies) == 1
    assert book.bids == [(100.0, 1.0), (99.4, 2.0)] and book.asks == [(100.2, 1.0), (100.7, 3.0)]


def test_book_with_an_empty_side_is_returned_as_it_is():
    info = Info(by_figures(l2([(100.0, 1.0)], []), None))
    book = run(info.source().book("BTC"))
    assert len(info.bodies) == 1 and book.asks == [] and book.mid is None and book.spread_frac is None


def test_book_drops_and_counts_malformed_levels_and_sorts_best_first():
    fine = {"coin": "BTC", "time": T_MS, "levels": [
        [{"px": "97.0", "sz": "2"}, {"px": "100.0", "sz": "1"}, {"px": "abc", "sz": "1"}, {"px": "99.0", "sz": "0"},
         "level", {"px": "98.0"}, {"px": 10 ** 400, "sz": "1"}],
        [{"px": "102.5", "sz": "1"}, {"px": "101.0", "sz": "1"}, {"px": "-1", "sz": "1"},
         {"px": "102.0", "sz": "NaN"}]]}
    src = Info(by_figures(fine, None)).source()
    book = run(src.book("BTC"))
    assert book.bids == [(100.0, 1.0), (97.0, 2.0)] and book.asks == [(101.0, 1.0), (102.5, 1.0)]
    assert src.dropped == {"book": 7}


def test_book_side_whose_snapshots_disagree_keeps_the_aggregated_levels():
    # between the two requests the bids moved by more than a step: the exact best (104090) is no better than
    # the second aggregated level (104100), so that side stays as aggregated; the asks take the exact price
    fine = l2([(104090.0, 1.0)], [(104250.0, 1.0)])
    coarse = l2([(104200.0, 5.0), (104100.0, 6.0), (104000.0, 7.0)], [(104300.0, 8.0), (104400.0, 9.0)])
    book = run(Info(by_figures(fine, coarse)).source().book("BTC"))
    assert book.bids == [(104200.0, 5.0), (104100.0, 6.0), (104000.0, 7.0)]
    assert book.asks == [(104250.0, 8.0), (104400.0, 9.0)]


def test_book_side_moved_by_less_than_a_step_still_takes_the_exact_best():
    # the book fell by about a step between the two requests (live, the requests are one round trip apart):
    # the exact best bid 104350 is outside the first aggregated step [104200, 104300) but still better than
    # the second level, so it takes the first level's place with that level's size. Keeping the aggregated
    # 104200 instead would show a 151-dollar spread for a one-dollar one; the exact spread stays.
    fine = l2([(104350.0, 1.0)], [(104351.0, 2.0)])
    coarse = l2([(104200.0, 5.0), (104100.0, 6.0)], [(104300.0, 8.0), (104400.0, 9.0)])
    info = Info(by_figures(fine, coarse))
    book = run(info.source().book("BTC"))
    assert len(info.bodies) == 2
    assert book.bids == [(104350.0, 5.0), (104100.0, 6.0)]
    assert book.asks == [(104351.0, 8.0), (104400.0, 9.0)]
    assert book.spread_frac == pytest.approx(1.0 / 104350.5)


def test_book_refusal_on_the_aggregated_request_is_raised():
    info = Info(by_figures(fixture("l2book_full"), httpx.Response(429, headers={"Retry-After": "3"})))
    with pytest.raises(RateLimited) as err:
        run(info.source(T0 + 31).book("BTC"))
    assert err.value.retry_after == 3.0 and len(info.bodies) == 2


def test_book_merge_that_would_cross_falls_back_to_the_exact_book():
    fine = l2([(104050.0, 1.0)], [(104051.0, 2.0)])
    coarse = l2([(104200.0, 5.0), (104100.0, 6.0)], [(104300.0, 8.0), (104400.0, 9.0)])
    book = run(Info(by_figures(fine, coarse)).source().book("BTC"))
    assert book.bids == [(104050.0, 1.0)] and book.asks == [(104051.0, 2.0)]


@pytest.mark.parametrize("reply", [
    None, [], "book",
    {"coin": "BTC", "time": T_MS, "levels": [[]]},
    {"coin": "BTC", "time": T_MS, "levels": "x"},
    {"coin": "BTC", "time": T_MS, "levels": [[], "x"]},
    {"coin": "ETH", "time": T_MS, "levels": [[], []]},
    {"coin": "BTC", "levels": [[], []]},
    {"coin": "BTC", "time": "later", "levels": [[], []]},
    {"coin": "BTC", "time": 1_400_000_000_000, "levels": [[], []]},
    {"coin": "BTC", "time": 10 ** 400, "levels": [[], []]},
    {"coin": "BTC", "time": T_MS, "levels": [[{"px": "101.0", "sz": "1"}], [{"px": "100.0", "sz": "1"}]]},
], ids=lambda v: repr(v)[:60])
def test_book_unusable_reply_is_a_feed_error(reply):
    with pytest.raises(FeedError):
        run(Info(reply).source().book("BTC"))


# --- funding history --------------------------------------------------------------------------------

def paged(rows):
    """fundingHistory as the venue pages it: rows within [startTime, endTime], oldest first, 500 at most."""
    return lambda body: [r for r in rows if body["startTime"] <= r["time"] <= body["endTime"]][:500]


def test_funding_history_parses_rows_oldest_first():
    info = Info(paged(fixture("funding_history")))
    out = run(info.source(T0 + 30).funding_history("BTC", T0 - 3 * H, T0 + 1))
    assert out == [(1797584400076 / MS, 0.0000125, 1.0), (1797588000002 / MS, 0.0000098, 1.0),
                   (1797591600019 / MS, -0.0000031, 1.0), (1797595200105 / MS, 0.0000125, 1.0)]
    assert info.bodies[0] == {"type": "fundingHistory", "coin": "BTC", "startTime": (T0 - 3 * H) * MS,
                              "endTime": (T0 + 1) * MS - 1}
    # the second page starts just after the last row of the first, and comes back empty
    assert [b["startTime"] for b in info.bodies] == [(T0 - 3 * H) * MS, 1797595200105 + 1]


def test_funding_history_pages_past_500_rows():
    rows = [{"coin": "BTC", "fundingRate": f"{i * 1e-7:.7f}", "premium": "0.0",
             "time": (T0 - (1200 - i) * H) * MS + 7} for i in range(1200)]
    info = Info(paged(rows))
    out = run(info.source(T0).funding_history("BTC", T0 - 1200 * H, T0))
    assert [ts for ts, _, _ in out] == [r["time"] / MS for r in rows]
    assert out[0][1] == 0.0 and all(hours == 1.0 for _, _, hours in out)
    assert [b["startTime"] for b in info.bodies] == [(T0 - 1200 * H) * MS, rows[499]["time"] + 1,
                                                     rows[999]["time"] + 1, rows[-1]["time"] + 1]


def test_funding_history_keeps_the_start_and_leaves_out_the_end():
    rows = fixture("funding_history")
    out = run(Info(paged(rows)).source(T0 + 30).funding_history("BTC", 1797588000002 / MS, 1797595200105 / MS))
    assert [ts for ts, _, _ in out] == [1797588000002 / MS, 1797591600019 / MS]


def test_funding_history_drops_and_counts_malformed_rows():
    t = (T0 - H) * MS
    rows = [{"coin": "BTC", "fundingRate": "0", "time": t},                     # zero is a rate, kept as zero
            {"coin": "BTC", "fundingRate": "abc", "time": t + 1},
            {"coin": "BTC", "fundingRate": "NaN", "time": t + 2},
            {"coin": "BTC", "fundingRate": "0.5", "time": t + 3},               # 50% an hour: not a market
            {"coin": "BTC", "fundingRate": "0.0001", "time": "soon"},
            {"coin": "BTC", "fundingRate": "0.0001", "time": (T0 + H) * MS},    # an hour ahead of our clock
            {"coin": "ETH", "fundingRate": "0.0001", "time": t + 4},
            "row", None,
            {"coin": "BTC", "fundingRate": 10 ** 400, "time": t + 5},
            {"coin": "BTC", "fundingRate": "0.0001", "time": 10 ** 400},
            {"coin": "BTC", "fundingRate": "-0.00002", "time": t + 6}]
    src = Info(lambda body: rows if body["startTime"] <= t else []).source(T0)
    out = run(src.funding_history("BTC", T0 - 2 * H, T0))
    assert out == [(t / MS, 0.0, 1.0), ((t + 6) / MS, -0.00002, 1.0)]
    assert src.dropped == {"funding": len(rows) - 2}


def test_funding_history_counts_a_malformed_row_once_across_pages():
    # the bad row ends the first page: the next page starts after it, so it is read once and counted once
    t = (T0 - 10 * H) * MS
    rows = [{"coin": "BTC", "fundingRate": "0.00001", "premium": "0.0", "time": t + i * H * MS} for i in range(6)]
    rows[2]["fundingRate"] = "not a rate"
    info = Info(lambda body: [r for r in rows if body["startTime"] <= r["time"] <= body["endTime"]][:3])
    src = info.source(T0)
    out = run(src.funding_history("BTC", T0 - 11 * H, T0))
    assert [ts for ts, _, _ in out] == [r["time"] / MS for i, r in enumerate(rows) if i != 2]
    assert src.dropped == {"funding": 1}
    assert [b["startTime"] for b in info.bodies] == [(T0 - 11 * H) * MS, rows[2]["time"] + 1, rows[5]["time"] + 1]


def test_funding_history_pages_past_a_page_of_only_malformed_rows():
    # a page whose rows all fail validation still moves the cursor: the good rows after it are not lost
    t = (T0 - 10 * H) * MS
    rows = [{"coin": "BTC", "fundingRate": "bad" if i < 3 else "0.00001", "time": t + i * H * MS} for i in range(5)]
    src = Info(lambda body: [r for r in rows if body["startTime"] <= r["time"] <= body["endTime"]][:3]).source(T0)
    out = run(src.funding_history("BTC", T0 - 11 * H, T0))
    assert [ts for ts, _, _ in out] == [rows[3]["time"] / MS, rows[4]["time"] / MS]
    assert src.dropped == {"funding": 3}


def test_funding_history_stops_when_the_venue_ignores_the_start_time():
    rows = fixture("funding_history")[:2]
    info = Info(rows)                                       # the same page whatever is asked
    out = run(info.source(T0).funding_history("BTC", T0 - 4 * H, T0))
    assert len(info.bodies) == 2 and [ts for ts, _, _ in out] == [r["time"] / MS for r in rows]


def test_funding_history_empty_or_future_range_asks_nothing():
    info = Info([])
    assert run(info.source().funding_history("BTC", T0, T0)) == []
    assert run(info.source().funding_history("BTC", T0, T0 - H)) == []
    assert run(info.source().funding_history("BTC", T0 + H, T0 + 2 * H)) == []    # nothing settles ahead of now
    assert info.bodies == []


@pytest.mark.parametrize("reply", [{"rows": []}, None, "x"], ids=repr)
def test_funding_history_unexpected_reply_is_a_feed_error(reply):
    with pytest.raises(FeedError):
        run(Info(reply).source().funding_history("BTC", T0 - D, T0))


# --- trade stream -----------------------------------------------------------------------------------

class FakeWS:
    """A connected socket: records what is sent (and when, on the clock), replays `script` (messages, or
    exceptions to raise), then waits for ever. `refuse` makes a send containing that text fail."""

    def __init__(self, script=(), clock: Clock | None = None, refuse: str | None = None) -> None:
        self.script = list(script)
        self.clock = clock or Clock(T0)
        self.refuse = refuse
        self.sent: list[str] = []
        self.sent_at: list[float] = []
        self.drained = asyncio.Event()

    async def send(self, msg: str) -> None:
        if self.refuse is not None and self.refuse in msg:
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


class HandshakeRefused(Exception):
    """The shape of websockets' InvalidStatus: .response with .status_code and .body."""

    def __init__(self, status: int, body: bytes = b"") -> None:
        super().__init__(f"server rejected WebSocket connection: HTTP {status}")
        self.response = types.SimpleNamespace(status_code=status, body=body, headers={})


class ConnectionClosedOK(Exception):
    """Named like websockets' clean close: the venue ended the connection."""


def streamer(connect: FakeConnect, clock: Clock | None = None, **options) -> HyperliquidSource:
    return HyperliquidSource(refusing_http(), connect, clock or Clock(T0 + 30), **options)


def trade_row(coin: str = "ETH", side: str = "A", px="3891.4", sz="1.5", time_ms=(T0 + 20) * MS, **over) -> dict:
    row = {"coin": coin, "side": side, "px": px, "sz": sz, "time": time_ms, "hash": "HASH_1", "tid": 7,
           "users": ["USER_A", "USER_B"]}
    row.update(over)
    return row


def trades_msg(*rows) -> str:
    return json.dumps({"channel": "trades", "data": list(rows)})


ETH_TRADE = Trade(ts=T0 + 20.0, px=3891.4, sz=1.5, side="short", source="hyperliquid")


async def cancel(task: asyncio.Task) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def others() -> list[asyncio.Task]:
    return [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]


def test_stream_subscribes_per_coin_and_delivers_canonical_trades():
    async def go():
        ack = json.dumps({"channel": "subscriptionResponse",
                          "data": {"method": "subscribe", "subscription": {"type": "trades", "coin": "BTC"}}})
        hello = "Websocket connection established."           # the venue's plain-text greeting: not malformed
        ws = FakeWS([hello, ack, json.dumps(fixture("trades_ws")), json.dumps({"channel": "pong"})])
        connect = FakeConnect(ws)
        src = streamer(connect, Clock(T0 + 31))
        got = []
        task = asyncio.create_task(src.stream_trades(["BTC", "ETH", "SOL"], lambda sym, tr: got.append((sym, tr))))
        await asyncio.wait_for(ws.drained.wait(), 2)
        assert connect.urls == [WS]
        assert [json.loads(m) for m in ws.sent] == [{"method": "subscribe", "subscription": {"type": "trades", "coin": c}}
                                                    for c in ("BTC", "ETH", "SOL")]
        assert got == [("BTC", Trade(ts=1797595230.412, px=104251.0, sz=0.01523, side="long", source="hyperliquid")),
                       ("BTC", Trade(ts=1797595230.498, px=104250.0, sz=0.2, side="short", source="hyperliquid"))]
        # users, hashes and trade ids are neither delivered nor kept
        kept = repr(got) + repr(vars(src))
        assert "USER_A" not in kept and "HASH_1" not in kept and "50111" not in kept
        assert src.dropped == {} and not task.done()
        await cancel(task)
        assert connect.closed == 1 and others() == []

    run(go())


def test_stream_delivers_each_message_oldest_first():
    async def go():
        ws = FakeWS([trades_msg(trade_row(px="3", time_ms=(T0 + 22) * MS), trade_row(px="1", time_ms=(T0 + 20) * MS),
                                trade_row(px="2", time_ms=(T0 + 21) * MS))])
        got = []
        task = asyncio.create_task(streamer(FakeConnect(ws)).stream_trades(["ETH"], lambda s, t: got.append(t.px)))
        await asyncio.wait_for(ws.drained.wait(), 2)
        assert got == [1.0, 2.0, 3.0]
        await cancel(task)

    run(go())


def test_stream_skips_bad_messages_and_rows_and_keeps_going():
    async def go():
        t = (T0 + 10) * MS
        bad_rows = [
            trade_row(coin="BTC", side="X", time_ms=t),                 # unknown side
            trade_row(coin="BTC", side="B", px="NaN", time_ms=t),       # not finite
            trade_row(coin="BTC", side="B", sz="0", time_ms=t),         # zero size
            trade_row(coin="BTC", side="B", px="-1", time_ms=t),        # negative price
            trade_row(coin="BTC", side="B", time_ms=1_400_000_000_000),  # before 2017
            trade_row(coin="BTC", side="B", time_ms=(T0 + H) * MS),     # an hour ahead of our clock
            trade_row(coin="DOGE", side="B", time_ms=t),                # not subscribed
            trade_row(coin=["BTC"], side="B", time_ms=t),               # unhashable coin
            trade_row(coin="BTC", side=["B"], time_ms=t),               # unhashable side
            trade_row(coin="BTC", side="B", px=10 ** 400, time_ms=t),   # too large for a float
            trade_row(coin="BTC", side="B", time_ms=10 ** 400),
            "row", None,
        ]
        script = [
            "not json {",
            b"\xff\xfe",                                                # not UTF-8
            "[1, 2, 3]",                                                # not an object
            "[" * 100_000 + "]" * 100_000,                              # nested past the parser's limit
            json.dumps({"channel": "trades", "data": "x"}),
            trades_msg(*bad_rows),
            json.dumps({"channel": "pong"}),
            json.dumps({"channel": "subscriptionResponse", "data": {}}),
            json.dumps({"channel": "somethingNew", "data": [1]}),
            trades_msg(trade_row()).encode("utf-8"),                    # bytes are fine
        ]
        ws = FakeWS(script)
        src = streamer(FakeConnect(ws))
        got = []
        task = asyncio.create_task(src.stream_trades(["BTC", "ETH"], lambda s, tr: got.append((s, tr))))
        await asyncio.wait_for(ws.drained.wait(), 5)
        assert got == [("ETH", ETH_TRADE)]
        assert src.dropped == {"trades": 5 + len(bad_rows)}
        assert not task.done()                                          # one bad message never ends the stream
        await cancel(task)

    run(go())


def test_stream_judges_trade_times_on_the_injected_clock():
    async def go():
        rows = [trade_row(time_ms=(FAR + 300) * MS),               # five minutes ahead of us: still plausible
                trade_row(time_ms=(FAR + 300) * MS + 1)]           # one millisecond more: a bad row
        ws = FakeWS([trades_msg(*rows)], Clock(FAR))
        src = streamer(FakeConnect(ws), Clock(FAR))
        got = []
        task = asyncio.create_task(src.stream_trades(["ETH"], lambda s, tr: got.append(tr.ts)))
        await asyncio.wait_for(ws.drained.wait(), 2)
        assert got == [FAR + 300.0] and src.dropped == {"trades": 1}
        await cancel(task)

    run(go())


def test_stream_keeps_a_venue_error_only_as_clean_plain_text():
    async def go():
        ws = FakeWS([json.dumps({"channel": "error", "data": "\x1b[31mInvalid subscription\x00" + "x" * 500}),
                     trades_msg(trade_row())])
        src = streamer(FakeConnect(ws))
        got = []
        task = asyncio.create_task(src.stream_trades(["ETH"], lambda s, tr: got.append(tr)))
        await asyncio.wait_for(ws.drained.wait(), 2)
        assert "Invalid subscription" in src.notice and len(src.notice) <= 200
        assert all(ord(ch) >= 32 and ch != "\x7f" for ch in src.notice)
        assert got == [ETH_TRADE] and src.dropped == {}
        await cancel(task)
        ws = FakeWS([json.dumps({"channel": "error", "data": {"nested": [[["deep"]]]}})])
        src = streamer(FakeConnect(ws))
        task = asyncio.create_task(src.stream_trades(["ETH"], lambda s, tr: None))
        await asyncio.wait_for(ws.drained.wait(), 2)
        assert src.notice and "nested" not in src.notice
        await cancel(task)

    run(go())


def test_stream_silence_is_a_feed_error():
    async def go():
        ws = FakeWS([trades_msg(trade_row())])
        got = []
        src = streamer(FakeConnect(ws), silence_s=0.05)
        with pytest.raises(FeedError, match="no message") as err:
            await asyncio.wait_for(src.stream_trades(["ETH"], lambda s, tr: got.append(tr)), 5)
        assert type(err.value) is FeedError
        assert got == [ETH_TRADE]                                       # what came before the silence was delivered
        assert others() == []                                           # the pinger did not outlive the stream

    run(go())


def test_stream_pings_every_30_seconds_on_the_injected_sleep():
    async def go():
        clock = Clock(T0)
        ws = FakeWS([trades_msg(trade_row())], clock)
        sleeps: list[float] = []
        parked = asyncio.Event()

        async def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) > 3:
                parked.set()
                await asyncio.Event().wait()
            clock.now += seconds
            await asyncio.sleep(0)

        src = streamer(FakeConnect(ws), clock, sleep=sleep)
        got = []
        task = asyncio.create_task(src.stream_trades(["BTC", "ETH"], lambda s, tr: got.append(tr)))
        await asyncio.wait_for(parked.wait(), 2)
        assert [json.loads(m) for m in ws.sent[2:]] == [{"method": "ping"}] * 3
        assert ws.sent_at[2:] == [T0 + 30, T0 + 60, T0 + 90]
        assert sleeps == [30.0] * 4 and got == [ETH_TRADE]
        await cancel(task)
        assert others() == []

    run(go())


def test_stream_ping_interval_is_an_option():
    async def go():
        sleeps: list[float] = []
        parked = asyncio.Event()

        async def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            parked.set()
            await asyncio.Event().wait()

        ws = FakeWS()
        task = asyncio.create_task(streamer(FakeConnect(ws), ping_s=10, sleep=sleep).stream_trades(["BTC"], print))
        await asyncio.wait_for(parked.wait(), 2)
        assert sleeps == [10.0]
        await cancel(task)

    run(go())


def test_stream_ends_when_a_ping_cannot_be_sent():
    async def go():
        async def sleep(seconds: float) -> None:
            await asyncio.sleep(0)

        ws = FakeWS([trades_msg(trade_row())] * 6, refuse="ping")
        src = streamer(FakeConnect(ws), silence_s=0.5, sleep=sleep)
        with pytest.raises(FeedError, match="ConnectionResetError"):
            await asyncio.wait_for(src.stream_trades(["ETH"], lambda s, tr: None), 5)
        assert others() == []

    run(go())


@pytest.mark.parametrize("status, body, kind", [
    (451, b"", Blocked),
    (403, b"The Amazon CloudFront distribution is configured to block access from your country.", Blocked),
    (429, b"", RateLimited),
    (500, b"", FeedError),
], ids=["451", "geo-403", "429", "500"])
def test_stream_refused_handshake_maps_to_the_feed_errors(status, body, kind):
    connect = FakeConnect(refuse=HandshakeRefused(status, body))
    with pytest.raises(FeedError) as err:
        run(streamer(connect).stream_trades(["BTC"], lambda s, tr: None))
    assert type(err.value) is kind and connect.urls == [WS]


def test_stream_closed_by_the_venue_is_a_feed_error_never_a_return():
    async def go():
        ws = FakeWS([trades_msg(trade_row()), ConnectionClosedOK("received 1000 (OK)")])
        got = []
        with pytest.raises(FeedError, match="ConnectionClosedOK"):
            await asyncio.wait_for(streamer(FakeConnect(ws)).stream_trades(["ETH"], lambda s, tr: got.append(tr)), 5)
        assert got == [ETH_TRADE]

    run(go())


class SwallowingConnect(FakeConnect):
    """A connection whose close swallows the error that ended it."""

    @contextlib.asynccontextmanager
    async def _session(self):
        try:
            yield self.ws
        except Exception:
            pass


def test_stream_never_returns_normally_even_when_the_connection_swallows_the_error():
    ws = FakeWS([ConnectionClosedOK("received 1000 (OK)")])
    with pytest.raises(FeedError, match="ended"):
        run(streamer(SwallowingConnect(ws)).stream_trades(["BTC"], print))


def test_stream_subscription_that_cannot_be_sent_is_a_feed_error():
    connect = FakeConnect(FakeWS(refuse="subscribe"))
    with pytest.raises(FeedError, match="ConnectionResetError"):
        run(streamer(connect).stream_trades(["BTC"], print))
    assert connect.closed == 1


def test_stream_connect_failure_is_a_feed_error():
    with pytest.raises(FeedError, match="network is unreachable"):
        run(streamer(FakeConnect(refuse=OSError("network is unreachable"))).stream_trades(["BTC"], print))


def test_stream_callback_errors_reach_the_caller_unchanged():
    def on_trade(symbol, trade):
        raise RuntimeError("the sink broke")

    async def go():
        ws = FakeWS([trades_msg(trade_row())])
        with pytest.raises(RuntimeError, match="the sink broke"):
            await asyncio.wait_for(streamer(FakeConnect(ws)).stream_trades(["ETH"], on_trade), 5)

    run(go())


@pytest.mark.parametrize("symbols", [[], ["BTC", None], ["BTC", ""], ["BTC/USD"], [7]], ids=repr)
def test_stream_refuses_unusable_symbols_before_connecting(symbols):
    connect = FakeConnect(FakeWS())
    with pytest.raises(ValueError):
        run(streamer(connect).stream_trades(symbols, print))
    assert connect.urls == []


def test_stream_takes_a_single_symbol_string_and_subscribes_once_per_coin():
    async def go():
        for symbols in ("BTC", ["BTC", "BTC"]):
            ws = FakeWS()
            task = asyncio.create_task(streamer(FakeConnect(ws)).stream_trades(symbols, print))
            await asyncio.wait_for(ws.drained.wait(), 2)
            assert [json.loads(m)["subscription"]["coin"] for m in ws.sent] == ["BTC"]
            await cancel(task)

    run(go())


# --- fixtures ---------------------------------------------------------------------------------------

def test_fixtures_carry_placeholders_and_no_ids():
    base58 = set(string.digits + string.ascii_letters) - set("0OIl")
    names = sorted(p.name for p in FIXTURES.glob("perps_hyperliquid_*.json"))
    assert names == [f"perps_hyperliquid_{n}.json" for n in
                     ("candles", "funding_history", "l2book_agg", "l2book_full", "meta_and_asset_ctxs", "trades_ws")]
    for name in names:
        text = (FIXTURES / name).read_text(encoding="utf-8")
        json.loads(text)
        assert not [t for t in re.findall(r"[A-Za-z0-9]+", text) if len(t) >= 32 and set(t) <= base58], name
        assert not re.search(r"0x[0-9a-fA-F]{40}", text), name
    trades = fixture("trades_ws")["data"]
    assert {user for row in trades for user in row["users"]} == {"USER_A", "USER_B"}
    assert {row["hash"] for row in trades} == {"HASH_1", "HASH_2"}
