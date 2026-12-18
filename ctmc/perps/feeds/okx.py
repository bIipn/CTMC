"""OKX v5 public liquidations for the perps paper desk (docs/PERPS_SPEC.md 6.14).

A liquidation-only source: one websocket subscribed to the liquidation-orders channel for every SWAP, of
which BTC-USDT-SWAP, ETH-USDT-SWAP and SOL-USDT-SWAP are kept (and only those asked for) and handed to the
hub with the canonical symbols BTC, ETH and SOL. It serves no candles, trades, context, book or funding
(BaseSource raises NotImplementedError for those, and the hub never asks) and no REST history
(rest_reach_s = 0). Public market data only: no key, no signature, no order endpoint.

OKX reports sizes in contracts, converted here to coins (BTC 0.01, ETH 0.1, SOL 1 per contract), and the
bankruptcy price, not the fill. Each push carries one instrument and, as seen live in December 2026, a
record can arrive long after its own time (20 minutes, and once a batch over an hour and a half old): it
is passed on with the venue's time, so whoever totals liquidations by time must place it by that time,
never by its arrival.

Everything the venue sends is untrusted: a row needs a known liquidated side, a finite positive price and
size and a timestamp plausible on the injected clock; bad rows and unreadable messages are dropped and
counted in `dropped`, and one bad message never ends the stream. Other instruments on the channel are
skipped without counting: they are not ours, not malformed.

A handshake refusal maps through base.ws_error: HTTP 451, or a 403 whose body names the region, is
Blocked; 429 and 418 are RateLimited, keeping the venue's Retry-After; a refusal by our own HTTP proxy, and
anything else, is a FeedError the hub retries.

Venue options (keyword-only): ping_s (seconds between pings, default 25), sleep (the coroutine the pinger
waits with, asyncio.sleep by default; tests inject their own) and ws_url (a wss:// address, for when OKX
moves its host). An unknown option raises TypeError, so a misspelt setting is never silently ignored.
"""
from __future__ import annotations

import asyncio
import json
import math
import time
from decimal import Decimal
from typing import Any, Callable, Sequence
from urllib.parse import urlsplit

import httpx

from ctmc.perps.feeds.base import (WS, BaseSource, Connect, FeedError, OnLiquidation, clean_text, pos, sane_ts,
                                   ts_seconds, ws_error)
from ctmc.perps.models import SYMBOLS, Liquidation

# Port 443, not the 8443 OKX documents: 443 completes the same subscription and streams the same channel
# (checked live in December 2026), and it also passes HTTPS proxies and firewalls that open no other port.
WS_URL = "wss://ws.okx.com:443/ws/v5/public"
PING_S = 25.0                      # OKX drops a connection that carries nothing for 30 s
CHANNEL = "liquidation-orders"
VENUE: dict[str, str] = {symbol: f"{symbol}-USDT-SWAP" for symbol in SYMBOLS}   # canonical -> OKX instId
# Coins per contract (ctVal of each USDT swap), checked live in December 2026: the public open-interest
# channel gives oiCcy / oi = 0.01, 0.1 and 1. Decimal, so 13 ETH contracts are 1.3 ETH and not
# 1.3000000000000003. Liquidation sizes can be fractional contracts ("45.01").
CONTRACT: dict[str, Decimal] = {"BTC": Decimal("0.01"), "ETH": Decimal("0.1"), "SOL": Decimal("1")}
MAX_MESSAGE = 1_048_576            # characters read from one message; the channel carries every swap
MAX_URL = 200
_PING = "ping"                     # OKX's keep-alive is plain text, and so is its answer
_PONG = "pong"
# The side of the liquidated position. Hedge mode names it in posSide; in net mode (posSide "net", or
# empty) the forced order's side tells it: a forced sell closed a long, a forced buy a short.
_POSITION_SIDES = frozenset({"long", "short"})
_NET_MODE = frozenset({"net", ""})
_BY_ORDER = {"sell": "long", "buy": "short"}
_OPTIONS = frozenset({"ping_s", "sleep", "ws_url"})


