"""Hyperliquid public market data for the perps paper desk (docs/PERPS_SPEC.md 6.14).

REST is one endpoint, POST /info, asked for candleSnapshot, metaAndAssetCtxs, l2Book and fundingHistory.
The WebSocket carries public trades per coin and needs our ping. Everything here is public market data:
this module never signs, places or holds an order.

Every venue field is untrusted: numbers must be finite (and positive for prices and sizes), timestamps
plausible on the injected clock, and venue text is cleaned before it is kept. Malformed rows are dropped
and counted in `dropped`; one bad message never ends the trade stream.
"""
from __future__ import annotations

import asyncio
import json
import math
import operator
import re
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable, Sequence

import httpx

from ctmc.perps.feeds.base import (EARLIEST_TS, WS, BaseSource, Connect, FeedError, OnTrade, clean_text,
                                   nonneg, num, pos, raise_for, sane_ts, ts_seconds, valid_bar, ws_error)
from ctmc.perps.models import TF_SECONDS, Bar, BookSnapshot, MarketCtx, Trade

INFO_URL = "https://api.hyperliquid.xyz/info"
WS_URL = "wss://api.hyperliquid.xyz/ws"

# candleSnapshot intervals we ask for: the desk's native ones, 1m to 1d. Not 1w or 1M: checked live in
# December 2026, Hyperliquid's weekly bars open on Thursdays (epoch weeks) and its "1M" bars are fixed 30-day
# periods counted from the epoch, while the desk's weeks open on Monday and its months are calendar months,
# so the desk builds both from 1d bars instead.
INTERVALS: tuple[str, ...] = ("1m", "5m", "15m", "30m", "1h", "4h", "1d")
MAX_BARS = 5000              # candleSnapshot serves the latest 5000 bars, so one request asks for no more
MAX_PAGES = 20               # one call asks for at most MAX_PAGES * MAX_BARS bars; the newest pages win
FUNDING_PAGES = 100          # fundingHistory pages per call (hundreds of hourly rows each: years of history)
FUNDING_INTERVAL_H = 1.0     # Hyperliquid funding accrues and settles every hour
MAX_FUNDING_1H = 0.1         # 10% an hour is far past any venue's cap: such a rate is a broken row
PING_S = 30.0                # Hyperliquid drops a connection it has sent nothing on for 60 s; a ping draws a pong
BOOK_LEVELS = 20             # l2Book returns at most 20 levels a side ...
BOOK_SPAN = 0.005            # ... and they should reach +-0.5% of the price (book_imbalance's window)

# "B" = the taker bought (lifted the ask), "A" = the taker sold (hit the bid). Checked live in December 2026
# against the best bid and offer of the moment: 207 of 207 placeable trades agreed in one session, 541 of 558
# trades against the quote published before each in another (the rest printed in fast moves).
_SIDES = {"B": "long", "A": "short"}
_PING = json.dumps({"method": "ping"})
# A plain-text greeting the venue has been known to send on connect (none came in December 2026, when the
# first frame was the subscription's answer); it is not JSON and not a malformed message.
_HELLO = "Websocket connection established."
_COIN = re.compile(r"[A-Za-z0-9]{1,20}")
_OPTIONS = frozenset({"ping_s", "sleep"})
_NO_DETAIL = "the venue reported an error without a readable description"


@dataclass(frozen=True)
class PerpMarket:
    """One perp of the venue as it stands now."""
    mark: float                  # the price it values positions at; of a delisted perp, the last one
    day_usd: float               # dollars traded in the last 24 hours
    max_leverage: float
    delisted: bool


