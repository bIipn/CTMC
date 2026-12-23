"""News for the perps paper desk: the Forex Factory calendar and RSS/Atom headlines (docs/PERPS_SPEC.md 6.15).

Observation first. The monitor polls, tags and stores what it reads in data/perps-intel.sqlite, a file it
shares with polymarket.py. The engine reads `upcoming` (fed to events.EventCalendar, the only place event
windows are applied) and `features` (Snapshot.news). Nothing here places, signs or holds an order.

Everything a feed sends is untrusted: numbers are checked, text is length-limited and stripped of control
and format characters, XML is parsed with defusedxml only, and nothing is ever treated as instructions or
markup. Freshness is judged on the monitor's own clock, never on dates a publisher claims.
"""
from __future__ import annotations

import asyncio
import contextlib
import email.utils
import functools
import hashlib
import html
import json
import math
import re
import sqlite3
import stat
import threading
import time
import unicodedata
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from defusedxml import DefusedXmlException
from defusedxml import ElementTree as SafeET

from ctmc.perps import events
from ctmc.perps.config import PERPS_DEFAULTS
from ctmc.perps.feeds.base import classify_http, num
from ctmc.perps.models import EVENT_KINDS, SYMBOLS, FeedStatus, StoreError

SCHEMA_VERSION = 1                       # PRAGMA user_version of a file this code made
CATEGORIES = ("regulation", "etf", "security", "macro", "market", "listing")
DAY = 86400.0
DEFAULT_AFTER_MIN = 90.0                 # max(after) over events.windows_min at the defaults
TEXT_LIMIT = 200                         # titles and questions shown to the owner
DETAIL_LIMIT = 300                       # status details
CALENDAR_DAYS = 30                       # calendar rows and remembered headline keys are kept this long
SEEN_CAP = 50_000                        # remembered headline keys (dedupe beyond max_items)
FEED_ITEMS_CAP = 200                     # items read from one feed answer
CALENDAR_BYTES = 2_000_000
FEED_BYTES = 4_000_000
BUSY_MS = 250                            # 6.12: a writer waits this long for the file, never longer
MAX_FEEDS = 20                           # section 4: news.rss lists at most 20 feeds
FRESH_GAP_S = 1800.0                     # a feed silent longer than this: what it shows next is of unknown age
BLOCKED_WAIT_S = 3600.0                  # a region block does not lift in minutes
RATE_LIMIT_WAIT_S = 900.0                # "too many requests": leave that URL alone at least this long
WAIT_LIMIT_S = 3600.0                    # the longest wait any answer can set: Retry-After is cut to it
_NY = ZoneInfo("America/New_York")       # Forex Factory publishes New York weeks


# --- text ----------------------------------------------------------------------------------------

def _clean_text(value: Any, limit: int = TEXT_LIMIT) -> str:
    """Feed text made safe to show: one line, no control or format characters, at most `limit` characters.

    Stricter than feeds.base.clean_text: it also drops format characters (bidi overrides, zero-width
    spaces) and lone surrogates, which can disguise a headline in Telegram. Anything that is not text or a
    number reads as "".
    """
    if isinstance(value, bool) or not isinstance(value, (str, int, float)) or limit <= 0:
        return ""
    text = value if isinstance(value, str) else str(value)
    kept = []
    for ch in text[: limit * 8]:                      # bounded work on hostile input
        if ch.isspace():
            kept.append(" ")
        elif unicodedata.category(ch)[0] != "C":      # Cc, Cf, Cs, Co, Cn
            kept.append(ch)
    text = " ".join("".join(kept).split())
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


_B, _E = r"(?<![^\W_])", r"(?![^\W_])"           # word edges: letters and digits, not "_" or "$" or "#"


def _words(*alternatives: str) -> re.Pattern[str]:
    return re.compile(_B + "(?:" + "|".join(alternatives) + ")" + _E, re.IGNORECASE)


_ASSETS = (("BTC", _words(r"btc", r"bitcoins?")),
           ("ETH", _words(r"eth", r"ethereum", r"ether")),
           ("SOL", _words(r"sol", r"solana")),
           ("DOGE", _words(r"doge", r"dogecoin")),
           ("kPEPE", _words(r"pepe")),
           ("WIF", _words(r"wif", r"dogwifhat")),
           ("FARTCOIN", _words(r"fartcoin")),
           ("TRUMP", _words(r"trump")),
           # "hype", "near" and "pump" are everyday words in headlines, so those coins need their full names
           ("HYPE", _words(r"hyperliquid")),
           ("ZEC", _words(r"zec", r"zcash")),
           ("XRP", _words(r"xrp", r"ripple")),
           ("NEAR", _words(r"near protocol")),
           ("PUMP", _words(r"pump\.fun", r"pumpfun")),
           ("ENA", _words(r"ethena")),
           ("ONDO", _words(r"ondo")),
           ("WLD", _words(r"worldcoin")))

_CATEGORY_WORDS = {
    "regulation": _words(r"sec", r"cftc", r"regulat\w*", r"sues?", r"sued", r"suing", r"lawsuits?", r"courts?",
                         r"judges?", r"bans?", r"banned", r"banning", r"bills?", r"senate", r"congress\w*",
                         r"lawmakers?", r"legislat\w*", r"laws?", r"enforcement", r"sanction\w*", r"charges?",
                         r"charged", r"indict\w*", r"probes?", r"subpoena\w*", r"licen[cs]\w*", r"mica",
                         r"compliance"),
    "etf": _words(r"etfs?", r"etps?", r"etns?", r"exchange[- ]traded"),
    "security": _words(r"hack\w*", r"exploit\w*", r"breach\w*", r"stole", r"stolen", r"steal\w*", r"theft",
                       r"heists?", r"drain\w*", r"attack\w*", r"phishing", r"scams?", r"rug[- ]?pulls?",
                       r"depeg\w*", r"vulnerabilit\w*", r"compromised", r"ransomware", r"malware"),
    "macro": _words(r"fed", r"federal reserve", r"fomc", r"powell", r"cpi", r"ppi", r"pce", r"inflation",
                    r"interest[- ]rates?", r"rate (?:cuts?|hikes?|decisions?)", r"jobs report", r"payrolls?",
                    r"nfp", r"unemployment", r"gdp", r"recessions?", r"(?:treasury|bond) yields?", r"tariffs?",
                    r"central banks?", r"ecb", r"boj", r"dxy"),
    "market": _words(r"prices?", r"rall(?:y|ies|ied|ying)", r"surg\w*", r"soar\w*", r"jump\w*", r"climb\w*",
                     r"slides?", r"slid", r"sliding", r"slump\w*", r"plung\w*", r"crash\w*", r"tumbl\w*",
                     r"drops?", r"dropped", r"dips?", r"dipped", r"falls?", r"fell", r"falling",
                     r"record highs?", r"all[- ]time highs?", r"ath", r"tops?", r"topped", r"breakouts?",
                     r"breaks? out", r"rebound\w*", r"liquidations?", r"sell[- ]?offs?", r"inflows?",
                     r"outflows?", r"volatil\w*", r"bull\w*", r"bear\w*"),
    "listing": _words(r"list", r"lists", r"listed", r"listings?", r"delist\w*"),
}

