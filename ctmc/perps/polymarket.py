"""Polymarket odds for the perps paper desk (docs/PERPS_SPEC.md 6.15): observation only.

PolymarketWatch polls the public gamma markets list, keeps the busiest markets per configured keyword
group, snapshots their prices every poll in data/perps-intel.sqlite (shared with news.py) and answers
`features` (Snapshot.polymarket) and `top` (the desk report). Nothing here trades or signs anything.

Gamma serves at most 100 rows per answer whatever `limit` asks (live, 2026-12-18: limit=200 gave 100),
so a poll asks for PAGE_ROWS and follows a full page with one more, for the 200 busiest markets. Both
answer shapes are read: `{"markets": [...], "next_cursor": "..."}` of `/markets/keyset`, the default
(the next page by `after_cursor`), and the legacy list of `/markets` (deprecated by Polymarket, still
served when set by hand; the next page by `offset`).

Market rows are untrusted: `outcomes` and `outcomePrices` arrive as JSON-encoded strings and are parsed
defensively, prices must be finite and within 0..1, volumes finite and not negative, questions are
length-limited and stripped of control characters, and nothing is ever treated as instructions or markup.
"""
from __future__ import annotations

import asyncio
import json
import math
import re
import sqlite3
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx

from ctmc.perps.feeds.base import num
from ctmc.perps.models import FeedStatus
from ctmc.perps.news import (_WAITS_KEY, DAY, _clean_text, _crash_detail, _db_detail, _Failure, _finite,
                             _first_due, _get, _Health, _IntelDB, _interval, _iso_ts, _put_meta, _render,
                             _save_health, _Schedule, _section, _stale_limits, _stored_health, _stored_number,
                             _stored_waits, _Unreadable, _url_setting, _waits_json, _whole)

MARKETS_BYTES = 8_000_000                 # per answer: a live page of 100 rows is about 0.8 MB
MARKET_ROWS_CAP = 1000                    # rows read from one answer (the request asks for PAGE_ROWS)
PAGE_ROWS = 100                           # gamma's own cap per answer; a full page is followed by one more
SNAPSHOT_DAYS = 7
COIN_GROUPS = ("btc", "eth", "sol")       # markets ending within a day leave these: they are priced off spot
FED_GROUP = "fed"                         # fed_cut_next comes from this group
FED_CUT_KEPT = 20                         # cut candidates remembered per poll
FEATURE_KEYS = ("fed_cut_next", "fed_cut_d24h")   # features() keys a group name must not hide
HOUR = 3600.0
PARAMS = {"active": "true", "closed": "false", "order": "volume24hr", "ascending": "false",
          "limit": str(PAGE_ROWS)}
_CURSOR = re.compile(r"[A-Za-z0-9._~+/=-]{1,2048}")   # keyset cursors are base64url text (259 chars live)
_NONWORD = re.compile(r"[\W_]+")
_CUT = re.compile(r"\b(?:cut|decrease)", re.IGNORECASE)


# --- reading the answer --------------------------------------------------------------------------

def _decoded_list(value: Any) -> list | None:
    """A list, or a JSON-encoded string of one (as the API sends it); anything else is None."""
    if isinstance(value, list):
        return value
    if isinstance(value, str) and len(value) <= 10_000:
        try:
            decoded = json.loads(value)
        except (ValueError, RecursionError):
            return None
        return decoded if isinstance(decoded, list) else None
    return None


def _number(value: Any) -> float | None:
    """feeds.base.num for one answer field, except that an integer too big for a float (JSON allows
    hundreds of digits) reads as unreadable instead of raising OverflowError and failing the whole answer."""
    if isinstance(value, bool):
        return None
    try:
        return num(value)
    except OverflowError:
        return None