class HyperliquidSource(BaseSource):
    """Candles, trades, market context, order book and funding history from Hyperliquid.

    Options beyond http, connect and clock are keyword-only: silence_s (seconds without any websocket
    message before the stream is declared dead), and in venue_options ping_s (default 30) and sleep (the
    coroutine the pinger waits with, asyncio.sleep by default; tests inject their own). An unknown option
    raises TypeError, so a misspelt setting is never silently ignored."""

    name = "hyperliquid"
    kinds: frozenset[str] = frozenset({"candles", "trades", "ctx", "book", "funding"})
    rest_reach_s: float = MAX_BARS * 60.0      # 1m bars: candleSnapshot keeps the latest 5000

    def __init__(self, http: httpx.AsyncClient, connect: Connect | None = None,
                 clock: Callable[[], float] = time.time, *, silence_s: float = 60.0,
                 **venue_options: Any) -> None:
        super().__init__(http, connect, clock)
        unknown = sorted(set(venue_options) - _OPTIONS)
        if unknown:
            raise TypeError(f"HyperliquidSource got unknown option(s): {', '.join(unknown)}")
        self.silence_s = _seconds("silence_s", silence_s)
        self.ping_s = _seconds("ping_s", venue_options.get("ping_s", PING_S))
        sleep = venue_options.get("sleep")
        if sleep is None:
            sleep = asyncio.sleep
        elif not callable(sleep):
            raise TypeError("sleep must be a coroutine function like asyncio.sleep")
        self._sleep = sleep
        self.notice = ""           # the venue's last error text on the trade stream, cleaned; informational

    # --- REST ---------------------------------------------------------------------------------------

    async def _info(self, body: dict) -> Any:
        """POST /info and parse the JSON reply; HTTP refusals become Blocked, RateLimited or FeedError."""
        try:
            resp = await self.http.post(INFO_URL, json=body)
        except httpx.HTTPError as exc:
            detail = clean_text(exc, 80)
            raise FeedError(f"{self.name}: network error ({clean_text(type(exc).__name__)}"
                            f"{': ' + detail if detail else ''})") from exc
        raise_for(resp, self.name)
        try:
            return resp.json()
        except (ValueError, RecursionError) as exc:
            raise FeedError(f"{self.name}: reply was not JSON") from exc

    async def candles(self, symbol: str, tf: str, start: float, end: float) -> list[Bar]:
        """Closed bars that open in [start, end), oldest first, without duplicates.

        Pages of at most 5000 bars, aligned to bar boundaries so no page splits a bar. The bar still
        forming is left out: a bar counts once its period has ended on our clock."""
        coin = _coin(symbol)
        if not isinstance(tf, str) or tf not in INTERVALS:
            raise ValueError(f"Hyperliquid has no usable {clean_text(repr(tf), 20)} candles; use one of "
                             f"{', '.join(INTERVALS)} (its 1w and 1M bars are not the desk's Monday weeks and "
                             f"calendar months)")
        lo, hi = _range(start, end)
        now = float(self.clock())
        ask_lo, ask_hi = max(lo, EARLIEST_TS), min(hi, _forming_end(now, tf))
        if ask_lo >= ask_hi:
            return []                  # nothing can open there: no request
        found: dict[int, Bar] = {}
        for first, stop in _windows(ask_lo, ask_hi, TF_SECONDS[tf]):
            rows = await self._info({"type": "candleSnapshot",
                                     "req": {"coin": coin, "interval": tf, "startTime": first, "endTime": stop - 1}})
            if not isinstance(rows, list):
                raise FeedError(f"{self.name}: unexpected candleSnapshot reply")
            for row in rows:
                bar = self._bar(row, coin, tf, now)
                if bar is None:
                    self.drop("candles")
                elif lo <= bar.t < hi and _bar_end(bar.t, tf) <= now:
                    found.setdefault(bar.t, bar)       # pages may overlap: the first copy wins
        return [found[t] for t in sorted(found)]

    def _bar(self, row: Any, coin: str, tf: str, now: float) -> Bar | None:
        """One candleSnapshot row {t, T, s, i, o, c, h, l, v, n} as a Bar, or None when malformed."""
        if not isinstance(row, dict) or row.get("s", coin) != coin or row.get("i", tf) != tf:
            return None
        ts = ts_seconds(row.get("t"))
        if not sane_ts(ts, now) or ts != math.floor(ts):
            return None
        t = int(ts)
        if t % TF_SECONDS[tf]:                         # every bar we ask for opens on its boundary
            return None
        o, h, l, c = (pos(row.get(key)) for key in ("o", "h", "l", "c"))
        v = nonneg(row.get("v"))
        if o is None or h is None or l is None or c is None or v is None:
            return None
        bar = Bar(t=t, o=o, h=h, l=l, c=c, v=v, buy_v=None, n=_count(row.get("n")), closed=True, src=self.name)
        return bar if valid_bar(bar) else None

    async def markets(self) -> dict[str, PerpMarket]:
        """Every perp the venue lists or has listed, by coin name, from one metaAndAssetCtxs call. A row without a
        usable price, volume or leverage is dropped; of a repeated name the first row counts."""
        out: dict[str, PerpMarket] = {}
        for asset, row in _assets(await self._info({"type": "metaAndAssetCtxs"}), self.name):
            name = asset.get("name") if isinstance(asset, dict) else None
            if isinstance(name, str) and name in out:
                continue
            fields = [pos(row.get("markPx")), nonneg(row.get("dayNtlVlm")), pos(asset.get("maxLeverage"))] \
                if isinstance(name, str) and _COIN.fullmatch(name) and isinstance(row, dict) else [None]
            if None in fields:
                self.drop("markets")
            else:
                out[name] = PerpMarket(*fields, delisted=asset.get("isDelisted") is True)
        return out

    async def ctx(self, symbols: Sequence[str]) -> dict[str, MarketCtx]:
        """{symbol: MarketCtx} from one metaAndAssetCtxs call. Symbols the venue does not list are left out.

        An unreadable field is None (unknown), never zero; a row with nothing readable is dropped."""
        wanted = _wanted(symbols)
        if not wanted:
            return {}
        rows = _universe(await self._info({"type": "metaAndAssetCtxs"}), self.name)
        now = float(self.clock())
        out: dict[str, MarketCtx] = {}
        for symbol in wanted:
            if symbol not in rows:
                continue
            market = self._market(symbol, rows[symbol], now)
            if market is None:
                self.drop("ctx")
            else:
                out[symbol] = market
        return out

    def _market(self, symbol: str, row: Any, now: float) -> MarketCtx | None:
        if not isinstance(row, dict):
            return None
        rate = num(row.get("funding"))                # hourly, the rate accruing now
        if rate is not None and abs(rate) > MAX_FUNDING_1H:
            rate = None
        fields = {"mark": pos(row.get("markPx")), "index": pos(row.get("oraclePx")),
                  "mid": pos(row.get("midPx")), "funding_rate": rate,
                  "open_interest": nonneg(row.get("openInterest")),       # base units
                  "day_volume_usd": nonneg(row.get("dayNtlVlm"))}
        if all(value is None for value in fields.values()):
            return None
        return MarketCtx(symbol=symbol, ts=now, source=self.name, funding_interval_h=FUNDING_INTERVAL_H, **fields)

    async def book(self, symbol: str) -> BookSnapshot:
        """Up to 20 levels a side, best first, reaching about +-0.5% of the price.

        A full-precision book often covers only a few dollars, while an aggregated one (nSigFigs) reaches
        +-0.5% but rounds the best prices by a whole step, which would turn a one-dollar spread into a
        hundred-dollar one and inflate every cost and stop built on spread_frac. So: the full-precision
        book first; when it already spans +-0.5% it is the answer. Otherwise the aggregated book supplies
        the depth and the exact best bid and ask replace its first level on each side (that level's size
        stays the aggregated size of its whole step)."""
        coin = _coin(symbol)
        fine = await self._l2(coin, None)
        mid = fine.mid
        if mid is None or _spans(fine, mid):
            return fine
        coarse = await self._l2(coin, _sig_figs(mid))
        return self._merge(fine, coarse)

    async def _l2(self, coin: str, figures: int | None) -> BookSnapshot:
        """One l2Book reply {coin, time, levels: [[bids], [asks]]} as a snapshot, levels {px, sz, n}."""
        reply = await self._info({"type": "l2Book", "coin": coin, "nSigFigs": figures})
        levels = reply.get("levels") if isinstance(reply, dict) else None
        if not (isinstance(levels, list) and len(levels) == 2 and all(isinstance(side, list) for side in levels)):
            raise FeedError(f"{self.name}: unexpected l2Book reply")
        if reply.get("coin", coin) != coin:
            raise FeedError(f"{self.name}: l2Book reply for another coin")
        ts = ts_seconds(reply.get("time"))
        if not sane_ts(ts, float(self.clock())):
            raise FeedError(f"{self.name}: l2Book reply without a usable time")
        bids = self._levels(levels[0], best_high=True)
        asks = self._levels(levels[1], best_high=False)
        if bids and asks and bids[0][0] > asks[0][0]:
            raise FeedError(f"{self.name}: crossed order book")
        return BookSnapshot(symbol=coin, ts=ts, source=self.name, bids=bids, asks=asks)

    def _levels(self, side: list, *, best_high: bool) -> list[tuple[float, float]]:
        out: list[tuple[float, float]] = []
        for level in side:
            px = pos(level.get("px")) if isinstance(level, dict) else None
            sz = pos(level.get("sz")) if isinstance(level, dict) else None
            if px is None or sz is None:
                self.drop("book")
            else:
                out.append((px, sz))
        out.sort(key=operator.itemgetter(0), reverse=best_high)
        return out[:BOOK_LEVELS]

    def _merge(self, fine: BookSnapshot, coarse: BookSnapshot) -> BookSnapshot:
        """Aggregated depth with the exact best prices. A side whose exact best is no better than its second
        aggregated level (the book moved by more than a step between the two requests) keeps its aggregated
        levels. A smaller move still takes the exact best, so the first level's aggregated size may be that
        of the step next to it: keeping the aggregated level instead would put a whole step into the spread.
        A merge that would cross falls back to the exact book."""
        bids = _merge_side(fine.bids, coarse.bids, operator.gt)
        asks = _merge_side(fine.asks, coarse.asks, operator.lt)
        if bids and asks and bids[0][0] >= asks[0][0]:
            return fine
        return BookSnapshot(symbol=fine.symbol, ts=min(fine.ts, coarse.ts), source=self.name, bids=bids, asks=asks)

    async def funding_history(self, symbol: str, start: float, end: float) -> list[tuple[float, float, float]]:
        """Settled hourly funding as (ts, rate, interval_h=1.0), ts in [start, end), oldest first.

        The venue returns at most 500 rows from startTime on (checked live in December 2026: 30 days of
        hourly rows came as pages of 500, 220 and 0), each a few milliseconds past its hour; the time is
        kept as sent. The next page starts just after the last row returned, malformed or not, so a bad
        row is read and counted once and a page of bad rows does not hide the good ones after it. Paging
        stops on an empty page or one that does not move forward, so a venue that ignores startTime
        cannot loop us."""
        coin = _coin(symbol)
        lo, hi = _range(start, end)
        now = float(self.clock())
        cursor = math.floor(max(lo, EARLIEST_TS) * 1000)
        stop = math.ceil(min(hi, math.floor(now) + 1) * 1000)
        found: dict[int, float] = {}
        for _ in range(FUNDING_PAGES):
            if cursor >= stop:
                break
            rows = await self._info({"type": "fundingHistory", "coin": coin, "startTime": cursor, "endTime": stop - 1})
            if not isinstance(rows, list):
                raise FeedError(f"{self.name}: unexpected fundingHistory reply")
            last: int | None = None
            for row in rows:
                seen = _row_ms(row, now)
                if seen is not None:
                    last = seen if last is None else max(last, seen)
                item = self._funding(row, coin, now)
                if item is None:
                    self.drop("funding")
                    continue
                ms, rate = item
                if lo <= ms / 1000 < hi:
                    found.setdefault(ms, rate)
            if last is None or last < cursor:
                break
            cursor = last + 1
        return [(ms / 1000, rate, FUNDING_INTERVAL_H) for ms, rate in sorted(found.items())]

    def _funding(self, row: Any, coin: str, now: float) -> tuple[int, float] | None:
        """One fundingHistory row {coin, fundingRate, premium, time} as (ms, hourly rate), or None."""
        if not isinstance(row, dict) or row.get("coin", coin) != coin:
            return None
        rate = num(row.get("fundingRate"))
        ts = ts_seconds(row.get("time"))
        if rate is None or abs(rate) > MAX_FUNDING_1H or not sane_ts(ts, now):
            return None
        return round(ts * 1000), rate

    # --- trade stream -------------------------------------------------------------------------------

    async def stream_trades(self, symbols: Sequence[str], on_trade: OnTrade) -> None:
        """Public trades for every symbol on one connection, delivered with canonical symbols.

        Runs until cancelled; raises Blocked, RateLimited or FeedError when it cannot go on and never
        returns normally. An exception raised by on_trade reaches the caller unchanged."""
        coins = _coins(symbols)
        try:
            async with self.connect(WS_URL) as ws:
                for coin in coins:
                    await ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "trades", "coin": coin}}))
                await self._pump(ws, coins, on_trade)
        except _CallerError as err:
            raise err.error from None
        except FeedError:
            raise
        except Exception as exc:
            raise ws_error(exc, self.name) from exc
        raise FeedError(f"{self.name}: the trade stream ended")    # only if the connection swallowed an error

    async def _pump(self, ws: WS, coins: tuple[str, ...], on_trade: OnTrade) -> None:
        pinger = asyncio.ensure_future(self._ping(ws))
        try:
            while True:
                try:
                    raw = await asyncio.wait_for(ws.recv(), self.silence_s)
                except TimeoutError:
                    _raise_if_failed(pinger)
                    raise FeedError(f"{self.name}: no message for {self.silence_s:g} s, "
                                    f"the trade stream looks dead") from None
                _raise_if_failed(pinger)
                for symbol, trade in self._trades(raw, coins):
                    try:
                        on_trade(symbol, trade)
                    except Exception as exc:
                        raise _CallerError(exc) from exc
        finally:
            pinger.cancel()
            await asyncio.gather(pinger, return_exceptions=True)

    async def _ping(self, ws: WS) -> None:
        while True:
            await self._sleep(self.ping_s)
            await ws.send(_PING)

    def _trades(self, raw: Any, coins: tuple[str, ...]) -> list[tuple[str, Trade]]:
        """The trades in one websocket message, oldest first. Acks, pongs and unknown channels carry none."""
        try:
            if isinstance(raw, (bytes, bytearray)):
                raw = bytes(raw).decode("utf-8")
            if raw == _HELLO:
                return []
            msg = json.loads(raw) if isinstance(raw, str) else None
        except (ValueError, RecursionError):
            msg = None
        if not isinstance(msg, dict):
            self.drop("trades")
            return []
        channel = msg.get("channel")
        if channel == "error":
            data = msg.get("data")
            self.notice = (clean_text(data) if isinstance(data, str) else "") or _NO_DETAIL
            return []
        if channel != "trades":
            return []
        rows = msg.get("data")
        if not isinstance(rows, list):
            self.drop("trades")
            return []
        now = float(self.clock())
        out: list[tuple[str, Trade]] = []
        for row in rows:
            item = self._trade(row, coins, now)
            if item is None:
                self.drop("trades")
            else:
                out.append(item)
        out.sort(key=lambda item: item[1].ts)
        return out

    def _trade(self, row: Any, coins: tuple[str, ...], now: float) -> tuple[str, Trade] | None:
        """One trade row {coin, side, px, sz, time, ...}; users, hash and tid are never read."""
        if not isinstance(row, dict):
            return None
        coin, side = row.get("coin"), row.get("side")
        if not (isinstance(coin, str) and coin in coins and isinstance(side, str) and side in _SIDES):
            return None
        px, sz, ts = pos(row.get("px")), pos(row.get("sz")), ts_seconds(row.get("time"))
        if px is None or sz is None or not sane_ts(ts, now):
            return None
        return coin, Trade(ts=ts, px=px, sz=sz, side=_SIDES[side], source=self.name)


