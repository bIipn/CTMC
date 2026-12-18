"""Bybit v5 public liquidations for the perps paper desk (docs/PERPS_SPEC.md 6.14).

A liquidation-only source: one websocket subscribed to allLiquidation.<SYMBOL> for BTCUSDT, ETHUSDT and
SOLUSDT, handed to the hub with the canonical symbols BTC, ETH and SOL. It serves no candles, trades,
context, book or funding (BaseSource raises NotImplementedError for those, and the hub never asks) and no
REST history (rest_reach_s = 0). Public market data only: no key, no signature, no order endpoint.

stream.bybit.com sits behind CloudFront, which refuses a blocked region with HTTP 403 at the handshake.
Spec 6.14 reads every such 403 as Blocked, and this module keeps that rule for itself: base.ws_error only
recognises a 403 whose body names the region (another venue's 403 can mean something else), and the older
websockets API carries no body at all, so without it the hub would knock every minute from a region that
will never get in instead of turning the source off for the run. A 403 from our own HTTP proxy
(websockets 15 and later honour HTTPS_PROXY) says nothing about the region and stays a FeedError.

Everything the venue sends is untrusted. A row needs a known side, a finite positive price and size and a
timestamp plausible on the injected clock; bad rows and unreadable messages are dropped and counted in
`dropped`, and one bad message never ends the stream. Bybit reports the bankruptcy price, not the fill.

Venue options (keyword-only): ping_s (seconds between pings, default 20), sleep (the coroutine the pinger
waits with, asyncio.sleep by default; tests inject their own) and ws_url (a wss:// address, for when Bybit
moves its host). An unknown option raises TypeError, so a misspelt setting is never silently ignored.
"""
from __future__ import annotations

import asyncio
import json
import math
import time
from typing import Any, Callable, Sequence
from urllib.parse import urlsplit

import httpx

from ctmc.perps.feeds.base import (WS, BaseSource, Blocked, Connect, FeedError, OnLiquidation, clean_text, pos,
                                   sane_ts, ts_seconds, ws_error)
from ctmc.perps.models import SYMBOLS, Liquidation

WS_URL = "wss://stream.bybit.com/v5/public/linear"
PING_S = 20.0                      # Bybit asks for a ping every 20 s to keep a public connection open
TOPIC = "allLiquidation."
VENUE: dict[str, str] = {symbol: f"{symbol}USDT" for symbol in SYMBOLS}     # canonical -> Bybit symbol
MAX_MESSAGE = 1_048_576            # characters read from one message; a real push is a few hundred
MAX_URL = 200
# Bybit documents S as the side of the liquidated position, so "Buy" means a long was liquidated and "Sell"
# a short (the reverse of reading S as the side of the forced order). Checked live in December 2026: pushes
# with S "Sell" carried a bankruptcy price above the mark (BTCUSDT 45 529.9 against 45 375.5), which only a
# liquidated short has.
_SIDES = {"Buy": "long", "Sell": "short"}
_PING = json.dumps({"op": "ping"})
_OPTIONS = frozenset({"ping_s", "sleep", "ws_url"})