_POSITIVE = """surge surges surged surging soar soars soared soaring rally rallies rallied rallying jump jumps
jumped climb climbs climbed gain gains gained rise rises rose rising record records approve approves approved
approval bullish rebound rebounds rebounded recover recovers recovered recovery boost boosts boosted inflow
inflows top tops topped breakout breakouts"""
_NEGATIVE = """hack hacks hacked exploit exploits exploited stolen stole steal steals drain drains drained crash
crashes crashed plunge plunges plunged slide slides slid slump slumps slumped tumble tumbles tumbled drop drops
dropped dip dips dipped slip slips slipped fall falls fell decline declines declined loss losses sink sinks sank
plummet plummets plummeted bearish reject rejects rejected rejection ban bans banned sue sues sued lawsuit
lawsuits fraud scam scams outflow outflows liquidation liquidations delist delists delisted dump dumps dumped
selloff breach breaches breached attack attacked"""
_LEXICON = {**dict.fromkeys(_POSITIVE.split(), 1), **dict.fromkeys(_NEGATIVE.split(), -1)}
_NEGATORS = frozenset("""not no never fail fails failed without won't doesn't didn't isn't aren't cannot can't
unable""".split())
_TOKEN = re.compile(r"[a-z]+(?:'[a-z]+)?")


def tag_assets(title: str) -> list[str]:
    """The coins a headline names (word-bounded, any case): "wBTC" or "stETH" name none."""
    if not isinstance(title, str):
        return []
    return [sym for sym, pattern in _ASSETS if pattern.search(title)]


def _tag_categories(title: str) -> list[str]:
    """The categories a headline falls in, in the fixed CATEGORIES order."""
    if not isinstance(title, str):
        return []
    return [name for name in CATEGORIES if _CATEGORY_WORDS[name].search(title)]


def sentiment(title: str) -> float:
    """Mean of +1/-1 lexicon hits in -1..1 (0.0 with none); a negator flips the next hit within 3 words.

    Deliberately small and inspectable: it is an observation feature, never a trading rule on its own.
    """
    if not isinstance(title, str):
        return 0.0
    tokens = _TOKEN.findall(title[:1000].lower().replace("\u2019", "'"))[:100]
    total, hits, window = 0, 0, 0
    for token in tokens:
        if token in _NEGATORS:
            window = 3
            continue
        score = _LEXICON.get(token)
        if score is None:
            window = max(0, window - 1)
            continue
        total += -score if window else score
        hits += 1
        window = 0
    return total / hits if hits else 0.0


# --- dates ---------------------------------------------------------------------------------------

_ISO = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})"
                  r"(?:[T ]([0-9]{2}):([0-9]{2})(?::([0-9]{2})(?:[.,]([0-9]{1,9}))?)?"
                  r"(Z|z|[+-][0-9]{2}(?::?[0-9]{2})?)?)?")


def _iso_ts(value: Any, *, date_only: bool = False, naive_utc: bool = False,
            years: tuple[int, int] = (2000, 2100)) -> float | None:
    """Epoch seconds for an ISO-8601 date-time, or None when it is not one we can trust.

    A time must carry its offset unless `naive_utc` (feed dates, read as UTC); a bare date counts only with
    `date_only` (UTC midnight). Out-of-range years are typos, not dates.
    """
    if not isinstance(value, str) or len(value) > 64:
        return None
    match = _ISO.fullmatch(value.strip())
    if match is None:
        return None
    year, month, day, hour, minute, second, frac, offset = match.groups()
    if hour is None and not date_only:
        return None
    if hour is not None and offset is None and not naive_utc:
        return None
    try:
        tzinfo = timezone.utc
        if offset and offset not in ("Z", "z"):
            digits = offset[1:].replace(":", "")
            hours, minutes = int(digits[:2]), int(digits[2:] or 0)
            if hours > 23 or minutes > 59:
                return None
            delta = timedelta(hours=hours, minutes=minutes)
            tzinfo = timezone(-delta if offset[0] == "-" else delta)
        micro = int((frac or "0")[:6].ljust(6, "0"))
        stamp = datetime(int(year), int(month), int(day), int(hour or 0), int(minute or 0), int(second or 0),
                         micro, tzinfo=tzinfo)
    except ValueError:
        return None
    if not years[0] <= stamp.year <= years[1]:
        return None
    return stamp.timestamp()


def _feed_date(text: str) -> float | None:
    """A publisher's date (RSS RFC 822 or Atom ISO), kept for display only and never used for decisions."""
    text = text.strip()
    if not text or len(text) > 64:
        return None
    ts = _iso_ts(text, date_only=True, naive_utc=True, years=(1995, 2100))
    if ts is not None:
        return ts
    try:
        stamp = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if stamp is None:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    if not 1995 <= stamp.year <= 2100:
        return None
    try:
        return stamp.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


# --- the calendar --------------------------------------------------------------------------------

def parse_calendar(body: bytes | str) -> tuple[list[dict], tuple[float, float], int]:
    """Forex Factory's weekly JSON -> (high-impact USD events, (first, last) ts of every readable row, rows skipped).

    Events are {"title", "ts", "impact": "High", "kind"} in the answer's order, without repeats. The span
    covers every readable row, other countries included, so a re-poll can replace exactly the days the
    answer covers. Raises ValueError with a plain reason when the answer as a whole is unusable.
    """
    try:
        rows = json.loads(body)
    except (ValueError, RecursionError, TypeError):
        raise ValueError("answer is not valid JSON") from None
    if not isinstance(rows, list):
        raise ValueError("answer is not a list of events")
    if not rows:
        raise ValueError("answer has no events")
    kept: list[dict] = []
    seen: set[tuple[float, str]] = set()
    stamps: list[float] = []
    skipped = 0
    for row in rows:
        if not isinstance(row, dict):
            skipped += 1
            continue
        raw_title, country, impact = row.get("title"), row.get("country"), row.get("impact")
        title = _clean_text(raw_title) if isinstance(raw_title, str) else ""
        ts = _iso_ts(row.get("date"))
        if not title or not isinstance(country, str) or not isinstance(impact, str) or ts is None:
            skipped += 1
            continue
        stamps.append(ts)
        if country.strip().upper() != "USD" or impact.strip().lower() != "high" or (ts, title) in seen:
            continue
        seen.add((ts, title))
        kept.append({"title": title, "ts": ts, "impact": "High", "kind": events.classify(title)})
    if not stamps:
        raise ValueError(f"no readable rows in the answer (0 of {len(rows)} rows)")
    return kept, (min(stamps), max(stamps)), skipped


def _new_york_days(first: float, last: float) -> tuple[float, float]:
    """[midnight of the first day, midnight after the last day) in New York, as epoch seconds."""
    start = datetime.fromtimestamp(first, _NY).date()
    end = datetime.fromtimestamp(last, _NY).date() + timedelta(days=1)
    return (datetime(start.year, start.month, start.day, tzinfo=_NY).timestamp(),
            datetime(end.year, end.month, end.day, tzinfo=_NY).timestamp())


# --- headlines -----------------------------------------------------------------------------------