class _CallerError(Exception):
    """Carries an exception raised by the caller's on_trade past the feed-error mapping, unchanged."""

    def __init__(self, error: Exception) -> None:
        super().__init__(error)
        self.error = error


def _raise_if_failed(task: asyncio.Future) -> None:
    """Re-raise the pinger's failure (a send on a dead connection) in the stream."""
    if task.done() and not task.cancelled():
        task.result()


# --- untrusted-number helpers -------------------------------------------------------------------------

def _row_ms(row: Any, now: float) -> int | None:
    """A row's plausible time in ms, whether or not the rest of it is usable: paging moves past every row
    it has read."""
    ts = ts_seconds(row.get("time")) if isinstance(row, dict) else None
    return round(ts * 1000) if sane_ts(ts, now) else None


def _count(value: Any) -> int | None:
    """A trade count is a whole number >= 0, else unknown; a bad count never costs an otherwise good bar."""
    n = nonneg(value)
    return int(n) if n is not None and n == math.floor(n) else None


def _seconds(name: str, value: Any) -> float:
    out = pos(value)
    if out is None:
        raise ValueError(f"{name} must be a positive number of seconds, got {clean_text(repr(value), 40)}")
    return out


# --- request helpers ----------------------------------------------------------------------------------

def _coin(symbol: Any) -> str:
    """The Hyperliquid perp name, which is the canonical symbol itself (BTC, ETH, SOL)."""
    if isinstance(symbol, str) and _COIN.fullmatch(symbol):
        return symbol
    raise ValueError(f"not a Hyperliquid coin name: {clean_text(repr(symbol), 40)}")