class BybitSource(BaseSource):
    """Liquidations from Bybit's public linear stream. Streams raise Blocked (HTTP 451, or CloudFront's
    403), RateLimited or FeedError when they cannot go on, and never return normally."""

    name = "bybit"
    kinds: frozenset[str] = frozenset({"liquidations"})
    rest_reach_s: float = 0.0          # a liquidation-only source serves no 1m bars

    def __init__(self, http: httpx.AsyncClient, connect: Connect | None = None,
                 clock: Callable[[], float] = time.time, *, silence_s: float = 60.0,
                 **venue_options: Any) -> None:
        super().__init__(http, connect, clock)
        unknown = sorted(set(venue_options) - _OPTIONS)
        if unknown:
            raise TypeError(f"BybitSource got unknown option(s): {clean_text(', '.join(unknown))}")
        self.silence_s = _seconds("silence_s", silence_s)
        self.ping_s = _seconds("ping_s", venue_options.get("ping_s", PING_S))
        self.ws_url = _ws_url(venue_options.get("ws_url", WS_URL))
        sleep = venue_options.get("sleep")
        if sleep is None:
            sleep = asyncio.sleep
        elif not callable(sleep):
            raise TypeError("sleep must be a coroutine function like asyncio.sleep")
        self._sleep = sleep

    async def stream_liquidations(self, symbols: Sequence[str], on_liq: OnLiquidation) -> None:
        """Forced closes on the symbols, oldest first within each push, until cancelled.

        `silence_s` without any message (pongs count) and a refused subscription are FeedErrors, so the hub
        reconnects rather than mistaking a dead or empty connection for a calm market. An exception raised
        by on_liq reaches the caller unchanged."""
        wanted = _wanted(symbols)
        request = json.dumps({"op": "subscribe", "args": [TOPIC + venue for venue in wanted]})
        caller_error: BaseException | None = None

        def deliver(liq: Liquidation) -> None:
            nonlocal caller_error
            try:
                on_liq(liq)
            except Exception as exc:
                caller_error = exc
                raise

        try:
            async with self.connect(self.ws_url) as ws:
                await ws.send(request)
                await self._pump(ws, wanted, deliver)
        except Exception as exc:
            if exc is caller_error or isinstance(exc, FeedError):
                raise
            raise self._failure(exc) from exc
        raise FeedError(f"{self.name}: the liquidation stream ended")   # only if the connection swallowed an error

    async def _pump(self, ws: WS, wanted: dict[str, str], deliver: Callable[[Liquidation], None]) -> None:
        """Read until the connection fails, with the pinger beside it."""
        pinger = asyncio.create_task(self._ping(ws))
        try:
            while True:
                try:
                    raw = await asyncio.wait_for(ws.recv(), self.silence_s)
                except TimeoutError:
                    _raise_if_failed(pinger)
                    raise FeedError(f"{self.name}: no message for {self.silence_s:g} s, so the liquidation "
                                    "stream is treated as dead") from None
                _raise_if_failed(pinger)
                for liq in self._read(raw, wanted):
                    deliver(liq)
        finally:
            pinger.cancel()
            await asyncio.gather(pinger, return_exceptions=True)

    async def _ping(self, ws: WS) -> None:
        while True:
            await self._sleep(self.ping_s)
            await ws.send(_PING)

    def _failure(self, exc: Exception) -> FeedError:
        """base.ws_error, plus spec 6.14's rule for this venue: CloudFront's refusal (a 403 at this public
        handshake means a blocked region, unless our own proxy gave it). Any other failure keeps base's
        sentence, cut to base.MAX_DETAIL as a whole (base cuts the error's name and text one by one)."""
        err = ws_error(exc, self.name)
        if type(err) is not FeedError:
            return err
        if _status(exc) == 403 and not _from_proxy(exc):
            return Blocked(f"{self.name}: blocked in this region (HTTP 403)")
        return FeedError(clean_text(err))

    def _read(self, raw: Any, wanted: dict[str, str]) -> list[Liquidation]:
        """The liquidations in one message, oldest first. Acks and pongs carry none; topics not asked for
        are skipped without counting; a refused subscription raises FeedError (kept open, the connection
        would sit silent and quiet would pass for calm); anything unreadable is counted and skipped."""
        msg = _decode(raw)
        if not isinstance(msg, dict):
            return self._bad()
        if "topic" not in msg:
            op = msg.get("op")
            if op == "subscribe" and msg.get("success") is not True:
                reason = msg.get("ret_msg")
                reason = (clean_text(reason) if isinstance(reason, str) else "") or "no reason given"
                raise FeedError(f"{self.name}: the venue refused the liquidation subscription: {reason}")
            return [] if isinstance(op, str) else self._bad()     # pongs and acks prove the line alive
        topic = msg["topic"]
        if not isinstance(topic, str):
            return self._bad()
        venue = topic[len(TOPIC):] if topic.startswith(TOPIC) else None
        if venue not in wanted:
            return []                                             # a market or topic not asked for
        rows = msg.get("data")
        if not isinstance(rows, list):
            return self._bad()
        now = float(self.clock())
        out: list[Liquidation] = []
        for row in rows:
            liq = self._row(row, venue, wanted[venue], now)
            if liq is None:
                self.drop("liquidations")
            else:
                out.append(liq)
        out.sort(key=lambda liq: liq.ts)                          # stable: equal times keep the venue's order
        return out

    def _row(self, row: Any, venue: str, symbol: str, now: float) -> Liquidation | None:
        """One row {T, s, S, v, p}: v is the size in the coin (linear USDT contracts are sized in the base),
        p the bankruptcy price. A row naming another symbol than its topic is malformed."""
        if not isinstance(row, dict) or row.get("s") != venue:
            return None
        raw_side = row.get("S")
        side = _SIDES.get(raw_side) if isinstance(raw_side, str) else None
        px, sz, ts = pos(row.get("p")), pos(row.get("v")), ts_seconds(row.get("T"))
        if side is None or px is None or sz is None or not sane_ts(ts, now):
            return None
        return Liquidation(symbol=symbol, ts=ts, source=self.name, side=side, px=px, sz=sz)

    def _bad(self) -> list:
        self.drop("liquidations")
        return []