_TAG = re.compile(r"<[^<>]{0,500}>")
_RDF_ABOUT = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about"
_DATE_FIELDS = ("published", "pubDate", "date", "issued", "updated", "modified")


def _local(tag: Any) -> str:
    """An element's name without its namespace ("" for comments and processing instructions)."""
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _child(element: Any, name: str) -> Any:
    for child in element:
        if _local(child.tag) == name:
            return child
    return None


def _text(element: Any, limit: int = 5000) -> str:
    return "".join(element.itertext())[:limit] if element is not None else ""


def _safe_link(value: str) -> str | None:
    """A plain http(s) link with a host, or None: no javascript:, no spaces, nothing to trip a client."""
    url = value.strip()
    if not url or len(url) > 1000 or any(ch.isspace() or unicodedata.category(ch)[0] == "C" for ch in url):
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not host:
        return None
    return url


def _item_link(element: Any) -> str | None:
    for child in element:
        if _local(child.tag) != "link":
            continue
        href = child.get("href")
        if href is not None:                                   # Atom: the alternate link is the article
            if (child.get("rel") or "alternate").strip().lower() != "alternate":
                continue
            link = _safe_link(href)
        else:                                                  # RSS: the link is the element's text
            link = _safe_link(_text(child, 2000))
        if link:
            return link
    return None


def _feed_item(element: Any) -> dict | None:
    raw = html.unescape(_text(_child(element, "title")))      # titles often arrive HTML-escaped twice
    title = _clean_text(_TAG.sub(" ", raw).replace("<", " ").replace(">", " "))
    if not title:
        return None
    guid = None
    for name in ("guid", "id"):
        found = _child(element, name)
        if found is not None and (value := _clean_text(_text(found, 2000), 500)):
            guid = value
            break
    if guid is None and element.get(_RDF_ABOUT):
        guid = _clean_text(element.get(_RDF_ABOUT), 500) or None
    published = None
    for name in _DATE_FIELDS:
        found = _child(element, name)
        if found is not None and (published := _feed_date(_text(found, 200))) is not None:
            break
    return {"title": title, "guid": guid, "link": _item_link(element), "published": published}


def parse_feed(body: bytes | str) -> list[dict]:
    """An RSS 2.0, RSS 1.0 (RDF) or Atom answer -> [{"title", "guid", "link", "published"}], at most 200.

    Parsed with defusedxml only: entity tricks and external references are refused, never expanded.
    Raises ValueError with a plain reason for an answer that is not a usable feed.
    """
    try:
        root = SafeET.fromstring(body)
    except DefusedXmlException:
        raise ValueError("unsafe XML refused") from None
    except (SafeET.ParseError, ValueError, LookupError, TypeError):
        raise ValueError("not well-formed XML") from None
    kind = _local(root.tag)
    if kind == "feed":
        elements = [child for child in root if _local(child.tag) == "entry"]
    elif kind in ("rss", "RDF"):
        elements = []
        for child in root:
            if _local(child.tag) == "item":
                elements.append(child)
            elif _local(child.tag) == "channel":
                elements.extend(c for c in child if _local(c.tag) == "item")
    else:
        raise ValueError("not an RSS or Atom feed")
    items = []
    for element in elements[:FEED_ITEMS_CAP]:
        item = _feed_item(element)
        if item is not None:
            items.append(item)
    return items


def _item_key(item: dict) -> str:
    """Dedupe key: a hash of the guid, else the link, else the title (it lives in the file only)."""
    if item.get("guid"):
        basis = "guid:" + item["guid"]
    elif item.get("link"):
        basis = "link:" + item["link"]
    else:
        basis = "title:" + item["title"]
    return hashlib.sha256(basis.encode("utf-8", "replace")).hexdigest()


def _host(url: str) -> str:
    try:
        return urlsplit(url).hostname or _clean_text(url, 60)
    except ValueError:
        return _clean_text(url, 60)


# --- fetching ------------------------------------------------------------------------------------

class _Failure(Exception):
    """A poll that got nothing usable: `detail` is for the owner, `wait_s` how long to leave the URL alone."""

    def __init__(self, detail: str, wait_s: float = 0.0) -> None:
        super().__init__(detail)
        self.detail = detail
        self.wait_s = wait_s


def _too_large(limit: int) -> _Failure:
    return _Failure(f"answer too large (over {limit // 1_000_000} MB)")


async def _read_capped(resp: httpx.Response, limit: int, *, truncate: bool = False) -> bytes:
    chunks, size = [], 0
    async for chunk in resp.aiter_bytes():
        size += len(chunk)
        if size > limit:
            if not truncate:
                raise _too_large(limit)
            chunks.append(chunk[: len(chunk) - (size - limit)])
            break
        chunks.append(chunk)
    return b"".join(chunks)


async def _get(http: httpx.AsyncClient, url: str, limit: int, params: dict | None = None) -> bytes:
    """GET with a size cap; every way it can fail becomes a _Failure in plain words."""
    try:
        async with http.stream("GET", url, params=params, timeout=20.0) as resp:
            status = resp.status_code
            if not 200 <= status < 300:
                head = (await _read_capped(resp, 4000, truncate=True)).decode("utf-8", "replace")
                verdict = classify_http(status, head)
                if verdict == "blocked":
                    raise _Failure(f"blocked in this region (HTTP {status})", BLOCKED_WAIT_S)
                if verdict == "rate_limited":
                    asked = num(resp.headers.get("retry-after"))
                    wait = max(RATE_LIMIT_WAIT_S,
                               min(asked, WAIT_LIMIT_S) if asked is not None and asked > 0 else 0.0)
                    raise _Failure(f"HTTP {status} (asked to slow down: next try in {math.ceil(wait / 60)} min)",
                                   wait)
                raise _Failure(f"HTTP {status}")
            declared = num(resp.headers.get("content-length"))
            if declared is not None and declared > limit:
                raise _too_large(limit)
            return await _read_capped(resp, limit)
    except _Failure:
        raise
    except httpx.TimeoutException:
        raise _Failure("timed out") from None
    except httpx.TransportError:
        raise _Failure("connection failed") from None
    except (httpx.HTTPError, httpx.InvalidURL, httpx.StreamError) as exc:
        raise _Failure(f"request failed ({type(exc).__name__})") from None


# --- health and scheduling -----------------------------------------------------------------------