def _coins(symbols: Any) -> tuple[str, ...]:
    """Distinct coin names for the stream, in order; refused before connecting when any is unusable."""
    items = [symbols] if isinstance(symbols, str) else symbols
    try:
        items = list(items)
    except TypeError:
        raise ValueError("symbols must be a list of coin names") from None
    out: list[str] = []
    for item in items:
        coin = _coin(item)
        if coin not in out:
            out.append(coin)
    if not out:
        raise ValueError("no symbols to stream")
    return tuple(out)


def _wanted(symbols: Any) -> list[str]:
    """Distinct requested names for ctx, in order. Anything that is not a name simply matches nothing."""
    if symbols is None:
        return []
    if isinstance(symbols, str):
        symbols = [symbols]
    try:
        items = iter(symbols)
    except TypeError:
        return []                      # a number or other non-list names no symbol
    out: list[str] = []
    for item in items:
        if isinstance(item, str) and item not in out:
            out.append(item)
    return out


def _range(start: Any, end: Any) -> tuple[float, float]:
    lo, hi = num(start), num(end)
    if lo is None or hi is None:
        raise ValueError(f"start and end must be finite epoch seconds, got {clean_text(repr(start), 40)} "
                         f"and {clean_text(repr(end), 40)}")
    return lo, hi


