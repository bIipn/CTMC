"""Binance USD-M futures source (docs/PERPS_SPEC.md 6.14).

Candles, aggregate trades, market context, order book, funding history and liquidations for BTCUSDT,
ETHUSDT and SOLUSDT, handed to the hub with the canonical symbols BTC, ETH and SOL. Public market data
only: no key, no signature, no order endpoint.

From a restricted region (seen from a US location in December 2026) the REST API answers HTTP 451 ("Service
unavailable from a restricted location"), while the websocket accepts the connection, even acknowledges a
subscription, and then sends nothing at all. Both become Blocked, so the hub can skip Binance for the run
and fall back to Hyperliquid: REST by its status, and every stream by one REST ping before it connects.
HTTP 403 is Binance's documented WAF limit, a rate limit (RateLimited), unless its body names a restricted
region the way a CloudFront geo-block page does ("... block access from your country"): that one is Blocked.

Everything the venue sends is untrusted. Rows that fail validation (finite, positive prices and sizes,
timestamps that are plausible on our injected clock) are dropped and counted in `dropped`; one bad
message never ends a stream.

Venue options (keyword-only): `rest_url` and `ws_url` (https:// and wss:// base URLs, for when Binance
moves its hosts) and `depth_limit` (levels per side of the order book snapshot).
"""
from __future__ import annotations

import asyncio
import bisect
import json
import math
import time
from datetime import datetime, timezone
from typing import Any, Callable, Sequence

import httpx

from ctmc.perps.feeds.base import (MAX_FUTURE_S, BaseSource, Blocked, Connect, FeedError, OnLiquidation, OnTrade,
                                   RateLimited, _retry_after_header, classify_http, clean_text, nonneg, num, pos,
                                   raise_for, sane_ts, ts_seconds, valid_bar, ws_error)
from ctmc.perps.models import SYMBOLS, TF_SECONDS, Bar, BookSnapshot, Liquidation, MarketCtx, Trade

REST_URL = "https://fapi.binance.com"
WS_URL = "wss://fstream.binance.com"
VENUE: dict[str, str] = {symbol: f"{symbol}USDT" for symbol in SYMBOLS}     # canonical -> Binance symbol
CANONICAL: dict[str, str] = {venue: symbol for symbol, venue in VENUE.items()}
# Native kline intervals we serve. Binance has others (3m, 2h, ...) but the desk uses none of them, and
# 10m is resampled by the engine from 5m so a bar always says which venue built it.
INTERVALS: frozenset[str] = frozenset({"1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w", "1M"})
KLINE_LIMIT = 1500                 # the largest klines page Binance serves
FUNDING_LIMIT = 1000               # the largest fundingRate page
DEPTH_LIMITS = (5, 10, 20, 50, 100, 500, 1000)   # the snapshot sizes /fapi/v1/depth accepts
DEFAULT_DEPTH = 1000
DEFAULT_FUNDING_H = 8.0            # fundingInfo lists only symbols whose interval is not the default 8 h
FUNDING_HOURS = (1, 2, 4, 8)       # intervals Binance uses; a spacing of anything else is not an interval
FUNDING_INFO_TTL_S = 3600.0        # intervals change rarely; nextFundingTime catches a change sooner
FUNDING_INFO_RETRY_S = 60.0        # at most one fundingInfo request a minute, after a failure or a refresh
FUNDING_LOOKBACK_S = 8 * 3600 + 60     # one settlement before `start` gives the first row its interval
MAX_RATE = 1.0                     # |rate| at or above 100% per interval is not a funding rate
MAX_BODY = 4_000_000               # bytes; the largest real answer (1500 klines) is about 250 KB
WAF_BACKOFF_S = 120.0              # a WAF 403 without Retry-After: Binance's shortest automated ban is 2 minutes
REFUSAL_BODY = 4096                # bytes of a 403's body read to tell a geo-block page from the WAF limit
PING_PATH = "/fapi/v1/ping"        # weight 1: asked before each stream connects (see _region_check)
MAX_MESSAGE = 262_144              # characters; real stream messages are a few hundred
MAX_EVENTS = 1000                  # events read from one liquidation message
MAX_URL = 200
_MONDAY = 4 * 86400                # 1970-01-05 was a Monday: Binance weeks open Monday 00:00 UTC
_MONTH_MS = 28 * 86400 * 1000      # the shortest month, so a page cap never undercounts monthly bars
_HOUR_MS = 3600 * 1000             # the shortest funding interval