def _json_number(value: Any) -> float | None:
    """A finite float from a decoded JSON (or SQLite) value, else None: bools, text, NaN and infinities,
    and integers too big for a float, which JSON allows and math.isfinite would raise OverflowError on."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        out = float(value)
    except OverflowError:
        return None
    return out if math.isfinite(out) else None


@dataclass(frozen=True, slots=True)
class _Health:
    """What status() shows for one source; saved in the file so read-only openers see it too."""

    last_ok: float | None = None        # our clock at the last successful poll
    error: str = ""                     # why the last poll failed ("" after a success)
    summary: str = ""                   # what the last successful poll found
    attempted: bool = False

    def to_json(self) -> str:
        return json.dumps({"last_ok": self.last_ok, "error": self.error, "summary": self.summary,
                           "attempted": self.attempted})

    @classmethod
    def from_json(cls, text: Any) -> _Health | None:
        try:
            data = json.loads(text) if isinstance(text, str) and len(text) <= 10_000 else None
        except (ValueError, RecursionError):
            return None
        if not isinstance(data, dict):
            return None
        last_ok, error = data.get("last_ok"), data.get("error", "")
        summary, attempted = data.get("summary", ""), data.get("attempted", False)
        stamp = None if last_ok is None else _json_number(last_ok)
        if last_ok is not None and stamp is None:
            return None
        if not isinstance(error, str) or not isinstance(summary, str) or not isinstance(attempted, bool):
            return None
        return cls(stamp, _clean_text(error, DETAIL_LIMIT), _clean_text(summary, DETAIL_LIMIT), attempted)


def _ago(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 120 * 60:
        return f"{int(seconds // 60)} min ago"
    if seconds < 48 * 3600:
        return f"{int(seconds // 3600)} h ago"
    return f"{int(seconds // DAY)} days ago"


def _render(health: _Health | None, now: float, limit: float) -> tuple[bool, str]:
    """(ok, detail) for a FeedStatus: ok only after a successful poll whose data is still fresh."""
    if health is None or (not health.attempted and health.last_ok is None):
        return False, "not fetched yet"
    if health.error:
        detail = health.error
        if health.last_ok is not None:
            detail += f"; last good data {_ago(now - health.last_ok)}"
        return False, _clean_text(detail, DETAIL_LIMIT)
    if health.last_ok is None:
        return False, "not fetched yet"
    age = now - health.last_ok
    if not age <= limit:
        return False, f"no fresh data: last good data {_ago(age)}"
    return True, health.summary or "ok"


def _crash_detail(exc: BaseException) -> str:
    text = _clean_text(str(exc), 200)
    return f"poll failed unexpectedly ({type(exc).__name__}: {text})" if text else \
        f"poll failed unexpectedly ({type(exc).__name__})"


def _first_due(health: _Health, interval: float, now: float) -> float:
    """When a (re)started writer first polls: at once, unless its last poll was good and younger than the
    interval, so a restart loop never asks a public source more often than the settings allow. A wait that
    a source asked for (a 429, a region block) is saved and restored on its own (_stored_waits)."""
    if health.error or health.last_ok is None:
        return now
    return min(now + interval, max(now, health.last_ok + interval))   # a clock that went back waits one interval


class _Schedule:
    """Next poll time: the interval after a success; 60 s doubling after failures, never past the interval."""

    def __init__(self, interval: float) -> None:
        self.interval = interval
        self.failures = 0

    def after(self, now: float, ok: bool) -> float:
        if ok:
            self.failures = 0
            return now + self.interval
        self.failures += 1
        return now + min(self.interval, 60.0 * 2 ** min(self.failures - 1, 16))


# --- settings ------------------------------------------------------------------------------------

def _section(cfg: Any, name: str) -> dict:
    """The section over its defaults, so a key left out keeps the shipped value."""
    if not isinstance(cfg, Mapping):
        raise ValueError(f"the {name} settings must be a mapping, got {type(cfg).__name__}")
    return {**PERPS_DEFAULTS[name], **cfg}


def _finite(value: Any, name: str, *, nonneg: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
            or (nonneg and value < 0):
        raise ValueError(f"{name} must be a finite{' non-negative' if nonneg else ''} number, got {value!r}")
    return float(value)


def _interval(value: Any, name: str, minimum: float) -> float:
    """A poll interval of at least `minimum` seconds (section 4): a typo must not hammer a public source."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < minimum:
        raise ValueError(f"{name} must be at least {minimum:g} seconds, got {value!r}")
    return float(value)


def _whole(value: Any, name: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise ValueError(f"{name} must be a whole number from {lo} to {hi}, got {value!r}")
    return value


def _url_setting(value: Any, name: str) -> str:
    """An https URL with a host (section 4): plain http would let anyone on the path rewrite what we read."""
    ok = isinstance(value, str) and value.startswith("https://") and len(value) <= 500 \
        and not any(ch.isspace() or unicodedata.category(ch)[0] == "C" for ch in value)
    if ok:
        try:
            ok = bool(urlsplit(value).hostname)
        except ValueError:
            ok = False
    if not ok:
        raise ValueError(f"{name} must be an https:// URL, got {value!r}")
    return value


def _stale_limits(value: Any) -> dict[str, float]:
    """stale_after_s over its defaults; every given limit must be a positive number of seconds."""
    limits = {k: float(v) for k, v in PERPS_DEFAULTS["stale_after_s"].items()}
    if value is None:
        return limits
    if not isinstance(value, Mapping):
        raise ValueError(f"stale_after_s must map feed kinds to seconds, got {type(value).__name__}")
    for kind, limit in value.items():
        if isinstance(limit, bool) or not isinstance(limit, (int, float)) or not math.isfinite(limit) or limit <= 0:
            raise ValueError(f"stale_after_s.{kind} must be a positive number of seconds, got {limit!r}")
        limits[str(kind)] = float(limit)
    return limits


def _after_minutes(cfg: Mapping) -> float:
    if "after_min" not in cfg:
        return DEFAULT_AFTER_MIN
    value = cfg["after_min"]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError(f"after_min must be a non-negative number of minutes, got {value!r}")
    return float(value)


# --- the intel file ------------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE news_calendar (ts REAL NOT NULL, title TEXT NOT NULL, impact TEXT NOT NULL, kind TEXT NOT NULL,
                            PRIMARY KEY (ts, title));
CREATE TABLE news_items (id INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE, title TEXT NOT NULL,
                         source TEXT NOT NULL, link TEXT, first_seen REAL NOT NULL, published REAL,
                         assets TEXT NOT NULL, categories TEXT NOT NULL, sentiment REAL NOT NULL,
                         fresh INTEGER NOT NULL);
CREATE INDEX news_items_first_seen ON news_items (first_seen);
CREATE TABLE news_seen (key TEXT PRIMARY KEY, ts REAL NOT NULL);
CREATE INDEX news_seen_ts ON news_seen (ts);
CREATE TABLE news_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE pm_kept (grp TEXT NOT NULL, rank INTEGER NOT NULL, market_id TEXT NOT NULL, question TEXT NOT NULL,
                      volume_24h REAL, end_ts REAL, PRIMARY KEY (grp, rank));
CREATE TABLE pm_snapshots (market_id TEXT NOT NULL, ts REAL NOT NULL, price REAL NOT NULL,
                           PRIMARY KEY (market_id, ts));
CREATE INDEX pm_snapshots_ts ON pm_snapshots (ts);
CREATE TABLE pm_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def _schema_statements() -> list[str]:
    return [stmt.strip() for stmt in _SCHEMA.split(";") if stmt.strip()]


def _layout(conn: sqlite3.Connection) -> dict[str, tuple[str, ...]]:
    """{table or view: (type, column names...)} for everything but SQLite's own tables."""
    names = conn.execute("SELECT name, type FROM sqlite_master WHERE type IN ('table', 'view') "
                         "AND substr(name, 1, 7) != 'sqlite_' ORDER BY name").fetchall()
    return {name: (kind, *(row[0] for row in conn.execute("SELECT name FROM pragma_table_info(?)", (name,))))
            for name, kind in names}