def _bar_end(t: int, tf: str) -> float:
    return t + TF_SECONDS[tf]


def _forming_end(now: float, tf: str) -> float:
    """A bound past the open of the bar forming now: no bar that exists opens at or after it."""
    step = TF_SECONDS[tf]
    return (math.floor(now / step) + 1) * step


def _windows(lo: float, hi: float, step: int) -> list[tuple[int, int]]:
    """[first, stop) millisecond windows of at most MAX_BARS bars covering [lo, hi), oldest first.

    Windows are aligned to bar boundaries, so a window never splits a bar whichever edge the venue filters
    on. A range longer than MAX_PAGES windows keeps its newest end."""
    unit = step * 1000
    span = MAX_BARS * unit
    first = math.floor(lo * 1000)
    first -= first % unit
    stop = math.ceil(hi * 1000)
    if stop - first > MAX_PAGES * span:
        first = stop - MAX_PAGES * span
        first += -first % unit
    out: list[tuple[int, int]] = []
    while first < stop:
        out.append((first, min(first + span, stop)))
        first += span
    return out


def _assets(reply: Any, source: str) -> list[tuple[Any, Any]]:
    """(asset, its context) pairs of a metaAndAssetCtxs reply [meta, ctxs], index-aligned with meta["universe"];
    when the two lists differ in length no index can be trusted, so the reply is refused."""
    if not (isinstance(reply, list) and len(reply) >= 2 and isinstance(reply[0], dict)
            and isinstance(reply[0].get("universe"), list) and isinstance(reply[1], list)
            and len(reply[0]["universe"]) == len(reply[1])):
        raise FeedError(f"{source}: unexpected metaAndAssetCtxs reply")
    return list(zip(reply[0]["universe"], reply[1]))