# ---------------------------------------------------------------------- helpers

def _raise_if_failed(task: asyncio.Task) -> None:
    """Re-raise the pinger's failure (a send on a dead connection) in the stream."""
    if task.done() and not task.cancelled() and task.exception() is not None:
        raise task.exception()


def _status(exc: BaseException) -> int | None:
    """The HTTP status of a refused handshake from either websockets API: InvalidStatus.response.status_code
    or the older InvalidStatusCode.status_code."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is None:
        status = getattr(exc, "status_code", None)
    return status if isinstance(status, int) and not isinstance(status, bool) else None


def _from_proxy(exc: BaseException) -> bool:
    """True for websockets' proxy failures (ProxyError, whose InvalidProxyStatus carries the proxy's own
    response.status_code), told by class name as base.ws_error tells them, so websockets is never imported
    here and this module never calls a refusal base reads as our proxy's a region block."""
    return any(klass.__name__ in ("ProxyError", "InvalidProxyStatus") for klass in type(exc).__mro__)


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
        return json.loads(raw)
    except (ValueError, RecursionError):
        return None


def _wanted(symbols: Any) -> dict[str, str]:
    """Bybit symbol -> canonical, in SYMBOLS order without repeats; ValueError before connecting for an
    unknown symbol or none at all."""
    asked = [symbols] if isinstance(symbols, str) else symbols
    try:
        asked = list(asked)
    except TypeError:
        raise ValueError("bybit: symbols must be a list such as ['BTC', 'ETH', 'SOL']") from None
    for symbol in asked:
        if not isinstance(symbol, str) or symbol not in VENUE:
            raise ValueError(f"bybit: unknown symbol {clean_text(repr(symbol), 40)}; "
                             f"expected one of {', '.join(SYMBOLS)}")
    wanted = {VENUE[symbol]: symbol for symbol in SYMBOLS if symbol in asked}
    if not wanted:
        raise ValueError("bybit: a liquidation stream needs at least one symbol")
    return wanted


def _seconds(name: str, value: Any) -> float:
    """A positive, finite number of seconds (not a bool, not text)."""
    try:
        ok = (not isinstance(value, bool) and isinstance(value, (int, float))
              and math.isfinite(value) and value > 0)
    except OverflowError:
        ok = False
    if not ok:
        raise ValueError(f"{name} must be a positive number of seconds, not {clean_text(repr(value), 40)}")
    return float(value)


def _ws_url(value: Any) -> str:
    """A wss:// address with a host, at most MAX_URL printable characters and no spaces."""
    ok = (isinstance(value, str) and len(value) <= MAX_URL and value.isprintable()
          and not any(ch.isspace() for ch in value))
    if ok:
        try:
            parts = urlsplit(value)
            ok = parts.scheme == "wss" and bool(parts.hostname)
        except ValueError:
            ok = False
    if not ok:
        raise ValueError(f"ws_url must be a wss:// URL with a host, at most {MAX_URL} characters")
    return value