@functools.lru_cache(maxsize=1)
def _expected_layout() -> dict[str, tuple[str, ...]]:
    memory = sqlite3.connect(":memory:")
    try:
        for stmt in _schema_statements():
            memory.execute(stmt)
        return _layout(memory)
    finally:
        memory.close()


_SQLITE_MAGIC = b"SQLite format 3\x00"
_MIN_DB_BYTES = 512                      # SQLite's smallest page: anything shorter is not a database


def _names(names: Sequence[str], limit: int = 5) -> str:
    """A few object names from a file we did not make, cleaned: they are untrusted text."""
    shown = [_clean_text(name, 40) or "?" for name in names[:limit]]
    more = len(names) - limit
    return ", ".join(shown) + (f" and {more} more" if more > 0 else "")


class _IntelDB:
    """data/perps-intel.sqlite for one owner: one connection, WAL, versioned, per the 6.12 connection rules.

    A writer creates the full schema (news_ and pm_ tables) on a new or empty file and opens a version-1
    file that has exactly those tables; anything else raises StoreError and is left exactly as it was, with
    no -wal or -shm file added beside it. A read-only opener uses mode=ro by URI: it never creates the file
    or runs a writing pragma, and picks up a file created later.
    """

    def __init__(self, path: str | Path, readonly: bool) -> None:
        self.path = Path(path)
        self.readonly = readonly
        self.conn: sqlite3.Connection | None = None
        self.refused = ""                  # why a file that appeared later was not opened (read-only)
        self._closed = False
        self._lock = threading.RLock()
        if readonly:
            self._open_reader()
        else:
            self._open_writer()

    def _refuse(self, why: str) -> StoreError:
        return StoreError(f"the intel file {self.path} {why}; it was left as it is")

    def _verdict(self, conn: sqlite3.Connection) -> str:
        """"ours" or "blank"; StoreError for a file this code did not make. OperationalError passes through."""
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            app_id = conn.execute("PRAGMA application_id").fetchone()[0]
            objects = [row[0] for row in conn.execute("SELECT name FROM sqlite_master ORDER BY name")]
            layout = _layout(conn)
        except sqlite3.OperationalError:
            raise
        except sqlite3.DatabaseError as exc:
            raise self._refuse(f"is not a database this code can use ({_clean_text(str(exc), 120)})") from None
        if app_id:
            raise self._refuse(f"is marked as another program's database (application id {app_id})")
        if version == 0 and not objects:
            return "blank"
        if version == 0:
            shown = [name for name in objects if not str(name).startswith("sqlite_")] or objects
            raise self._refuse(f"holds tables this code did not make ({_names(shown)}) and no schema version")
        if version != SCHEMA_VERSION:
            raise self._refuse(f"has schema version {version}, not {SCHEMA_VERSION}")
        expected = _expected_layout()
        if layout != expected:
            foreign = [name for name in layout if layout[name] != expected.get(name)]
            if foreign:
                raise self._refuse(f"has tables this code did not make ({_names(foreign)})")
            raise self._refuse(f"lacks tables this code makes ({_names(sorted(set(expected) - set(layout)))})")
        return "ours"

    def _has(self, suffix: str) -> bool:
        """A non-empty -wal or -journal file beside the intel file."""
        try:
            return self.path.with_name(self.path.name + suffix).stat().st_size > 0
        except OSError:
            return False

    def _on_disk(self) -> str:
        """"missing", "empty" or "sqlite", judged from the bytes on disk before SQLite opens anything.

        SQLite reads a short file as an empty database (and would write a schema over it), and replays a
        write-ahead log left beside an empty or missing file into the new one: both are refused here.
        """
        try:
            info = self.path.stat()
        except (FileNotFoundError, NotADirectoryError):
            state = "missing"
        except OSError as exc:
            raise self._refuse(f"could not be checked ({_clean_text(exc.strerror or str(exc), 120)})") from None
        else:
            if not stat.S_ISREG(info.st_mode):
                raise self._refuse("is not a regular file")
            state = "empty" if info.st_size == 0 else "sqlite"
        if state == "sqlite":
            try:
                with open(self.path, "rb") as handle:
                    head = handle.read(len(_SQLITE_MAGIC))
            except OSError as exc:
                raise self._refuse(f"could not be read ({_clean_text(exc.strerror or str(exc), 120)})") from None
            if info.st_size < _MIN_DB_BYTES or head != _SQLITE_MAGIC:
                raise self._refuse("is not an SQLite database")
        elif self._has("-wal"):
            raise self._refuse(f"is {state} but a leftover write-ahead log ({self.path.name}-wal) sits beside it")
        return state

    def _connect_ro(self, *, immutable: bool = False) -> sqlite3.Connection:
        """Read-only by URI. `immutable` takes no locks and leaves no -wal/-shm file: for a first look only."""
        uri = self.path.resolve().as_uri() + ("?mode=ro&immutable=1" if immutable else "?mode=ro")
        return sqlite3.connect(uri, uri=True, timeout=3.0, isolation_level=None, check_same_thread=False)

    def _judge(self, *, immutable: bool) -> str:
        """The verdict of a short read-only look at the file."""
        probe = self._connect_ro(immutable=immutable)
        try:
            return self._verdict(probe)
        finally:
            probe.close()

    def _open_reader(self) -> None:
        if self._on_disk() != "sqlite" or self._has("-journal"):
            return                             # nothing yet, or a writer mid-way through creating it: later
        try:
            if not self._has("-wal") and self._judge(immutable=True) == "blank":
                return
            conn = self._connect_ro()
        except sqlite3.Error:                  # busy or not readable right now: the next read tries again
            return
        try:
            verdict = self._verdict(conn)
        except sqlite3.OperationalError:
            conn.close()
            return
        except StoreError:
            conn.close()
            raise
        if verdict == "blank":                 # a writer is creating it: read it once it has the schema
            conn.close()
            return
        self.conn = conn

    def _open_writer(self) -> None:
        state = self._on_disk()
        if state == "sqlite":                  # judged read-only first: a foreign file is never opened to write
            try:
                self._judge(immutable=not self._has("-wal") and not self._has("-journal"))
            except sqlite3.Error as exc:
                raise self._refuse(f"could not be read ({_clean_text(str(exc), 120)})") from None
        elif state == "missing":
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise self._refuse(f"has no folder that can be created ({exc})") from None
        try:
            conn = sqlite3.connect(str(self.path), timeout=BUSY_MS / 1000, isolation_level=None,
                                   check_same_thread=False)
        except sqlite3.Error as exc:
            raise self._refuse(f"could not be opened ({exc})") from None
        try:
            conn.execute(f"PRAGMA busy_timeout = {BUSY_MS}")
            conn.execute("BEGIN IMMEDIATE")
            try:
                if self._verdict(conn) == "blank":
                    for stmt in _schema_statements():
                        conn.execute(stmt)
                    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        except StoreError:
            conn.close()
            raise
        except sqlite3.Error as exc:
            conn.close()
            raise self._refuse(f"could not be prepared ({exc})") from None
        self.conn = conn

    def _current(self) -> sqlite3.Connection | None:
        if self.readonly and self.conn is None and not self._closed:
            try:                               # a file made (or fixed) after we started is picked up
                self._open_reader()
                self.refused = ""
            except StoreError as exc:
                self.refused = _clean_text(str(exc), DETAIL_LIMIT)
        return self.conn

    def rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        """Rows of one read; raises sqlite3.Error when there is no file (yet) or it cannot be read."""
        with self._lock:
            conn = self._current()
            if conn is None:
                raise sqlite3.OperationalError("the intel file is not open")
            return conn.execute(sql, params).fetchall()

    @contextlib.contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """One explicit BEGIN IMMEDIATE ... COMMIT; callers never await inside it."""
        with self._lock:
            conn = self.conn
            if self.readonly or conn is None:
                raise sqlite3.OperationalError("the intel file is open read-only")
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("ROLLBACK")
                raise

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self.conn is not None:
                self.conn.close()
                self.conn = None

    def __del__(self) -> None:                 # an owner dropped without close() still lets the file go
        try:
            if self.conn is not None:
                self.conn.close()
        except Exception:                      # noqa: BLE001 - never raise from a finalizer
            pass