def _universe(reply: Any, source: str) -> dict[str, Any]:
    """Asset contexts by coin name. Delisted entries and repeated names are skipped (the first listed one counts)."""
    rows: dict[str, Any] = {}
    for asset, row in _assets(reply, source):
        if not isinstance(asset, dict) or asset.get("isDelisted") is True:
            continue
        name = asset.get("name")
        if isinstance(name, str) and name not in rows:
            rows[name] = row
    return rows


# --- order book helpers -------------------------------------------------------------------------------

def _spans(book: BookSnapshot, mid: float) -> bool:
    """True when both sides reach +-BOOK_SPAN of mid."""
    return (bool(book.bids) and bool(book.asks)
            and book.bids[-1][0] <= mid * (1 - BOOK_SPAN) and book.asks[-1][0] >= mid * (1 + BOOK_SPAN))


def _sig_figs(px: float) -> int:
    """nSigFigs for l2Book: the finest aggregation whose 20 levels reach +-0.5% of px.

    The venue rounds prices to nSigFigs significant figures, bids down and asks up (checked live in
    December 2026: BTC bids at 45 596 and asks at 45 597 came back as 45 590 and 45 600 with 4 figures),
    so one level is 10 ** (exponent - nSigFigs + 1) wide and the 20th level sits 19 levels past the
    first. That makes it 4 figures while the leading digits are at most 3.8 (BTC at 104 250: 100-dollar
    levels) and 3 above (BTC at 45 500: 100-dollar levels too, so +-0.5% spans only two or three)."""
    exponent = Decimal(repr(float(px))).adjusted()
    for figures in (5, 4, 3, 2):
        if (BOOK_LEVELS - 1) * 10.0 ** (exponent - figures + 1) >= BOOK_SPAN * px * (1 - 1e-12):
            return figures
    return 2


def _merge_side(fine: list[tuple[float, float]], coarse: list[tuple[float, float]],
                better: Callable[[float, float], bool]) -> list[tuple[float, float]]:
    """The aggregated levels with the first one moved to the exact best price, when that keeps the side
    in order (the next aggregated level must be strictly worse than the exact best)."""
    if not coarse:
        return list(fine)
    if not fine:
        return list(coarse)
    best = fine[0][0]
    if len(coarse) > 1 and not better(best, coarse[1][0]):
        return list(coarse)
    return [(best, coarse[0][1])] + list(coarse[1:])