def _market(row: Any) -> dict | None:
    """One readable, open market as {"id", "question", "price", "vol24", "end_ts"}, else None."""
    if not isinstance(row, dict):
        return None
    if row.get("closed") in (True, "true") or row.get("active") in (False, "false"):
        return None
    raw_id = row.get("id")
    if isinstance(raw_id, bool):
        return None
    if isinstance(raw_id, int):                # a number id longer than a text id may be counts as missing
        market_id = str(raw_id) if abs(raw_id) < 10 ** 99 else ""
    elif isinstance(raw_id, str):
        market_id = _clean_text(raw_id, 100)
    elif raw_id is None:
        market_id = ""
    else:
        return None
    if not market_id:
        slug = row.get("slug")
        slug = _clean_text(slug, 200) if isinstance(slug, str) else ""
        if not slug:
            return None
        market_id = "slug:" + slug
    raw_question = row.get("question")
    question = _clean_text(raw_question) if isinstance(raw_question, str) else ""
    if not question:
        return None
    outcomes, prices = _decoded_list(row.get("outcomes")), _decoded_list(row.get("outcomePrices"))
    if not outcomes or not prices or len(outcomes) != len(prices):
        return None
    values = []
    for price in prices:
        value = _number(price)
        if value is None or not 0.0 <= value <= 1.0:
            return None
        values.append(value)
    volume = row.get("volume24hr")
    if volume is not None:
        volume = _number(volume)
        if volume is None or volume < 0:
            return None
    return {"id": market_id, "question": question, "price": values[0], "vol24": volume,
            "end_ts": _iso_ts(row.get("endDate"), date_only=True)}


def _page(body: bytes | str) -> tuple[list, dict[str, str] | None]:
    """One gamma answer -> (its rows, the query that asks for the page after it, or None).

    `/markets` answers a list (the next page: `offset`); `/markets/keyset` answers {"markets": [...],
    "next_cursor": "..."} (the next page: `after_cursor`, none without a cursor of the expected shape).
    Raises ValueError with a plain reason when the answer as a whole is unusable.
    """
    try:
        data = json.loads(body)
    except (ValueError, RecursionError, TypeError):
        raise ValueError("answer is not valid JSON") from None
    if isinstance(data, list):
        rows, after = data, {"offset": str(len(data))}
    elif isinstance(data, dict) and isinstance(data.get("markets"), list):
        rows, cursor = data["markets"], data.get("next_cursor")
        after = {"after_cursor": cursor} if isinstance(cursor, str) and _CURSOR.fullmatch(cursor) else None
    else:
        raise ValueError("answer is not a list of markets")
    if not rows:
        raise ValueError("answer has no markets")
    return rows, after


def _read_rows(rows: list, ids: set[str]) -> tuple[list[dict], int]:
    """The readable markets among `rows` whose id is not in `ids` yet (added as they are read), and how
    many rows were skipped (unreadable, closed, a repeated id, or past MARKET_ROWS_CAP)."""
    markets: list[dict] = []
    skipped = max(0, len(rows) - MARKET_ROWS_CAP)
    for row in rows[:MARKET_ROWS_CAP]:
        market = _market(row)
        if market is None or market["id"] in ids:
            skipped += 1
            continue
        ids.add(market["id"])
        markets.append(market)
    return markets, skipped


def parse_markets(body: bytes | str) -> tuple[list[dict], int]:
    """One gamma markets answer -> ([{"id", "question", "price", "vol24", "end_ts"}], rows skipped).

    Either shape (_page). `price` is the first outcome's price; an unknown volume or end date stays None.
    The first row of a repeated id wins. Raises ValueError with a plain reason when the answer as a
    whole is unusable.
    """
    rows, _ = _page(body)
    markets, skipped = _read_rows(rows, set())
    if not markets:
        raise ValueError(f"no readable markets in the answer (0 of {len(rows)} rows)")
    return markets, skipped


# --- keyword groups ------------------------------------------------------------------------------

def _haystack(question: Any) -> str:
    if not isinstance(question, str):
        return ""
    return " " + _NONWORD.sub(" ", question.lower()).strip() + " "