def _put_meta(conn: sqlite3.Connection, table: str, key: str, value: str) -> None:
    conn.execute(f"INSERT OR REPLACE INTO {table} (key, value) VALUES (?, ?)", (key, value))


def _stored_health(db: _IntelDB, table: str, kind: str) -> _Health | None:
    """The health a writer saved, read back (None = never saved, or no file yet)."""
    try:
        rows = db.rows(f"SELECT value FROM {table} WHERE key = ?", (kind,))
    except sqlite3.Error:
        return _Health(None, db.refused, "", True) if db.refused else None
    if not rows:
        return None
    return _Health.from_json(rows[0][0]) or _Health(None, "the saved status could not be read", "", True)


_WAITS_KEY = "waits"                     # meta key: {url: our clock time before which it is not asked again}
_CAL_END_KEY = "calendar_until"          # meta key: the end of the New York days the last good answer covered


def _save_health(db: _IntelDB, table: str, kind: str, health: _Health, waits: str | None = None) -> None:
    """Best effort: a busy file must not turn one failed poll into a crash. `waits` (from _waits_json) is
    saved in the same write, so a restart keeps a wait that the failure asked for."""
    with contextlib.suppress(sqlite3.Error):
        with db.tx() as conn:
            _put_meta(conn, table, kind, health.to_json())
            if waits is not None:
                _put_meta(conn, table, _WAITS_KEY, waits)


def _waits_json(waits: Mapping[str, float], now: float) -> str:
    """The waits still in force at `now`, as saved beside the status."""
    return json.dumps({url: until for url, until in sorted(waits.items()) if until > now})


