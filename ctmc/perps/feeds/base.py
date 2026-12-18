"""Shared pieces for the perps market-data sources (docs/PERPS_SPEC.md 6.14).

The Source protocol every venue module implements, the errors the hub reacts to, HTTP status
classification, and validation helpers for untrusted venue fields. Light imports only: the
websockets package is imported lazily, so the desk report and tests never pay for it.
"""
from __future__ import annotations

import math
import re
import time
from typing import Any, AsyncContextManager, Callable, Protocol, Sequence, runtime_checkable

import httpx

from ctmc.perps.models import Bar, BookSnapshot, Liquidation, MarketCtx, Trade

# The kinds of data a source can serve. A source lists the ones it implements in `kinds`;
# the hub never asks for the others.
KINDS: frozenset[str] = frozenset({"candles", "trades", "ctx", "book", "liquidations", "funding"})

# Plausibility window for venue timestamps: anything outside it is a malformed row.
EARLIEST_TS = 1_500_000_000.0          # mid 2017, before any of these perps existed
MAX_FUTURE_S = 300.0                   # a venue clock this far ahead of ours is a bad row
MAX_DETAIL = 200                       # characters kept from any venue text (status details, errors)

OnTrade = Callable[[str, Trade], None]           # (canonical symbol, trade)
OnLiquidation = Callable[[Liquidation], None]


class FeedError(Exception):
    """A source failed in a way worth retrying later (network error, bad payload, HTTP 5xx)."""


class Blocked(FeedError):
    """The venue refuses requests from this region (HTTP 451, a CloudFront geo block, ...).

    The hub skips a blocked source for `blocked_retry_hours` instead of hammering it."""