def _needle(keyword: Any) -> str | None:
    """" word" (a word start) or " word " (the whole word) when the keyword ends in a space."""
    if not isinstance(keyword, str):
        return None
    core = _NONWORD.sub(" ", keyword.lower()).strip()
    if not core:
        return None
    return " " + core + (" " if keyword[-1:].isspace() else "")


def match_groups(question: str, groups: Mapping[str, Sequence[str]]) -> list[str]:
    """The groups whose keywords appear in the question, in config order.

    Matching is case-insensitive on the space-padded question with punctuation read as spaces, so
    "ETH," matches "eth " while "method" and "Beth" do not, and "wBTC" is not "btc".
    """
    hay = _haystack(question)
    out = []
    for name, words in groups.items():
        if any((needle := _needle(word)) is not None and needle in hay for word in words):
            out.append(name)
    return out


def _check_groups(value: Any) -> dict[str, tuple[str, ...]]:
    if not isinstance(value, Mapping) or not value:
        raise ValueError("groups must map group names to non-empty keyword lists")
    out = {}
    for name, words in value.items():
        if name in FEATURE_KEYS:
            raise ValueError(f"groups.{name} would hide the {name} feature: give the group another name")
        if not isinstance(name, str) or not name.strip() or not isinstance(words, (list, tuple)) or not words:
            raise ValueError(f"groups.{name} must be a non-empty list of keywords")
        needles = []
        for word in words:
            needle = _needle(word)
            if needle is None:                 # it would match every question
                raise ValueError(f"groups.{name} has a keyword without letters or digits: {word!r}")
            needles.append(needle)
        out[name] = tuple(needles)
    return out


def _by_volume(market: dict) -> tuple:
    return market["vol24"] is None, -(market["vol24"] or 0.0), market["id"]


def _notable(row: dict) -> tuple:
    """top()'s order: the largest absolute 24h change, then the busier market, then the question; an
    unknown change (or volume) sorts after every known one."""
    change, volume = row["d24h"], row["volume_24h"]
    return change is None, -abs(change or 0.0), volume is None, -(volume or 0.0), row["question"]


# --- the watch -----------------------------------------------------------------------------------