def _stored_waits(db: _IntelDB, table: str, now: float, urls: Sequence[str]) -> dict[str, float]:
    """The waits a writer saved before a restart that still apply at `now`, for URLs still configured.

    Without them a restart loop would ask again, at every start, a source that asked us to slow down or
    blocked us. A saved time further ahead than any answer can ask (a clock that went back) is cut to
    WAIT_LIMIT_S from now; anything unreadable counts as no wait.
    """
    try:
        rows = db.rows(f"SELECT value FROM {table} WHERE key = ?", (_WAITS_KEY,))
        data = json.loads(rows[0][0]) if rows else {}
    except (sqlite3.Error, ValueError, RecursionError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    waits = {url: _json_number(until) for url, until in data.items() if url in urls}
    return {url: min(until, now + WAIT_LIMIT_S) for url, until in waits.items() if until is not None and until > now}


def _db_detail(exc: sqlite3.Error) -> str:
    text = str(exc)
    if "locked" in text.lower() or "busy" in text.lower():
        return f"intel file busy: another writer held it longer than {BUSY_MS} ms"
    return f"intel file error: {_clean_text(text, 120)}"


class _Unreadable(Exception):
    """A stored row that is not what this code writes: the answer is unknown, never a guess."""


def _stored_list(text: Any) -> list[str]:
    try:
        value = json.loads(text) if isinstance(text, str) and len(text) <= 2000 else None
    except (ValueError, RecursionError):
        value = None
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise _Unreadable("a stored tag list")
    return value


def _stored_number(value: Any, *, optional: bool = False) -> float | None:
    if value is None and optional:
        return None
    out = _json_number(value)
    if out is None:
        raise _Unreadable("a stored number")
    return out


# --- the monitor ---------------------------------------------------------------------------------

class NewsMonitor:
    """Polls the Forex Factory calendar and the configured RSS/Atom feeds; answers from the intel file.

    With `http=None` it opens the file read-only and never polls (the desk, `perps status`).
    """

    def __init__(self, ncfg: dict, http: httpx.AsyncClient | None, path: str | Path,
                 clock=time.time, sleep=asyncio.sleep) -> None:
        cfg = _section(ncfg, "news")                 # the bounds are section 4's, checked again here
        self._cal_url = _url_setting(cfg.get("calendar_url"), "calendar_url")
        self._cal_poll_s = _interval(cfg.get("calendar_poll_s"), "calendar_poll_s", 300)
        rss = cfg.get("rss")
        if not isinstance(rss, (list, tuple)):
            raise ValueError(f"rss must be a list of feed URLs, got {rss!r}")
        if len(rss) > MAX_FEEDS:
            raise ValueError(f"rss must list at most {MAX_FEEDS} feed URLs, got {len(rss)}")
        self._rss = list(dict.fromkeys(_url_setting(url, "rss") for url in rss))
        self._rss_poll_s = _interval(cfg.get("rss_poll_s"), "rss_poll_s", 30)
        self._max_items = _whole(cfg.get("max_items"), "max_items", 10, 10_000)
        self._after_min = _after_minutes(cfg)
        self._stale = _stale_limits(cfg.get("stale_after_s"))
        self.http = http
        self.clock = clock
        self.sleep = sleep
        self._db = _IntelDB(path, readonly=http is None)
        self._wait_until: dict[str, float] = {}
        self._feed_errors: dict[str, str] = {}
        self._outcome: dict[str, bool | None] = {"calendar": None, "headlines": None}
        self._health = {"calendar": _Health(), "headlines": _Health()}
        self._feeds_ok: dict[str, float] = {}
        if http is not None:                   # a writer's own health is authoritative from here on
            for kind in self._health:
                self._health[kind] = _stored_health(self._db, "news_meta", kind) or _Health()
            self._feeds_ok = self._stored_feeds()
            self._wait_until = _stored_waits(self._db, "news_meta", self.clock(), (self._cal_url, *self._rss))

    # -- polling --

    def _stored_feeds(self) -> dict[str, float]:
        try:
            rows = self._db.rows("SELECT value FROM news_meta WHERE key = 'feeds'")
            data = json.loads(rows[0][0]) if rows else {}
        except (sqlite3.Error, ValueError, RecursionError, TypeError):
            return {}
        if not isinstance(data, dict):
            return {}
        stamps = {url: _json_number(ts) for url, ts in data.items() if isinstance(url, str)}
        return {url: ts for url, ts in stamps.items() if ts is not None}

    def _waiting(self, url: str) -> bool:
        return self.clock() < self._wait_until.get(url, -math.inf)

    def _note_wait(self, url: str, wait_s: float) -> None:
        if wait_s > 0:
            self._wait_until[url] = self.clock() + wait_s

    def _fail(self, kind: str, detail: str, *, save: bool = True) -> None:
        """Record a failed poll: the old data stays (it ages out on its own) and status says what went wrong.

        `save=False` after the file itself failed: a second write would only wait out busy_timeout again.
        """
        old = self._health[kind]
        self._health[kind] = _Health(old.last_ok, _clean_text(detail, DETAIL_LIMIT) or "poll failed",
                                     old.summary, True)
        self._outcome[kind] = False
        if save:                               # with the waits, so a restart does not ask again too soon
            waits = _waits_json(self._wait_until, self.clock())
            _save_health(self._db, "news_meta", kind, self._health[kind], waits)

    async def poll_calendar(self) -> int:
        """Fetch this week's calendar and replace the New York days it covers; returns the events kept.

        The end of those days is saved with them (news_meta "calendar_until"): Forex Factory answers with
        one week only (Sunday to Friday rows, New York time), and an answer fetched just before the week
        turns over is still a fresh answer about the past week, so upcoming() reads a later `now` as
        unknown rather than as a week without releases.
        """
        if self.http is None:
            return 0
        url = self._cal_url
        if self._waiting(url):
            self._outcome["calendar"] = False
            return 0
        try:
            kept, span, skipped = parse_calendar(await _get(self.http, url, CALENDAR_BYTES))
        except _Failure as failure:
            self._note_wait(url, failure.wait_s)
            self._fail("calendar", failure.detail)
            return 0
        except ValueError as exc:
            self._fail("calendar", str(exc))
            return 0
        now = self.clock()
        summary = f"{len(kept)} high-impact USD event{'' if len(kept) == 1 else 's'}"
        if skipped:
            summary += f"; {skipped} row{'' if skipped == 1 else 's'} skipped"
        health = _Health(now, "", summary, True)
        lo, hi = _new_york_days(*span)
        try:
            with self._db.tx() as conn:
                conn.execute("DELETE FROM news_calendar WHERE ts >= ? AND ts < ?", (lo, hi))
                conn.executemany("INSERT OR REPLACE INTO news_calendar (ts, title, impact, kind) VALUES (?, ?, ?, ?)",
                                 [(e["ts"], e["title"], e["impact"], e["kind"]) for e in kept])
                conn.execute("DELETE FROM news_calendar WHERE ts < ?", (now - CALENDAR_DAYS * DAY,))
                _put_meta(conn, "news_meta", _CAL_END_KEY, json.dumps(hi))    # with the rows it describes
                _put_meta(conn, "news_meta", "calendar", health.to_json())
                _put_meta(conn, "news_meta", _WAITS_KEY, _waits_json(self._wait_until, now))
        except sqlite3.Error as exc:
            self._fail("calendar", _db_detail(exc), save=False)
            return 0
        self._health["calendar"] = health
        self._outcome["calendar"] = True
        return len(kept)

    async def poll_headlines(self) -> int:
        """Fetch every feed not asked to wait, then store the new items in one write; returns how many."""
        if self.http is None:
            return 0
        if not self._rss:
            self._fail("headlines", "no RSS feeds configured")
            return 0
        answers: list[tuple[str, list[dict] | None, str, float]] = []
        for url in self._rss:                  # every request first: no write is open while we wait
            if self._waiting(url):
                answers.append((url, None, self._feed_errors.get(url, "waiting before asking again"), 0.0))
                continue
            try:
                items, error = parse_feed(await _get(self.http, url, FEED_BYTES)), ""
            except _Failure as failure:
                self._note_wait(url, failure.wait_s)
                items, error = None, failure.detail
            except ValueError as exc:
                items, error = None, str(exc)
            answers.append((url, items, error, self.clock()))
            if error:
                self._feed_errors[url] = error
            else:
                self._feed_errors.pop(url, None)
        good = [a for a in answers if a[1] is not None]
        detail = f"{len(good)} of {len(self._rss)} feeds ok" + "".join(
            f"; {_host(url)}: {error}" for url, items, error, _ in answers if items is None)
        if not good:
            self._fail("headlines", detail)
            return 0
        now = self.clock()
        gap = max(FRESH_GAP_S, 2.0 * self._rss_poll_s)
        feeds_ok = dict(self._feeds_ok)
        health = _Health(now, "", _clean_text(detail, DETAIL_LIMIT), True)
        added = 0
        try:
            with self._db.tx() as conn:
                this_poll: set[str] = set()
                for url, items, _, seen in good:
                    previous = feeds_ok.get(url)
                    fresh = previous is not None and seen - previous <= gap   # else: of unknown age
                    source = _host(url)
                    for item in items or []:
                        key = _item_key(item)
                        if key in this_poll:
                            continue
                        this_poll.add(key)
                        if conn.execute("SELECT 1 FROM news_seen WHERE key = ?", (key,)).fetchone():
                            conn.execute("UPDATE news_seen SET ts = ? WHERE key = ?", (seen, key))
                            continue
                        conn.execute("INSERT INTO news_seen (key, ts) VALUES (?, ?)", (key, seen))
                        title = item["title"]
                        cur = conn.execute(
                            "INSERT OR IGNORE INTO news_items (key, title, source, link, first_seen, published, "
                            "assets, categories, sentiment, fresh) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (key, title, source, item["link"], seen, item["published"],
                             json.dumps(tag_assets(title)), json.dumps(_tag_categories(title)), sentiment(title),
                             int(fresh)))
                        added += cur.rowcount == 1
                    feeds_ok[url] = seen
                conn.execute("DELETE FROM news_items WHERE id NOT IN (SELECT id FROM news_items "
                             "ORDER BY first_seen DESC, id ASC LIMIT ?)", (self._max_items,))
                conn.execute("DELETE FROM news_seen WHERE ts < ?", (now - CALENDAR_DAYS * DAY,))
                conn.execute("DELETE FROM news_seen WHERE key NOT IN (SELECT key FROM news_seen "
                             "ORDER BY ts DESC LIMIT ?)", (SEEN_CAP,))
                _put_meta(conn, "news_meta", "headlines", health.to_json())
                _put_meta(conn, "news_meta", "feeds", json.dumps(feeds_ok))
                _put_meta(conn, "news_meta", _WAITS_KEY, _waits_json(self._wait_until, now))
        except sqlite3.Error as exc:
            self._fail("headlines", _db_detail(exc), save=False)
            return 0
        self._health["headlines"] = health
        self._feeds_ok = feeds_ok
        self._outcome["headlines"] = True
        return added

    async def run(self) -> None:
        """Poll both sources until cancelled; one bad poll never stops the loop (it shows in status()).

        A restart soon after a good poll waits out that poll's interval (the stored status says when).
        """
        if self.http is None:
            return
        jobs = {"calendar": _Schedule(self._cal_poll_s), "headlines": _Schedule(self._rss_poll_s)}
        now = self.clock()
        due = {kind: _first_due(self._health[kind], job.interval, now) for kind, job in jobs.items()}
        while True:
            for kind, job in jobs.items():
                if self.clock() < due[kind]:
                    continue
                self._outcome[kind] = None
                try:
                    await (self.poll_calendar() if kind == "calendar" else self.poll_headlines())
                    ok = self._outcome[kind] is not False
                except Exception as exc:       # noqa: BLE001 - a bug in one poll must not end the loop
                    self._fail(kind, _crash_detail(exc))
                    ok = False
                due[kind] = job.after(self.clock(), ok)
                if kind == "calendar":         # Retry-After and region blocks are respected
                    due[kind] = max(due[kind], self._wait_until.get(self._cal_url, -math.inf))
            await self.sleep(max(1.0, min(due.values()) - self.clock()))

    # -- answers --

    def _health_of(self, kind: str) -> _Health | None:
        if self._db.readonly:
            return _stored_health(self._db, "news_meta", kind)
        return self._health[kind]

    def _fresh(self, kind: str) -> bool:
        health = self._health_of(kind)
        if health is None or health.last_ok is None:
            return False
        return self.clock() - health.last_ok <= self._stale[kind]

    def _calendar_end(self) -> float | None:
        """The end of the New York days the last good calendar answer covered; None when no answer saved
        one (a file written before the key existed, whose rows are answered as before). Raises _Unreadable
        for a value this code does not write, sqlite3.Error when the file cannot be read."""
        rows = self._db.rows("SELECT value FROM news_meta WHERE key = ?", (_CAL_END_KEY,))
        if not rows:
            return None
        text = rows[0][0]
        try:
            value = json.loads(text) if isinstance(text, str) and len(text) <= 100 else None
        except (ValueError, RecursionError):
            value = None
        end = _json_number(value)
        if end is None:
            raise _Unreadable("the stored calendar coverage")
        return end

    def calendar_until(self) -> float | None:
        """The end of the New York days the last good calendar answer covered, while that answer is fresh.

        None when the calendar is not fresh (never fetched, or older than stale_after_s["calendar"] on this
        monitor's clock), when no answer saved the end, or when it cannot be read. upcoming() answers None
        from this moment on; the desk uses it to say how far "nothing high-impact" actually reaches.
        """
        if not self._fresh("calendar"):
            return None
        try:
            return self._calendar_end()
        except (sqlite3.Error, _Unreadable):
            return None

    def upcoming(self, now: float, hours: float = 24) -> list[dict] | None:
        """Stored events with now - after_min <= ts <= now + hours, oldest first; None = unknown.

        None, never [], when the calendar was never fetched, cannot be read, or its last successful poll
        is older than stale_after_s["calendar"] on this monitor's clock, and when `now` is at or past the
        end of the New York days the last good answer covered (Forex Factory publishes one week at a
        time: until the new week's answer arrives, a fresh copy of the old one says nothing about it);
        [] means fresh with nothing in range. The lower bound keeps an event whose after-window still
        covers `now`. A long `hours` can reach past the covered days: rows there are only those stored.
        """
        now = _finite(now, "now")
        hours = _finite(hours, "hours", nonneg=True)
        if not self._fresh("calendar"):
            return None
        try:
            end = self._calendar_end()
        except (sqlite3.Error, _Unreadable):
            return None
        if end is not None and now >= end:
            return None
        try:
            rows = self._db.rows("SELECT ts, title, impact, kind FROM news_calendar "
                                 "WHERE (ts BETWEEN ? AND ?) OR typeof(ts) NOT IN ('real', 'integer') "
                                 "ORDER BY ts, title", (now - 60.0 * self._after_min, now + 3600.0 * hours))
        except sqlite3.Error:
            return None
        out = []
        for ts, title, impact, kind in rows:
            if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts) \
                    or not isinstance(title, str) or not title or impact != "High" or kind not in EVENT_KINDS:
                return None
            out.append({"title": title, "ts": float(ts), "impact": impact, "kind": kind})
        return out

    def features(self, symbol: str, now: float) -> dict:
        """Snapshot.news for one coin: {"count_1h", "sentiment_1h", "security_alert", "top"}, or {}.

        {} when headlines are unavailable or stale (or the symbol is not one we tag). Counts and the
        mean sentiment use headlines first seen in the last hour during normal polling; items of unknown
        age (a first poll, or a feed back from a long gap) are never counted as news, but a security
        headline naming the coin raises security_alert for 30 minutes after we first saw it whatever its
        age: an unknown never helps.
        """
        now = _finite(now, "now")
        from ctmc.perps.models import canonical_symbol
        coin = canonical_symbol(symbol)
        if coin is None:
            return {}
        if not self._fresh("headlines"):
            return {}
        try:
            rows = self._db.rows("SELECT title, first_seen, assets, categories, sentiment, fresh FROM news_items "
                                 "WHERE first_seen BETWEEN ? AND ? ORDER BY first_seen DESC, id ASC",
                                 (now - 3600.0, now))
            count, total, top, alert = 0, 0.0, None, False
            for title, first_seen, assets, categories, score, fresh in rows:
                first_seen = _stored_number(first_seen)
                if coin not in _stored_list(assets):
                    continue
                categories = _stored_list(categories)
                if "security" in categories and first_seen >= now - 1800.0:
                    alert = True
                if not fresh:
                    continue
                count += 1
                total += _stored_number(score)
                if top is None:
                    top = {"title": _clean_text(title), "first_seen": first_seen, "categories": categories}
        except (sqlite3.Error, _Unreadable):
            return {}
        return {"count_1h": count, "sentiment_1h": total / count if count else None,
                "security_alert": alert, "top": top}

    def recent(self, n: int = 5, since: float | None = None) -> list[dict]:
        """The newest stored headlines (first seen at or after `since`), newest first, for reports."""
        if isinstance(n, bool) or not isinstance(n, int):
            raise ValueError(f"n must be a whole number, got {n!r}")
        if n <= 0:
            return []
        sql = ("SELECT title, source, link, first_seen, published, assets, categories, sentiment, fresh "
               "FROM news_items")
        params: tuple = ()
        if since is not None:
            sql += " WHERE first_seen >= ?"
            params = (_finite(since, "since"),)
        sql += " ORDER BY first_seen DESC, id ASC LIMIT ?"
        try:
            rows = self._db.rows(sql, params + (min(n, 10_000),))
        except sqlite3.Error:
            return []
        out = []
        for title, source, link, first_seen, published, assets, categories, score, fresh in rows:
            try:
                out.append({"title": _clean_text(title), "source": _clean_text(source, 100),
                            "link": link if isinstance(link, str) and _safe_link(link) else None,
                            "first_seen": _stored_number(first_seen),
                            "published": _stored_number(published, optional=True),
                            "assets": _stored_list(assets), "categories": _stored_list(categories),
                            "sentiment": _stored_number(score), "fresh": bool(fresh)})
            except _Unreadable:
                continue
        return out

    def status(self) -> list[FeedStatus]:
        """One row each for the calendar and the headlines, in plain words for the owner."""
        now = self.clock()
        out = []
        for kind, source in (("calendar", "forexfactory"), ("headlines", "rss")):
            health = self._health_of(kind)
            ok, detail = _render(health, now, self._stale[kind])
            out.append(FeedStatus(source, kind, ok, health.last_ok if health else None, detail))
        return out

    def close(self) -> None:
        """Close this monitor's connection (safe to call twice)."""
        self._db.close()