class OkxSource(BaseSource):
    """Liquidations from OKX's public liquidation-orders channel. Streams raise Blocked, RateLimited or
    FeedError when they cannot go on, and never return normally."""

    name = "okx"
    kinds: frozenset[str] = frozenset({"liquidations"})
    rest_reach_s: float = 0.0          # a liquidation-only source serves no 1m bars

    def __init__(self, http: httpx.AsyncClient, connect: Connect | None = None,
                 clock: Callable[[], float] = time.time, *, silence_s: float = 60.0,
                 **venue_options: Any) -> None:
        super().__init__(http, connect, clock)
        unknown = sorted(set(venue_options) - _OPTIONS)
        if unknown:
            raise TypeError(f"OkxSource got unknown option(s): {clean_text(', '.join(unknown))}")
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

        `silence_s` without any message (pongs count) and an error event are FeedErrors, so the hub
        reconnects rather than mistaking a dead or refused connection for a calm market. An exception
        raised by on_liq reaches the caller unchanged."""
        wanted = _wanted(symbols)
        request = json.dumps({"op": "subscribe", "args": [{"channel": CHANNEL, "instType": "SWAP"}]})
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
        """base.ws_error; a plain failure keeps base's sentence, cut to base.MAX_DETAIL as a whole (base cuts
        the error's name and text one by one)."""
        err = ws_error(exc, self.name)
        return FeedError(clean_text(err)) if type(err) is FeedError else err

    def _read(self, raw: Any, wanted: dict[str, str]) -> list[Liquidation]:
        """The liquidations in one message, oldest first. Pongs, acks and notices carry none; other
        channels are skipped; an error event raises FeedError (our only requests are the subscription and
        pings, so it means the subscription failed); anything unreadable is counted and skipped."""
        if raw == _PONG or raw == _PONG.encode():
            return []
        msg = _decode(raw)
        if not isinstance(msg, dict):
            return self._bad()
        if "event" in msg:
            event = msg["event"]
            if not isinstance(event, str):
                return self._bad()
            if event == "error":
                raise FeedError(_refusal(self.name, msg))
            return []                                             # subscribe ack, notice of a coming close, ...
        arg = msg.get("arg")
        if not isinstance(arg, dict):
            return self._bad()
        if arg.get("channel") != CHANNEL:
            return []
        entries = msg.get("data")
        if not isinstance(entries, list):
            return self._bad()
        now = float(self.clock())
        out: list[Liquidation] = []
        for entry in entries:
            out.extend(self._entry(entry, wanted, now))
        out.sort(key=lambda liq: liq.ts)                          # stable: equal times keep the venue's order
        return out

    def _entry(self, entry: Any, wanted: dict[str, str], now: float) -> list[Liquidation]:
        """One instrument's liquidations; an instrument not asked for is skipped without counting."""
        if not isinstance(entry, dict) or not isinstance(entry.get("instId"), str):
            return self._bad()
        symbol = wanted.get(entry["instId"])
        if symbol is None:
            return []
        details = entry.get("details")
        if not isinstance(details, list):
            return self._bad()
        out: list[Liquidation] = []
        for detail in details:
            liq = self._detail(detail, symbol, now)
            if liq is None:
                self.drop("liquidations")
            else:
                out.append(liq)
        return out

    def _detail(self, detail: Any, symbol: str, now: float) -> Liquidation | None:
        """One detail {posSide, side, sz, bkPx, ts}: sz counts contracts, bkPx is the bankruptcy price."""
        if not isinstance(detail, dict):
            return None
        side = _liquidated(detail.get("posSide", ""), detail.get("side", ""))
        contracts, px, ts = pos(detail.get("sz")), pos(detail.get("bkPx")), ts_seconds(detail.get("ts"))
        if side is None or contracts is None or px is None or not sane_ts(ts, now):
            return None
        sz = pos(float(Decimal(repr(contracts)) * CONTRACT[symbol]))     # repr: the venue's decimal digits
        if sz is None:                                                   # too small to be a float above zero
            return None
        return Liquidation(symbol=symbol, ts=ts, source=self.name, side=side, px=px, sz=sz)

    def _bad(self) -> list:
        self.drop("liquidations")
        return []


# ---------------------------------------------------------------------- helpers

def _liquidated(pos_side: Any, side: Any) -> str | None:
    """The liquidated position's side: posSide in hedge mode, the forced order's side in net mode. None
    when unknown or self-contradictory (a hedge long closed by a forced buy): unknown never helps."""
    if not isinstance(pos_side, str) or not isinstance(side, str):
        return None
    by_order = _BY_ORDER.get(side)
    if pos_side in _POSITION_SIDES:
        return pos_side if side == "" or by_order == pos_side else None
    if pos_side in _NET_MODE:
        return by_order
    return None


def _refusal(source: str, msg: dict) -> str:
    """The plain sentence for an error event, with the venue's code and text cleaned and length-limited."""
    code, text = msg.get("code"), msg.get("msg")
    code = clean_text(code, 20) if isinstance(code, (str, int)) and not isinstance(code, bool) else ""
    text = (clean_text(text) if isinstance(text, str) else "") or "no reason given"
    return f"{source}: the venue refused the liquidation subscription{f' (code {code})' if code else ''}: {text}"


def _raise_if_failed(task: asyncio.Task) -> None:
    """Re-raise the pinger's failure (a send on a dead connection) in the stream."""
    if task.done() and not task.cancelled() and task.exception() is not None:
        raise task.exception()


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
    """OKX instId -> canonical, in SYMBOLS order without repeats; ValueError before connecting for an
    unknown symbol or none at all."""
    asked = [symbols] if isinstance(symbols, str) else symbols
    try:
        asked = list(asked)
    except TypeError:
        raise ValueError("okx: symbols must be a list such as ['BTC', 'ETH', 'SOL']") from None
    for symbol in asked:
        if not isinstance(symbol, str) or symbol not in VENUE:
            raise ValueError(f"okx: unknown symbol {clean_text(repr(symbol), 40)}; "
                             f"expected one of {', '.join(SYMBOLS)}")
    wanted = {VENUE[symbol]: symbol for symbol in SYMBOLS if symbol in asked}
    if not wanted:
        raise ValueError("okx: a liquidation stream needs at least one symbol")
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