class PolymarketWatch:
    """Polls Polymarket's markets list and answers odds features from the intel file.

    With `http=None` it opens the file read-only and never polls (the desk, `perps status`).
    """

    def __init__(self, pmcfg: dict, http: httpx.AsyncClient | None, path: str | Path,
                 clock=time.time, sleep=asyncio.sleep) -> None:
        cfg = _section(pmcfg, "polymarket")           # the bounds are section 4's, checked again here
        self._url = _url_setting(cfg.get("url"), "url")
        self._poll_s = _interval(cfg.get("poll_s"), "poll_s", 30)
        self._keep = _whole(cfg.get("keep_per_group"), "keep_per_group", 1, 50)
        self._groups = _check_groups(cfg.get("groups"))
        self._stale = _stale_limits(cfg.get("stale_after_s"))["polymarket"]
        self.http = http
        self.clock = clock
        self.sleep = sleep
        self._db = _IntelDB(path, readonly=http is None)
        self._wait_until = -math.inf
        self._outcome: bool | None = None
        self._health = _Health()
        if http is not None:                   # a restart keeps the status and any wait the API asked for
            self._health = _stored_health(self._db, "pm_meta", "polymarket") or _Health()
            saved = _stored_waits(self._db, "pm_meta", self.clock(), (self._url,))
            self._wait_until = saved.get(self._url, -math.inf)

    # -- polling --

    def _fail(self, detail: str, *, save: bool = True) -> None:
        """Record a failed poll; `save=False` after the file itself failed (no second busy wait)."""
        self._health = _Health(self._health.last_ok, _clean_text(detail, 300) or "poll failed",
                               self._health.summary, True)
        self._outcome = False
        if save:
            _save_health(self._db, "pm_meta", "polymarket", self._health, self._waits(self.clock()))

    def _waits(self, now: float) -> str:
        """The wait the API asked for, saved with the status so a restart does not ask again inside it."""
        return _waits_json({self._url: self._wait_until}, now)

    def _select(self, markets: list[dict], t: float) -> tuple[dict[str, list[dict]], list[dict]]:
        """Markets per group at poll time t, busiest first, and the fed cut candidates (soonest end first).

        Each group list holds up to twice keep_per_group: the first keep_per_group are kept and shown, the
        rest are snapshotted too, so a market that climbs into the top already has its price history.
        """
        groups: dict[str, list[dict]] = {name: [] for name in self._groups}
        cuts = []
        for market in markets:
            end = market["end_ts"]
            if end is not None and end <= t:                    # over: nothing left to learn
                continue
            hay = _haystack(market["question"])
            for name, needles in self._groups.items():
                if not any(needle in hay for needle in needles):
                    continue
                if name in COIN_GROUPS and end is not None and end <= t + DAY:
                    continue
                groups[name].append(market)
                if name == FED_GROUP and end is not None and _CUT.search(market["question"]):
                    cuts.append(market)
        ranked = {name: sorted(found, key=_by_volume)[: 2 * self._keep] for name, found in groups.items()}
        cuts.sort(key=lambda m: (m["end_ts"], *_by_volume(m)))
        return ranked, cuts[:FED_CUT_KEPT]

    async def _read(self) -> tuple[list[dict], int, str]:
        """The busiest markets from up to two answers: (markets, rows skipped, a note for the status).

        The first answer failing fails the poll (_Failure, ValueError). A full first page is followed by
        the next one; that one failing keeps the first page, keeps any wait it asked for (429, region
        block) and is named in the note. Of an id on both pages the first page's row wins.
        """
        rows, after = _page(await _get(self.http, self._url, MARKETS_BYTES, params=PARAMS))
        ids: set[str] = set()
        markets, skipped = _read_rows(rows, ids)
        if not markets:
            raise ValueError(f"no readable markets in the answer (0 of {len(rows)} rows)")
        if len(rows) != PAGE_ROWS or after is None:
            return markets, skipped, ""
        try:
            more, _ = _page(await _get(self.http, self._url, MARKETS_BYTES, params={**PARAMS, **after}))
        except _Failure as failure:
            if failure.wait_s > 0:
                self._wait_until = self.clock() + failure.wait_s
            return markets, skipped, f"page 2 failed: {failure.detail}"
        except ValueError as exc:
            return markets, skipped, f"page 2 failed: {exc}"
        extra, dropped = _read_rows(more, ids)
        return markets + extra, skipped + dropped, ""

    async def poll(self) -> int:
        """Fetch the markets list, keep the busiest per group and snapshot their prices; returns markets kept."""
        if self.http is None:
            return 0
        self._outcome = None
        if self.clock() < self._wait_until:
            self._outcome = False
            return 0
        try:
            markets, skipped, note = await self._read()
        except _Failure as failure:
            if failure.wait_s > 0:
                self._wait_until = self.clock() + failure.wait_s
            self._fail(failure.detail)
            return 0
        except ValueError as exc:
            self._fail(str(exc))
            return 0
        t = self.clock()
        ranked, cuts = self._select(markets, t)
        kept = {name: found[: self._keep] for name, found in ranked.items()}
        count = len({m["id"] for found in kept.values() for m in found})
        prices = {m["id"]: m["price"] for found in ranked.values() for m in found}
        prices.update({m["id"]: m["price"] for m in cuts})
        summary = f"{count} market{'' if count == 1 else 's'} kept ({len(markets)} read)"
        if skipped:
            summary += f"; {skipped} row{'' if skipped == 1 else 's'} skipped"
        if note:
            summary += f"; {note}"
        health = _Health(t, "", summary, True)
        try:
            with self._db.tx() as conn:
                conn.execute("DELETE FROM pm_kept")
                conn.executemany("INSERT INTO pm_kept (grp, rank, market_id, question, volume_24h, end_ts) "
                                 "VALUES (?, ?, ?, ?, ?, ?)",
                                 [(name, rank, m["id"], m["question"], m["vol24"], m["end_ts"])
                                  for name, found in kept.items() for rank, m in enumerate(found)])
                conn.executemany("INSERT OR REPLACE INTO pm_snapshots (market_id, ts, price) VALUES (?, ?, ?)",
                                 [(market_id, t, price) for market_id, price in prices.items()])
                conn.execute("DELETE FROM pm_snapshots WHERE ts < ?", (t - SNAPSHOT_DAYS * DAY,))
                _put_meta(conn, "pm_meta", "fed_cut",
                          json.dumps([{"id": m["id"], "end_ts": m["end_ts"]} for m in cuts]))
                _put_meta(conn, "pm_meta", "polymarket", health.to_json())
                _put_meta(conn, "pm_meta", _WAITS_KEY, self._waits(t))
        except sqlite3.Error as exc:
            self._fail(_db_detail(exc), save=False)
            return 0
        self._health = health
        self._outcome = True
        return count

    async def run(self) -> None:
        """Poll until cancelled; a bad poll shows in status() and is retried sooner, never ends the loop.

        A restart soon after a good poll waits out that poll's interval (the stored status says when).
        """
        if self.http is None:
            return
        job = _Schedule(self._poll_s)
        due = _first_due(self._health, self._poll_s, self.clock())
        while True:
            if self.clock() >= due:
                self._outcome = None
                try:
                    await self.poll()
                    ok = self._outcome is not False
                except Exception as exc:       # noqa: BLE001 - a bug in one poll must not end the loop
                    self._fail(_crash_detail(exc))
                    ok = False
                due = max(job.after(self.clock(), ok), self._wait_until)
            await self.sleep(max(1.0, due - self.clock()))

    # -- answers --

    def _health_of(self) -> _Health | None:
        if self._db.readonly:
            return _stored_health(self._db, "pm_meta", "polymarket")
        return self._health

    def _fresh(self) -> bool:
        health = self._health_of()
        return health is not None and health.last_ok is not None and self.clock() - health.last_ok <= self._stale

    def _listing(self, now: float) -> list[tuple[str, str, str, float | None, float | None]]:
        """Kept markets still worth showing at `now`, as (group, id, question, volume, end) in config order."""
        rows = self._db.rows("SELECT grp, rank, market_id, question, volume_24h, end_ts FROM pm_kept "
                             "ORDER BY grp, rank")
        by_group: dict[str, list[tuple]] = {name: [] for name in self._groups}
        for group, rank, market_id, question, volume, end in rows:
            if not isinstance(group, str) or not isinstance(market_id, str) or not isinstance(question, str) \
                    or isinstance(rank, bool) or not isinstance(rank, int):
                raise _Unreadable("a kept market")
            volume = _stored_number(volume, optional=True)
            end = _stored_number(end, optional=True)
            if group not in by_group or (end is not None and end <= now):
                continue
            if group in COIN_GROUPS and end is not None and end <= now + DAY:
                continue
            by_group[group].append((group, market_id, _clean_text(question), volume, end))
        return [row for name in self._groups for row in by_group[name]]

    def _snapshot(self, market_id: str, at: float) -> tuple[float, float] | None:
        rows = self._db.rows("SELECT ts, price FROM pm_snapshots WHERE market_id = ? AND ts <= ? "
                             "ORDER BY ts DESC LIMIT 1", (market_id, at))
        if not rows:
            return None
        ts, price = _stored_number(rows[0][0]), _stored_number(rows[0][1])
        if not 0.0 <= price <= 1.0:
            raise _Unreadable("a stored price")
        return ts, price

    def _change(self, market_id: str, now: float, horizon: float, price: float) -> float | None:
        """price - the price at or before now - horizon; None without a snapshot within horizon/2 of it."""
        ref = self._snapshot(market_id, now - horizon)
        if ref is None or (now - horizon) - ref[0] > horizon / 2:
            return None
        return round(price - ref[1], 6)

    def _fed_cut(self, now: float) -> tuple[float | None, float | None]:
        if FED_GROUP not in self._groups:
            return None, None
        rows = self._db.rows("SELECT value FROM pm_meta WHERE key = 'fed_cut'")
        try:
            cuts = json.loads(rows[0][0]) if rows else []
        except (ValueError, RecursionError, TypeError):
            raise _Unreadable("the fed cut list") from None
        if not isinstance(cuts, list):
            raise _Unreadable("the fed cut list")
        for cut in cuts:
            if not isinstance(cut, dict) or not isinstance(cut.get("id"), str):
                raise _Unreadable("the fed cut list")
            if _stored_number(cut.get("end_ts")) > now:
                found = self._snapshot(cut["id"], now)
                if found is None:
                    return None, None
                return found[1], self._change(cut["id"], now, DAY, found[1])
        return None, None

    def _row(self, market_id: str, question: str, volume: float | None, end: float | None,
             now: float) -> dict | None:
        """One market as features() shows it, or None without a snapshot at or before `now`."""
        found = self._snapshot(market_id, now)
        if found is None:
            return None
        price = found[1]
        return {"question": question, "price": price, "d1h": self._change(market_id, now, HOUR, price),
                "d24h": self._change(market_id, now, DAY, price), "volume_24h": volume, "end_ts": end}

    def features(self, now: float) -> dict:
        """Snapshot.polymarket: one list per group plus fed_cut_next and fed_cut_d24h, or {} when stale.

        Group rows are {"question", "price", "d1h", "d24h", "volume_24h", "end_ts"}, at most
        keep_per_group, busiest first; markets that have ended, and coin-group markets ending within 24
        hours of `now`, are left out. d1h/d24h are changes of the first outcome's price, None without a
        snapshot near enough to an hour or a day ago.
        """
        now = _finite(now, "now")
        if not self._fresh():
            return {}
        try:
            out: dict[str, Any] = {name: [] for name in self._groups}
            for group, market_id, question, volume, end in self._listing(now):
                if len(out[group]) < self._keep and \
                        (row := self._row(market_id, question, volume, end, now)) is not None:
                    out[group].append(row)
            out["fed_cut_next"], out["fed_cut_d24h"] = self._fed_cut(now)
        except (sqlite3.Error, _Unreadable):
            return {}
        return out

    def top(self, now: float, n: int = 4) -> list[dict]:
        """The n most notable kept markets, for the desk report: features() rows plus "group".

        Notable = the largest absolute 24h change of the first outcome's price among the markets features()
        shows; ties go to the larger 24h volume, then the question (alphabetical); a market whose change is
        unknown (no snapshot near a day ago) comes after every known change. A market kept by two groups is
        listed once, under the first configured group. [] when stale or never polled.
        """
        if isinstance(n, bool) or not isinstance(n, int):
            raise ValueError(f"n must be a whole number, got {n!r}")
        now = _finite(now, "now")
        if n <= 0 or not self._fresh():
            return []
        rows, seen = [], set()
        try:
            for group, market_id, question, volume, end in self._listing(now):
                if market_id in seen or (row := self._row(market_id, question, volume, end, now)) is None:
                    continue
                seen.add(market_id)
                rows.append({**row, "group": group})
        except (sqlite3.Error, _Unreadable):
            return []
        rows.sort(key=_notable)
        return rows[:n]

    def status(self) -> list[FeedStatus]:
        """One row for the markets feed, in plain words for the owner."""
        health = self._health_of()
        ok, detail = _render(health, self.clock(), self._stale)
        return [FeedStatus("polymarket", "polymarket", ok, health.last_ok if health else None, detail)]

    def close(self) -> None:
        """Close this watch's connection (safe to call twice)."""
        self._db.close()