class RateLimited(FeedError):
    """The venue asked us to slow down (HTTP 429 or 418). The hub waits at least 30 s,
    or retry_after when the venue gave one."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


_GEO_WORDS = ("cloudfront", "country", "region", "restricted location", "unavailable for legal reasons",
              "geo", "jurisdiction")


def classify_http(status: int, body: str = "") -> str:
    """"ok" | "blocked" | "rate_limited" | "error" for an HTTP status and (the start of) its body."""
    if 200 <= status < 300:
        return "ok"
    if status == 451:
        return "blocked"
    if status == 403 and any(word in (body or "")[:4000].lower() for word in _GEO_WORDS):
        return "blocked"
    if status in (418, 429):
        return "rate_limited"
    return "error"


def _retry_after(resp: httpx.Response) -> float | None:
    value = resp.headers.get("retry-after")
    try:
        seconds = float(value) if value is not None else None
    except ValueError:
        return None
    if seconds is None or not math.isfinite(seconds) or seconds < 0:
        return None
    return min(seconds, 3600.0)


def raise_for(resp: httpx.Response, source: str) -> None:
    """Raise Blocked, RateLimited or FeedError for a response that is not a success."""
    kind = classify_http(resp.status_code, resp.text if resp.content else "")
    if kind == "ok":
        return
    if kind == "blocked":
        raise Blocked(f"{source}: blocked in this region (HTTP {resp.status_code})")
    if kind == "rate_limited":
        raise RateLimited(f"{source}: rate limited (HTTP {resp.status_code})", _retry_after(resp))
    raise FeedError(f"{source}: HTTP {resp.status_code}")


class WS(Protocol):
    """The part of a websocket connection the sources use (websockets' client fits)."""

    async def send(self, msg: str) -> None: ...

    async def recv(self) -> str | bytes: ...


Connect = Callable[[str], AsyncContextManager[WS]]


def default_connect(url: str) -> AsyncContextManager[WS]:
    """websockets.connect with settings that suit a small VM: our own pings, bounded frames."""
    import websockets   # lazy: only the live engine needs it

    return websockets.connect(url, ping_interval=None, max_size=2 ** 22, open_timeout=15, close_timeout=5)


@runtime_checkable
class Source(Protocol):
    """One venue. Methods for kinds the source does not list raise NotImplementedError.

    Callbacks receive canonical symbols (BTC, ETH, SOL). Streams run until cancelled and raise
    Blocked, RateLimited or FeedError when they cannot continue; they never return normally."""

    name: str
    kinds: frozenset[str]

    async def candles(self, symbol: str, tf: str, start: float, end: float) -> list[Bar]: ...

    async def ctx(self, symbols: Sequence[str]) -> dict[str, MarketCtx]: ...

    async def book(self, symbol: str) -> BookSnapshot: ...

    async def funding_history(self, symbol: str, start: float, end: float) -> list[tuple[float, float, float]]: ...

    async def stream_trades(self, symbols: Sequence[str], on_trade: OnTrade) -> None: ...

    async def stream_liquidations(self, symbols: Sequence[str], on_liq: OnLiquidation) -> None: ...


class BaseSource:
    """Common plumbing for venue modules: injected HTTP client, websocket connect and clock, a
    counter of dropped rows, and NotImplementedError for every kind not overridden."""

    name = "base"
    kinds: frozenset[str] = frozenset()

    def __init__(self, http: httpx.AsyncClient, connect: Connect | None = None, clock=time.time) -> None:
        self.http = http
        self.connect = connect or default_connect
        self.clock = clock
        self.dropped: dict[str, int] = {}       # kind -> malformed rows skipped

    def drop(self, kind: str, n: int = 1) -> None:
        self.dropped[kind] = self.dropped.get(kind, 0) + n

    async def candles(self, symbol: str, tf: str, start: float, end: float) -> list[Bar]:
        raise NotImplementedError(f"{self.name} does not serve candles")

    async def ctx(self, symbols: Sequence[str]) -> dict[str, MarketCtx]:
        raise NotImplementedError(f"{self.name} does not serve market context")

    async def book(self, symbol: str) -> BookSnapshot:
        raise NotImplementedError(f"{self.name} does not serve order books")

    async def funding_history(self, symbol: str, start: float, end: float) -> list[tuple[float, float, float]]:
        raise NotImplementedError(f"{self.name} does not serve funding history")

    async def stream_trades(self, symbols: Sequence[str], on_trade: OnTrade) -> None:
        raise NotImplementedError(f"{self.name} does not stream trades")

    async def stream_liquidations(self, symbols: Sequence[str], on_liq: OnLiquidation) -> None:
        raise NotImplementedError(f"{self.name} does not stream liquidations")


def num(value: Any) -> float | None:
    """A finite float from a venue field (number or numeric string), else None."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def pos(value: Any) -> float | None:
    """A finite float > 0 (prices, sizes), else None."""
    out = num(value)
    return out if out is not None and out > 0 else None


def nonneg(value: Any) -> float | None:
    """A finite float >= 0 (volumes, open interest), else None."""
    out = num(value)
    return out if out is not None and out >= 0 else None


def ts_seconds(value: Any) -> float | None:
    """Epoch seconds from a venue timestamp in s, ms, µs or ns (chosen by magnitude), else None."""
    out = num(value)
    if out is None or out <= 0:
        return None
    for scale in (1.0, 1e3, 1e6, 1e9):
        seconds = out / scale
        if seconds < 1e11:          # past year 5000 in seconds means a finer unit
            return seconds
    return None


def sane_ts(ts: float | None, now: float) -> bool:
    """True when a venue timestamp is plausible: after 2017 and not more than 5 minutes ahead of us."""
    return ts is not None and EARLIEST_TS <= ts <= now + MAX_FUTURE_S


_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def clean_text(value: Any, limit: int = MAX_DETAIL) -> str:
    """Untrusted venue text made safe for logs and reports: str, control characters removed, length-limited."""
    return _CONTROL.sub(" ", str(value))[:limit].strip()


def valid_bar(bar: Bar) -> bool:
    """OHLC consistent and finite, volumes non-negative, taker-buy volume within the volume."""
    values = (bar.o, bar.h, bar.l, bar.c, bar.v)
    if not all(isinstance(x, (int, float)) and math.isfinite(x) for x in values):
        return False
    if min(bar.o, bar.h, bar.l, bar.c) <= 0 or bar.v < 0:
        return False
    if bar.h < max(bar.o, bar.c, bar.l) or bar.l > min(bar.o, bar.c, bar.h):
        return False
    if bar.buy_v is not None and not (math.isfinite(bar.buy_v) and 0 <= bar.buy_v <= bar.v * (1 + 1e-9)):
        return False
    return True


def ws_error(exc: BaseException, source: str) -> FeedError:
    """Map a websocket failure to Blocked, RateLimited or FeedError.

    A handshake refused with HTTP 451 (or a geo-block 403) means the region is blocked; 429/418 means
    slow down. Works with websockets' InvalidStatus (response.status_code, response.body) and the older
    InvalidStatusCode (status_code) without importing websockets here."""
    if isinstance(exc, FeedError):
        return exc
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None) or getattr(exc, "status_code", None)
    body = getattr(response, "body", b"") or b""
    if isinstance(body, bytes):
        body = body[:4000].decode("utf-8", "replace")
    if isinstance(status, int):
        kind = classify_http(status, str(body))
        if kind == "blocked":
            return Blocked(f"{source}: blocked in this region (HTTP {status})")
        if kind == "rate_limited":
            return RateLimited(f"{source}: rate limited (HTTP {status})")
        return FeedError(f"{source}: websocket handshake failed (HTTP {status})")
    return FeedError(f"{source}: {clean_text(type(exc).__name__)}: {clean_text(exc)}")
