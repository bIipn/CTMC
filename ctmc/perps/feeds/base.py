"""Shared pieces for the perps market-data sources (docs/PERPS_SPEC.md 6.14).

The Source protocol every venue module implements, the errors the hub reacts to, HTTP status
classification, and validation helpers for untrusted venue fields. Light imports only: the
websockets package is imported lazily, so the desk report and tests never pay for it.
"""
from __future__ import annotations

import math
import re
import time
from email.utils import parsedate_to_datetime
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
    """The venue refuses requests from this region (HTTP 451, or a 403 whose body says so).

    The hub turns a blocked source off for the rest of the run instead of hammering it."""


class RateLimited(FeedError):
    """The venue asked us to slow down (HTTP 429 or 418). The hub waits at least 30 s,
    or retry_after when the venue gave one."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


# Words in a 403 body that mean a region block, matched as whole words in any case: "regional" or
# "georgia" is not one, and the name of a CDN ("cloudfront") says nothing about why it refused.
_GEO = re.compile(r"\b(?:countr(?:y|ies)|regions?|jurisdictions?|territor(?:y|ies)|restricted\s+locations?"
                  r"|unavailable\s+for\s+legal\s+reasons|geo[- ]?(?:block|restrict)\w*)\b", re.IGNORECASE)
_RETRY_AFTER_MAX_S = 3600.0            # a longer wait asked for is cut to an hour


def classify_http(status: int, body: str = "") -> str:
    """"ok" | "blocked" | "rate_limited" | "error" for an HTTP status and (the start of) its body."""
    if 200 <= status < 300:
        return "ok"
    if status == 451:
        return "blocked"
    if status == 403 and _GEO.search((body or "")[:4000]):
        return "blocked"
    if status in (418, 429):
        return "rate_limited"
    return "error"


def _header(headers: Any, name: str) -> str | None:
    """One header's text from httpx or websockets headers or a plain dict, else None.

    Absent, sent twice (websockets raises for that), not text or implausibly long all read as None,
    and so does a headers object whose lookup fails: these are a venue's words, not ours."""
    for key in (name, name.lower()):            # a plain dict is case-sensitive
        try:
            value = headers.get(key)
        except Exception:
            return None
        if value is not None:
            return value.strip() if isinstance(value, str) and len(value) <= 64 else None
    return None


def _http_date_delay(value: str, date: str | None) -> float | None:
    """Seconds from the response's own Date header to an HTTP-date Retry-After, else None.

    Measured between two times the venue sent, so our clock plays no part; without a Date that
    parses there is nothing to measure from, and the wait is unknown."""
    if date is None:
        return None
    try:
        return (parsedate_to_datetime(value) - parsedate_to_datetime(date)).total_seconds()
    except (TypeError, ValueError, IndexError, OverflowError):     # TypeError: one has no time zone
        return None


def _retry_after_header(headers: Any) -> float | None:
    """Retry-After as seconds to wait, from delay-seconds or an HTTP-date (RFC 9110), capped at an hour;
    None when absent or unusable."""
    value = _header(headers, "Retry-After")
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        seconds = _http_date_delay(value, _header(headers, "Date"))
    if seconds is None or not math.isfinite(seconds) or seconds < 0:
        return None
    return min(seconds, _RETRY_AFTER_MAX_S)


def _retry_after(resp: httpx.Response) -> float | None:
    return _retry_after_header(resp.headers)


def raise_for(resp: httpx.Response, source: str) -> None:
    """Raise Blocked, RateLimited or FeedError for a response that is not a success.

    A success returns before the body is touched, so a streamed response need not be read first. A
    refusal whose body was never read is judged by its status alone: the body counts as empty."""
    status = resp.status_code
    if 200 <= status < 300:
        return
    try:
        body = resp.text if resp.content else ""
    except httpx.ResponseNotRead:
        body = ""
    kind = classify_http(status, body)
    if kind == "blocked":
        raise Blocked(f"{source}: blocked in this region (HTTP {status})")
    if kind == "rate_limited":
        raise RateLimited(f"{source}: rate limited (HTTP {status})", _retry_after(resp))
    raise FeedError(f"{source}: HTTP {status}")


class WS(Protocol):
    """The part of a websocket connection the sources use (websockets' client fits)."""

    async def send(self, msg: str) -> None: ...

    async def recv(self) -> str | bytes: ...


Connect = Callable[[str], AsyncContextManager[WS]]


def default_connect(url: str) -> AsyncContextManager[WS]:
    """websockets.connect with settings that suit a small VM (1 GiB): our own pings, bounded frames and
    at most 4 of them buffered."""
    import websockets   # lazy: only the live engine needs it

    return websockets.connect(url, ping_interval=None, max_size=2 ** 22, max_queue=4, open_timeout=15,
                              close_timeout=5)