class BinanceSource(BaseSource):
    """Binance USD-M perpetuals, public endpoints only (spec 6.14: the default bar venue).

    REST answers that cannot be used raise Blocked (HTTP 451, or a 403 whose body names a restricted region),
    RateLimited (429, 418 and the WAF's 403, with the venue's Retry-After) or FeedError; streams run until
    cancelled and raise the same errors."""

    name = "binance"
    kinds = frozenset({"candles", "trades", "ctx", "book", "funding", "liquidations"})
    rest_reach_s = 30 * 86400.0        # how far back we page 1m bars: the practical limit we use

    def __init__(self, http: httpx.AsyncClient, connect: Connect | None = None, clock=time.time, *,
                 silence_s: float = 60.0, **venue_options: Any) -> None:
        super().__init__(http, connect, clock)
        if (isinstance(silence_s, bool) or not isinstance(silence_s, (int, float))
                or num(silence_s) is None or silence_s <= 0):      # num: an int too large for a float is None
            raise ValueError(f"silence_s must be a positive number of seconds, not {silence_s!r}")
        self.silence_s = float(silence_s)
        options = dict(venue_options)
        self.rest_url = _base_url(options.pop("rest_url", REST_URL), "https://", "rest_url")
        self.ws_url = _base_url(options.pop("ws_url", WS_URL), "wss://", "ws_url")
        depth = options.pop("depth_limit", DEFAULT_DEPTH)
        if isinstance(depth, bool) or not isinstance(depth, int) or depth not in DEPTH_LIMITS:
            raise ValueError(f"depth_limit must be one of {DEPTH_LIMITS}, not {depth!r}")
        # 1000 by default: book_imbalance reads sizes within +-0.5% of mid and Binance REST cannot
        # aggregate levels, so only the deepest snapshot comes near that span.
        self.depth_limit = depth
        if options:
            raise TypeError(f"BinanceSource got unknown options: {', '.join(sorted(options))}")
        self._funding_info: dict[str, float | None] | None = None   # venue symbol -> hours (None: malformed)
        self._funding_info_due = -math.inf
        self._funding_info_retry = -math.inf
        self._funding_lock = asyncio.Lock()

    # ------------------------------------------------------------------ REST

    async def _get(self, path: str, params: dict[str, Any]) -> Any:
        """GET one public endpoint and parse its JSON; anything unusable becomes Blocked, RateLimited
        or FeedError, so the hub's backoff sees one kind of failure.

        The body is streamed and read only up to MAX_BODY, so an oversized or endless answer is refused
        without first filling the small machine's memory. A refusal is judged by its status and headers,
        except a 403, whose first REFUSAL_BODY bytes tell a geo-block page from the WAF limit."""
        try:
            async with self.http.stream("GET", self.rest_url + path, params=params) as resp:
                if resp.status_code == 403:
                    raise _refused_403(self.name, resp.headers, await _refusal_text(resp))
                raise_for(resp, self.name)
                body, whole = await _read_upto(resp, MAX_BODY)
        except httpx.HTTPError as exc:
            raise FeedError(f"{self.name}: {clean_text(type(exc).__name__)}: {clean_text(exc)}") from exc
        if not whole:
            raise FeedError(f"{self.name}: the answer from {path} is too large (over {MAX_BODY} bytes)")
        try:
            return json.loads(body, parse_int=_json_int)
        except (ValueError, RecursionError) as exc:
            raise FeedError(f"{self.name}: the answer from {path} is not JSON") from exc

    async def _pages(self, path: str, params: dict[str, Any], lo: int, hi: int, step_ms: int, limit: int,
                     time_of: Callable[[Any], int | None], keep: Callable[[list], None], what: str) -> None:
        """Page [lo, hi] (ms, both inclusive) by time; each page starts 1 ms after the newest row so far.

        Only rows inside the window still to fetch move the cursor: one corrupt time far outside it costs
        that row (dropped and counted by `keep`), never the rest of the range, which would otherwise
        vanish without an error and reach the hub as empty minutes. A short page ends it, and so does a
        full page lying wholly past `hi` (a server that ignores endTime has covered the range). A full
        page without progress, or more pages than a well-behaved server needs for the range (plus
        slack), is a FeedError: a broken server must not keep us looping."""
        if hi < lo:
            return                                        # a range inside one millisecond holds no row
        cursor = lo
        for _ in range(-(-((hi - lo) // step_ms + 1) // limit) + 2):
            rows = await self._get(path, {**params, "startTime": cursor, "endTime": hi, "limit": limit})
            if not isinstance(rows, list):
                raise FeedError(f"{self.name}: the {what} answer is not a list of rows")
            keep(rows)
            if len(rows) < limit:
                return
            times = [t for t in map(time_of, rows) if t is not None]
            ahead = [t for t in times if cursor <= t <= hi]
            if not ahead:
                if times and min(times) > hi:
                    return                                # served past the end: nothing left to fetch
                raise FeedError(f"{self.name}: {what} paging made no progress")
            cursor = max(ahead) + 1
            if cursor > hi:
                return
        raise FeedError(f"{self.name}: {what} paging did not finish")

    async def candles(self, symbol: str, tf: str, start: float, end: float) -> list[Bar]:
        """Closed bars with open time in [start, end), oldest first, one per open time.

        Only bars whose close time has passed on our clock: the bar still forming is left for a later
        call, so a caller never sees a bar that can still change. Native intervals only (1m 5m 15m 30m
        1h 4h 1d, plus 1w and 1M); anything else is a ValueError. Kline index 9 (taker-buy base volume)
        becomes buy_v and index 8 (trade count) n; values we cannot trust there become None."""
        venue, interval = _venue(symbol), _interval(tf)
        lo_s, hi_s = _span(start, end)
        now = self.clock()
        stop = min(hi_s, now)
        if stop <= lo_s:
            return []
        bars: dict[int, Bar] = {}

        def keep(rows: list) -> None:
            for row in rows:
                bar = self._kline(row, tf, now)
                if bar is not None and lo_s <= bar.t < hi_s:
                    bars.setdefault(bar.t, bar)          # overlapping pages: the first answer wins

        step = _MONTH_MS if tf == "1M" else TF_SECONDS[tf] * 1000
        await self._pages("/fapi/v1/klines", {"symbol": venue, "interval": interval},
                          math.ceil(lo_s * 1000), math.ceil(stop * 1000) - 1, step, KLINE_LIMIT,
                          _kline_ms, keep, "candle")
        return [bars[t] for t in sorted(bars)]

    def _kline(self, row: Any, tf: str, now: float) -> Bar | None:
        """One kline row as a closed Bar; None for the forming bar and for a malformed row (counted)."""
        if not isinstance(row, (list, tuple)) or len(row) < 7:
            return self._bad("candles")
        open_ms, close_ms = num(row[0]), num(row[6])
        if open_ms is None or close_ms is None or open_ms % 1000:
            return self._bad("candles")
        t = int(open_ms // 1000)
        end = _period_end(t, tf) if sane_ts(t, now) else None
        if end is None or abs(close_ms + 1 - end * 1000) > 1000:      # Binance closes at end - 1 ms
            return self._bad("candles")
        if now < end:
            return None                                   # still forming: not malformed, just not yet
        o, h, l, c, v = (num(x) for x in row[1:6])
        if o is None or h is None or l is None or c is None or v is None:
            return self._bad("candles")
        bar = Bar(t, o, h, l, c, v, buy_v=_taker_buy(row, v), n=_trade_count(row), closed=True, src=self.name)
        return bar if valid_bar(bar) else self._bad("candles")

    async def ctx(self, symbols: Sequence[str]) -> dict[str, MarketCtx]:
        """Mark, index, the funding rate accruing now with its interval, and open interest, per symbol.

        One premiumIndex and one openInterest call per symbol: the all-symbols premiumIndex answer is
        well over 100 KB per poll, every 15 s, for the three rows we use. The interval comes
        from fundingInfo, which lists only symbols with a non-default interval (absent means 8 h); it is
        cached for an hour and refreshed early when nextFundingTime stops fitting it. A symbol whose
        premium row is malformed is left out (counted) rather than reported with guessed numbers."""
        out: dict[str, MarketCtx] = {}
        for symbol, venue in _pairs(symbols).items():
            row = _pick(await self._get("/fapi/v1/premiumIndex", {"symbol": venue}), venue, self.name)
            now = self.clock()
            ts = ts_seconds(row.get("time")) if isinstance(row, dict) else None
            mark = pos(row.get("markPrice")) if isinstance(row, dict) else None
            if not isinstance(row, dict) or row.get("symbol") != venue or not sane_ts(ts, now) or mark is None:
                self.drop("ctx")
                continue
            rate = num(row.get("lastFundingRate"))
            if rate is not None and abs(rate) >= MAX_RATE:
                rate = None
            next_ts = ts_seconds(row.get("nextFundingTime"))
            if next_ts is not None and not ts - 60.0 <= next_ts <= ts + 86400.0 + 60.0:
                next_ts = None                            # implausible: no cross-check rather than a bad one
            hours = await self._interval_hours(venue, next_ts, ts)
            out[symbol] = MarketCtx(symbol, ts, self.name, mark=mark, index=pos(row.get("indexPrice")),
                                    funding_rate=rate, funding_interval_h=hours,
                                    open_interest=await self._open_interest(venue))
        return out

    async def _interval_hours(self, venue: str, next_ts: float | None, ts: float) -> float | None:
        """Funding interval in hours from fundingInfo, cross-checked with nextFundingTime.

        A next funding time that does not fit the cached interval means the interval changed: refresh
        (at most once a minute). If the fresh answer still disagrees, the interval is unknown (None),
        because two venue answers that contradict each other cannot both be used."""
        hours = _hours(await self._load_funding_info(), venue)
        if hours is None or next_ts is None or _fits(next_ts, hours, ts):
            return hours
        hours = _hours(await self._load_funding_info(force=True), venue)
        return hours if hours is not None and _fits(next_ts, hours, ts) else None

    async def _load_funding_info(self, force: bool = False) -> dict[str, float | None] | None:
        """fundingInfo for our symbols, cached; on failure the last good answer, or None (unknown)."""
        async with self._funding_lock:
            now = self.clock()
            fresh = self._funding_info is not None and now < self._funding_info_due
            if (fresh and not force) or now < self._funding_info_retry:
                return self._funding_info
            self._funding_info_retry = now + FUNDING_INFO_RETRY_S
            try:
                rows = await self._get("/fapi/v1/fundingInfo", {})
            except FeedError:
                return self._funding_info
            if not isinstance(rows, list):
                return self._funding_info
            found: dict[str, float | None] = {}
            for row in rows:
                venue = row.get("symbol") if isinstance(row, dict) else None
                if not isinstance(venue, str) or venue not in CANONICAL or venue in found:
                    continue                              # other markets are none of our business
                hours = pos(row.get("fundingIntervalHours"))
                if hours is None or hours > 24:
                    self.drop("ctx")
                    hours = None                          # listed but unreadable: unknown, not 8 h
                found[venue] = hours
            self._funding_info, self._funding_info_due = found, now + FUNDING_INFO_TTL_S
            return found

    async def _open_interest(self, venue: str) -> float | None:
        """Open interest in base units; None (counted) when the answer is malformed. Zero counts as
        malformed: these markets never have none, and oi_change_1h divides by it."""
        row = await self._get("/fapi/v1/openInterest", {"symbol": venue})
        if (not isinstance(row, dict) or row.get("symbol") != venue
                or not sane_ts(ts_seconds(row.get("time")), self.clock())):
            return self._bad("ctx")
        oi = pos(row.get("openInterest"))
        return oi if oi is not None else self._bad("ctx")

    async def book(self, symbol: str) -> BookSnapshot:
        """The top `depth_limit` levels per side, best first, timed by the venue's event time.

        A malformed or out-of-order level is dropped (counted); a crossed or locked book, or one with
        no usable time, is a FeedError: no level of it can be trusted."""
        venue = _venue(symbol)
        data = await self._get("/fapi/v1/depth", {"symbol": venue, "limit": self.depth_limit})
        if not (isinstance(data, dict) and isinstance(data.get("bids"), list)
                and isinstance(data.get("asks"), list)):
            raise FeedError(f"{self.name}: the order book answer has no bid and ask lists")
        now = self.clock()
        ts = next((t for t in (ts_seconds(data.get("E")), ts_seconds(data.get("T"))) if sane_ts(t, now)), None)
        if ts is None:
            raise FeedError(f"{self.name}: the order book answer has no usable time")
        bids, asks = self._levels(data["bids"], descending=True), self._levels(data["asks"], descending=False)
        if bids and asks and bids[0][0] >= asks[0][0]:
            raise FeedError(f"{self.name}: the order book is crossed (best bid {bids[0][0]:g}, "
                            f"best ask {asks[0][0]:g})")
        return BookSnapshot(symbol, ts, self.name, bids, asks)

    def _levels(self, rows: list, descending: bool) -> list[tuple[float, float]]:
        out: list[tuple[float, float]] = []
        for row in rows[: self.depth_limit]:
            px = pos(row[0]) if isinstance(row, (list, tuple)) and len(row) >= 2 else None
            sz = pos(row[1]) if px is not None else None
            if px is None or sz is None or (out and (px >= out[-1][0] if descending else px <= out[-1][0])):
                self.drop("book")
                continue
            out.append((px, sz))
        return out

    async def funding_history(self, symbol: str, start: float, end: float) -> list[tuple[float, float, float]]:
        """Settled funding as (ts, rate, interval_h) with ts in [start, end), oldest first.

        A row's interval is its spacing to the settlement before it (one row before `start` is fetched
        for the first), because a rate paid at a settlement covers the time since the last one and
        Binance changes intervals over time. Where the spacing is no Binance interval, or a row we could
        not use lies inside it (the gap then spans two settlements, and reading it as one interval would
        halve that rate's 8 h cost), today's interval from fundingInfo is used; a row with no known
        interval is dropped (counted), never guessed."""
        venue = _venue(symbol)
        lo_s, hi_s = _span(start, end)
        now = self.clock()
        stop = min(hi_s, now + MAX_FUTURE_S)
        if stop <= lo_s:
            return []
        rates: dict[float, float] = {}
        holes: set[float] = set()          # plausible times of rows we could not use
        unsure: set[float] = set()         # good rows that came right after an unusable row with no such time

        def keep(rows: list) -> None:
            after_bad = False
            for row in rows:
                parsed = self._funding_row(row, venue, now)
                if parsed is None:
                    t = ts_seconds(row.get("fundingTime")) if isinstance(row, dict) else None
                    if sane_ts(t, now):
                        holes.add(t)
                    else:
                        after_bad = True          # answers come oldest first, so it sat right here
                    continue
                if parsed[0] not in rates:        # overlapping pages: the first answer wins
                    rates[parsed[0]] = parsed[1]
                    if after_bad:
                        unsure.add(parsed[0])
                after_bad = False

        await self._pages("/fapi/v1/fundingRate", {"symbol": venue},
                          math.floor((lo_s - FUNDING_LOOKBACK_S) * 1000), math.ceil(stop * 1000) - 1,
                          _HOUR_MS, FUNDING_LIMIT, _funding_ms, keep, "funding")
        gaps = sorted(holes.difference(rates))    # a hole at a good row's own time is that row, served badly once
        out: list[tuple[float, float, float]] = []
        prev: float | None = None
        for ts in sorted(rates):
            spaced = prev is not None and ts not in unsure and not _inside(gaps, prev, ts)
            hours = _spacing_hours(ts - prev) if spaced else None
            prev = ts
            if not lo_s <= ts < hi_s:
                continue                                  # the lookback row only gives the spacing
            if hours is None:
                hours = _hours(await self._load_funding_info(), venue)
            if hours is None:
                self.drop("funding")
                continue
            out.append((ts, rates[ts], hours))
        return out

    def _funding_row(self, row: Any, venue: str, now: float) -> tuple[float, float] | None:
        if not isinstance(row, dict) or row.get("symbol") != venue:
            return self._bad("funding")
        ts, rate = ts_seconds(row.get("fundingTime")), num(row.get("fundingRate"))
        if not sane_ts(ts, now) or rate is None or abs(rate) >= MAX_RATE:
            return self._bad("funding")
        return ts, rate

    # ------------------------------------------------------------------ streams

    async def stream_trades(self, symbols: Sequence[str], on_trade: OnTrade) -> None:
        """Every aggregate trade of the symbols from one combined stream, until cancelled.

        `m` true means the buyer was the maker, so the taker sold: side "short"; otherwise "long".
        Binance's server sends a ping every few minutes and the websockets client answers it by itself,
        so keeping the connection alive needs no client message. A connection silent for `silence_s`
        is still treated as dead (FeedError) so the hub reconnects; Binance also ends every connection
        after 24 hours, which surfaces the same way."""
        wanted = _wanted(symbols)
        url = f"{self.ws_url}/stream?streams=" + "/".join(f"{venue.lower()}@aggTrade" for venue in wanted)
        await self._region_check()
        await self._stream(url, "trade messages", lambda raw, now: self._agg_trade(raw, wanted, now),
                           lambda item: on_trade(*item))

    async def stream_liquidations(self, symbols: Sequence[str], on_liq: OnLiquidation) -> None:
        """Forced closes on the symbols from the all-market stream, until cancelled.

        Binance sends at most one liquidation per symbol per second (the latest of that second), so
        totals built from this stream are a floor, never the full amount; reports must say so.
        `o.S` "SELL" is a forced sell, so a long was liquidated; "BUY" means a short was. Other markets
        are skipped without counting them as bad rows. Keepalive and silence work as in stream_trades."""
        wanted = _wanted(symbols)
        await self._region_check()
        await self._stream(f"{self.ws_url}/ws/!forceOrder@arr", "liquidation messages",
                           lambda raw, now: self._force_orders(raw, wanted, now), on_liq)

    async def _region_check(self) -> None:
        """One REST ping before a stream connects. From a restricted region Binance's websocket accepts the
        connection and then stays silent, which would read as a quiet market and a reconnect every
        `silence_s`, forever; its REST says why (HTTP 451). Only that answer, Blocked, stops the stream: any
        other failure (a timeout, the WAF limit, a 5xx) lets it try anyway, as the websocket may well work
        while REST does not."""
        try:
            await self._get(PING_PATH, {})
        except Blocked:
            raise
        except Exception:
            pass

    async def _stream(self, url: str, what: str, parse: Callable[[Any, float], list],
                      deliver: Callable[[Any], None]) -> None:
        """Read one websocket until it fails. Handshake and socket errors become Blocked, RateLimited
        or FeedError (a 403 handshake is read as over REST, unless our own proxy refused);
        `silence_s` without a message is a FeedError; an exception raised by the callback is the
        caller's own bug and passes through unchanged instead of posing as a feed failure."""
        sink_error: BaseException | None = None
        try:
            async with self.connect(url) as ws:
                while True:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=self.silence_s)
                    except TimeoutError:
                        raise FeedError(f"{self.name}: no {what} for {self.silence_s:g} s, so the connection "
                                        "is treated as dead") from None
                    for item in parse(raw, self.clock()):
                        try:
                            deliver(item)
                        except Exception as exc:
                            sink_error = exc
                            raise
        except FeedError:
            raise
        except Exception as exc:
            if exc is sink_error:
                raise
            if _status(exc) == 403 and not _from_proxy(exc):
                raise _refused_403(self.name, _headers(exc), _body_text(exc)) from exc
            raise ws_error(exc, self.name) from exc

    def _agg_trade(self, raw: Any, wanted: dict[str, str], now: float) -> list[tuple[str, Trade]]:
        """One combined-stream message as [(symbol, Trade)]; [] with the message counted when bad.
        Trade ids and every other field are ignored and never stored."""
        message = _decode(raw)
        data = message.get("data", message) if isinstance(message, dict) else None
        if not isinstance(data, dict) or data.get("e") != "aggTrade":
            return self._bad_list("trades")
        venue = data.get("s")
        stream = message.get("stream") if data is not message else None
        if (not isinstance(venue, str) or venue not in wanted
                or (stream is not None and (not isinstance(stream, str)
                                            or stream.lower() != f"{venue.lower()}@aggtrade"))):
            return self._bad_list("trades")
        px, sz, ts, maker = pos(data.get("p")), pos(data.get("q")), ts_seconds(data.get("T")), data.get("m")
        if px is None or sz is None or not sane_ts(ts, now) or not isinstance(maker, bool):
            return self._bad_list("trades")
        return [(wanted[venue], Trade(ts, px, sz, "short" if maker else "long", self.name))]

    def _force_orders(self, raw: Any, wanted: dict[str, str], now: float) -> list[Liquidation]:
        """One forceOrder message (a single event, a list of them, or a combined-stream envelope)."""
        message = _decode(raw)
        events = message if isinstance(message, list) else [message]
        if len(events) > MAX_EVENTS:
            self.drop("liquidations", len(events) - MAX_EVENTS)
            events = events[:MAX_EVENTS]
        out: list[Liquidation] = []
        for event in events:
            if isinstance(event, dict) and isinstance(event.get("data"), dict):
                event = event["data"]
            liq = self._force_order(event, wanted, now)
            if liq is not None:
                out.append(liq)
        return out

    def _force_order(self, event: Any, wanted: dict[str, str], now: float) -> Liquidation | None:
        if not isinstance(event, dict) or event.get("e") != "forceOrder" or not isinstance(event.get("o"), dict):
            return self._bad("liquidations")
        order = event["o"]
        venue = order.get("s")
        if not isinstance(venue, str):
            return self._bad("liquidations")
        if venue not in wanted:
            return None                                   # another market, or one not asked for
        raw_side = order.get("S")
        side = "long" if raw_side == "SELL" else "short" if raw_side == "BUY" else None
        px = pos(order.get("ap")) or pos(order.get("p"))      # average fill price, else the order price
        # The filled size `z` when the venue sends one, else the order size `q`. A `z` that is present but
        # unreadable is a bad row, never replaced by `q`: the order can be far larger than what filled,
        # and these totals are promised to be a floor.
        sz = nonneg(order["z"]) if "z" in order else pos(order.get("q"))
        ts = ts_seconds(order.get("T"))
        if side is None or px is None or sz is None or not sane_ts(ts, now):
            return self._bad("liquidations")
        if sz == 0:
            return None                                   # nothing filled: no liquidation to report
        return Liquidation(wanted[venue], ts, self.name, side, px, sz)

    def _bad(self, kind: str) -> None:
        self.drop(kind)
        return None

    def _bad_list(self, kind: str) -> list:
        self.drop(kind)
        return []


# ---------------------------------------------------------------------- helpers

def _base_url(value: Any, scheme: str, option: str) -> str:
    if (not isinstance(value, str) or not value.startswith(scheme) or len(value) > MAX_URL
            or not value[len(scheme):].strip("/") or any(ch.isspace() or not ch.isprintable() for ch in value)):
        raise ValueError(f"{option} must be a {scheme} URL of at most {MAX_URL} characters")
    return value.rstrip("/")


def _venue(symbol: Any) -> str:
    if not isinstance(symbol, str) or symbol not in VENUE:
        raise ValueError(f"binance: unknown symbol {symbol!r}; expected one of {', '.join(SYMBOLS)}")
    return VENUE[symbol]


def _interval(tf: Any) -> str:
    if not isinstance(tf, str) or tf not in INTERVALS:
        raise ValueError(f"binance: {tf!r} is not a native interval; expected one of {', '.join(sorted(INTERVALS))}")
    return tf


def _span(start: Any, end: Any) -> tuple[float, float]:
    for value in (start, end):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or num(value) is None:
            raise ValueError(f"start and end must be finite epoch seconds, not {value!r}")
    return float(start), float(end)


def _pairs(symbols: Any) -> dict[str, str]:
    """canonical -> venue symbol in SYMBOLS order without repeats; ValueError for an unknown symbol."""
    try:
        asked = [symbols] if isinstance(symbols, str) else list(symbols)
    except TypeError:
        raise ValueError(f"binance: symbols must be a list of names, not {type(symbols).__name__}") from None
    for symbol in asked:
        _venue(symbol)
    return {symbol: VENUE[symbol] for symbol in SYMBOLS if symbol in asked}


def _wanted(symbols: Any) -> dict[str, str]:
    """venue symbol -> canonical, for a stream that needs at least one symbol."""
    pairs = _pairs(symbols)
    if not pairs:
        raise ValueError("binance: a stream needs at least one symbol")
    return {venue: symbol for symbol, venue in pairs.items()}


def _pick(answer: Any, venue: str, source: str) -> Any:
    """The premiumIndex row: the object itself, or our symbol's row from the all-symbols list."""
    if isinstance(answer, dict):
        return answer
    if isinstance(answer, list):
        return next((row for row in answer if isinstance(row, dict) and row.get("symbol") == venue), None)
    raise FeedError(f"{source}: the premiumIndex answer is neither an object nor a list")


def _period_end(t: int, tf: str) -> int | None:
    """End of the bar opening at t, or None when t is no open time of tf (UTC calendar for 1w and 1M)."""
    if tf == "1M":
        d = datetime.fromtimestamp(t, timezone.utc)
        if (d.day, d.hour, d.minute, d.second) != (1, 0, 0, 0):
            return None
        year, month = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
        return int(datetime(year, month, 1, tzinfo=timezone.utc).timestamp())
    step = TF_SECONDS[tf]
    if (t - (_MONDAY if tf == "1w" else 0)) % step:
        return None
    return t + step


def _taker_buy(row: Sequence[Any], v: float) -> float | None:
    """Kline index 9, taker-buy base volume: flow we cannot trust is unknown (None), not zero."""
    buy = nonneg(row[9]) if len(row) > 9 else None
    return buy if buy is not None and buy <= v * (1 + 1e-9) else None


def _trade_count(row: Sequence[Any]) -> int | None:
    """Kline index 8, the number of trades, when it is a whole non-negative number."""
    n = nonneg(row[8]) if len(row) > 8 else None
    return int(n) if n is not None and n == int(n) else None


def _kline_ms(row: Any) -> int | None:
    value = num(row[0]) if isinstance(row, (list, tuple)) and row else None
    return int(value) if value is not None else None


def _funding_ms(row: Any) -> int | None:
    value = num(row.get("fundingTime")) if isinstance(row, dict) else None
    return int(value) if value is not None else None


def _hours(info: dict[str, float | None] | None, venue: str) -> float | None:
    """The interval fundingInfo gives: absent means the default 8 h; no answer at all means unknown."""
    return None if info is None else info.get(venue, DEFAULT_FUNDING_H)


def _fits(next_ts: float, hours: float, ts: float) -> bool:
    """True when a next funding time is a UTC multiple of the interval and at most one interval ahead
    (a minute of slack either way for the venue's own lag around a settlement)."""
    period = hours * 3600.0
    return abs(next_ts - round(next_ts / period) * period) <= 1.0 and -60.0 <= next_ts - ts <= period + 60.0


def _spacing_hours(gap: float) -> float | None:
    hours = round(gap / 3600.0)
    return float(hours) if hours in FUNDING_HOURS and abs(gap - hours * 3600.0) <= 60.0 else None


def _inside(points: list[float], lo: float, hi: float) -> bool:
    """True when the sorted `points` hold a value strictly between lo and hi."""
    i = bisect.bisect_right(points, lo)
    return i < len(points) and points[i] < hi


async def _read_upto(resp: httpx.Response, cap: int) -> tuple[bytes, bool]:
    """Up to `cap` bytes of a streamed (decoded) body, and whether that was all of it. Reading stops at
    the cap, so memory stays bounded whatever the server sends."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in resp.aiter_bytes():
        if size + len(chunk) > cap:
            chunks.append(chunk[: cap - size])
            return b"".join(chunks), False
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks), True


def _decode(raw: Any) -> Any:
    """One websocket message as JSON; None when it is not size-limited UTF-8 JSON."""
    if isinstance(raw, (bytes, bytearray, memoryview)):
        if len(raw) > MAX_MESSAGE:
            return None
        try:
            raw = bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            return None
    if not isinstance(raw, str) or len(raw) > MAX_MESSAGE:
        return None
    try:
        return json.loads(raw, parse_int=_json_int)
    except (ValueError, RecursionError):
        return None


async def _refusal_text(resp: httpx.Response) -> str:
    """The first REFUSAL_BODY bytes of a refusal as text; "" when they cannot be read."""
    try:
        body, _ = await _read_upto(resp, REFUSAL_BODY)
    except httpx.HTTPError:
        return ""
    return body.decode("utf-8", "replace")


def _body_text(exc: BaseException) -> str:
    """The start of a refused handshake's body as text (websockets' InvalidStatus keeps it), else ""."""
    body = getattr(getattr(exc, "response", None), "body", b"") or b""
    if isinstance(body, (bytes, bytearray)):
        return bytes(body[:REFUSAL_BODY]).decode("utf-8", "replace")
    return body[:REFUSAL_BODY] if isinstance(body, str) else ""


def _refused_403(name: str, headers: Any, body: str) -> FeedError:
    """HTTP 403 from Binance: Blocked when the body names a restricted region (base.classify_http's rule,
    which a CloudFront geo-block page meets), else the documented WAF limit (_waf_limited)."""
    if classify_http(403, body) == "blocked":
        return Blocked(f"{name}: blocked in this region (HTTP 403)")
    return _waf_limited(name, headers)


def _waf_limited(name: str, headers: Any) -> RateLimited:
    """HTTP 403 from Binance without a region in its body: its WAF limit (documented), a rate limit. The
    wait is its Retry-After read as for any rate limit (delay-seconds, or an HTTP date measured against
    the answer's own Date; at most an hour), else WAF_BACKOFF_S. Unreadable headers (none, or a
    Retry-After sent twice) count as no Retry-After."""
    wait = _retry_after_header(headers)
    return RateLimited(f"{name}: rate limited by Binance's WAF (HTTP 403)",
                       WAF_BACKOFF_S if wait is None else wait)


def _status(exc: BaseException) -> Any:
    """The HTTP status of a refused handshake (websockets' InvalidStatus or the older InvalidStatusCode)."""
    return getattr(getattr(exc, "response", None), "status_code", None) or getattr(exc, "status_code", None)


def _headers(exc: BaseException) -> Any:
    """The headers of a refused handshake, wherever the websockets version keeps them."""
    headers = getattr(getattr(exc, "response", None), "headers", None)
    return headers if headers is not None else getattr(exc, "headers", None)


def _from_proxy(exc: BaseException) -> bool:
    """True when our own HTTP proxy refused the tunnel (websockets' ProxyError family): not Binance's 403."""
    return any(cls.__name__ in ("ProxyError", "InvalidProxyStatus") for cls in type(exc).__mro__)


def _json_int(text: str) -> int | float:
    """JSON integers as ints, except very long ones, which become floats (inf): Python refuses to parse
    an integer of more than 4300 digits, which would fail the whole answer or message for one hostile
    field. As inf it is just another malformed field the validators reject."""
    return int(text) if len(text) <= 300 else float(text)