@runtime_checkable
class Source(Protocol):
    """One venue. Methods for kinds the source does not list raise NotImplementedError.

    Callbacks receive canonical symbols (BTC, ETH, SOL). Streams run until cancelled and raise
    Blocked, RateLimited or FeedError when they cannot continue; they never return normally."""

    name: str
    kinds: frozenset[str]
    rest_reach_s: float = 0.0       # how far back REST serves 1m bars; 0 when it serves none

    async def candles(self, symbol: str, tf: str, start: float, end: float) -> list[Bar]: ...

    async def ctx(self, symbols: Sequence[str]) -> dict[str, MarketCtx]: ...

    async def book(self, symbol: str) -> BookSnapshot: ...

    async def funding_history(self, symbol: str, start: float, end: float) -> list[tuple[float, float, float]]:
        """Settled funding as (ts, rate, interval_h) with ts in [start, end), oldest first: the end is
        left out, so back-to-back windows never return a settlement twice."""
        ...

    async def stream_trades(self, symbols: Sequence[str], on_trade: OnTrade) -> None: ...

    async def stream_liquidations(self, symbols: Sequence[str], on_liq: OnLiquidation) -> None: ...


class BaseSource:
    """Common plumbing for venue modules: injected HTTP client, websocket connect and clock, a
    counter of dropped rows, and NotImplementedError for every kind not overridden."""

    name = "base"
    kinds: frozenset[str] = frozenset()
    rest_reach_s: float = 0.0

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
    except (TypeError, ValueError, OverflowError):      # OverflowError: an int too large for a float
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


# C0 and C1 controls, the Unicode line and paragraph separators, the bidi controls (they reorder what a
# reader sees) and lone surrogates (they cannot be encoded as UTF-8).
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff]")


def clean_text(value: Any, limit: int = MAX_DETAIL) -> str:
    """Untrusted venue text made safe for logs and reports: str, cut to `limit` characters first (so the
    work is bounded), control characters replaced by spaces, one line, encodable as UTF-8."""
    return _CONTROL.sub(" ", str(value)[:limit]).strip()


def _number(value: Any) -> float | None:
    """A bar field as a finite float: an int or float only (no text, no bool), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return num(value)


def valid_bar(bar: Bar) -> bool:
    """OHLC consistent and finite, volumes non-negative, taker-buy volume within the volume.

    A field that is not a number (text, a bool, an int too large for a float) makes the bar invalid;
    it never raises."""
    o, h, l, c, v = (_number(x) for x in (bar.o, bar.h, bar.l, bar.c, bar.v))
    if o is None or h is None or l is None or c is None or v is None:
        return False
    if min(o, h, l, c) <= 0 or v < 0:
        return False
    if h < max(o, c, l) or l > min(o, c, h):
        return False
    if bar.buy_v is not None:
        buy_v = _number(bar.buy_v)
        if buy_v is None or not 0 <= buy_v <= v * (1 + 1e-9):
            return False
    return True


def _from_proxy(exc: BaseException) -> bool:
    """True for websockets' ProxyError family (websockets 15 and later), told by class name so websockets
    need not be imported here: our own HTTP proxy failed, which says nothing about the venue."""
    return any(cls.__name__ in ("ProxyError", "InvalidProxyStatus") for cls in type(exc).__mro__)


def ws_error(exc: BaseException, source: str) -> FeedError:
    """Map a websocket failure to Blocked, RateLimited or FeedError.

    A handshake refused with HTTP 451 (or a 403 whose body names a region block) means the region is
    blocked; 429/418 means slow down, with the handshake's Retry-After when it sent one. Our own HTTP
    proxy refusing the tunnel is a plain FeedError, never Blocked or RateLimited. Works with websockets'
    InvalidStatus (response.status_code, .body, .headers), the older InvalidStatusCode (status_code,
    headers) and InvalidProxyStatus without importing websockets here. What is not an Exception
    (cancellation, KeyboardInterrupt) is raised again untouched."""
    if not isinstance(exc, Exception):
        raise exc
    if isinstance(exc, FeedError):
        return exc
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None) or getattr(exc, "status_code", None)
    if isinstance(status, int) and _from_proxy(exc):
        return FeedError(f"{source}: proxy refused the connection (HTTP {status})")
    body = getattr(response, "body", b"") or b""
    if isinstance(body, bytes):
        body = body[:4000].decode("utf-8", "replace")
    if isinstance(status, int):
        kind = classify_http(status, str(body))
        if kind == "blocked":
            return Blocked(f"{source}: blocked in this region (HTTP {status})")
        if kind == "rate_limited":
            headers = getattr(response, "headers", None)
            if headers is None:
                headers = getattr(exc, "headers", None)         # the older InvalidStatusCode
            return RateLimited(f"{source}: rate limited (HTTP {status})", _retry_after_header(headers))
        return FeedError(f"{source}: websocket handshake failed (HTTP {status})")
    return FeedError(f"{source}: {clean_text(type(exc).__name__)}: {clean_text(exc)}")
