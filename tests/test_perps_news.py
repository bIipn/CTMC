"""NewsMonitor (ctmc/perps/news.py, docs/PERPS_SPEC.md 6.15): the Forex Factory calendar, RSS/Atom headlines
and their tags.

No network: every answer comes from httpx.MockTransport and the hand-written samples below. Every file
lives under tmp_path; clocks and sleeps are injected. Revision 2.1: NewsMonitor keeps no event state of its
own - windows are applied only by events.EventCalendar.state(now, monitor.upcoming(now)) - and `upcoming`
answers None (unknown), never [], when the calendar is missing, unreadable or stale on the monitor's clock.
"""
from __future__ import annotations

import asyncio
import copy
import json
import sqlite3
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

from ctmc.perps.config import PERPS_DEFAULTS
from ctmc.perps.events import EventCalendar
from ctmc.perps.models import FeedStatus, StoreError
from ctmc.perps.news import (NewsMonitor, _clean_text, _tag_categories, parse_calendar, parse_feed, sentiment,
                             tag_assets)

CAL_URL = "https://calendar.example.test/ff_calendar_thisweek.json"
FEED_A = "https://news-a.example.test/rss"
FEED_B = "https://news-b.example.test/feed.atom"
NY = ZoneInfo("America/New_York")
M, H, D = 60, 3600, 86400


def utc(y, mo, d, h=0, mi=0, s=0) -> float:
    return datetime(y, mo, d, h, mi, s, tzinfo=timezone.utc).timestamp()


T0 = utc(2026, 12, 18, 12, 0)


def run(coro):
    return asyncio.run(coro)


class Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Web:
    """A tiny fake internet: url without its query -> (status, body) or a handler. Records requests."""

    def __init__(self, routes: dict | None = None) -> None:
        self.routes = dict(routes or {})
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.routes.get(str(request.url.copy_with(query=None)))
        if answer is None:
            return httpx.Response(404, text="no such page")
        if callable(answer):
            return answer(request)
        status, body = answer
        return httpx.Response(status, content=body.encode("utf-8") if isinstance(body, str) else body)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))

    def urls(self) -> list[str]:
        return [str(r.url) for r in self.requests]


def ncfg(**over) -> dict:
    cfg = copy.deepcopy(PERPS_DEFAULTS["news"])
    cfg.update(calendar_url=CAL_URL, rss=[FEED_A, FEED_B], stale_after_s=dict(PERPS_DEFAULTS["stale_after_s"]))
    cfg.update(over)
    return cfg


def monitor(tmp_path, web: Web, clock: Clock, **over) -> NewsMonitor:
    return NewsMonitor(ncfg(**over), web.client(), tmp_path / "perps-intel.sqlite", clock=clock)


def status(mon: NewsMonitor) -> dict[str, FeedStatus]:
    return {s.kind: s for s in mon.status()}


# --- hand-written samples in the publishers' shapes ----------------------------------------------

def ff(title, country, date, impact, forecast="", previous=""):
    """One row of Forex Factory's weekly JSON export."""
    return {"title": title, "country": country, "date": date, "impact": impact,
            "forecast": forecast, "previous": previous}


WEEK = [
    ff("Empire State Manufacturing Index", "USD", "2026-12-14T08:30:00-05:00", "Medium", "2.1", "1.9"),
    ff("Retail Sales m/m", "USD", "2026-12-15T08:30:00-05:00", "High", "0.4%", "0.2%"),
    ff("CPI m/m", "USD", "2026-12-16T08:30:00-05:00", "High", "0.3%", "0.2%"),
    ff("Federal Funds Rate", "USD", "2026-12-16T14:00:00-05:00", "High", "3.50%", "3.75%"),
    ff("FOMC Press Conference", "USD", "2026-12-16T14:30:00-05:00", "High"),
    ff("Main Refinancing Rate", "EUR", "2026-12-17T08:15:00-05:00", "High", "2.15%", "2.15%"),
    ff("Unemployment Claims", "USD", "2026-12-17T08:30:00-05:00", "Medium", "225K", "231K"),
    ff("Bank Holiday", "JPY", "2026-12-18T00:00:00-05:00", "Holiday"),
    ff("Core PCE Price Index m/m", "USD", "2026-12-18T08:30:00-05:00", "High", "0.2%", "0.3%"),
    ff("Prelim UoM Consumer Sentiment", "usd", "2026-12-18T10:00:00-05:00", "high", "54.0", "53.3"),
]
KEPT = [("Retail Sales m/m", utc(2026, 12, 15, 13, 30)),
        ("CPI m/m", utc(2026, 12, 16, 13, 30)),
        ("Federal Funds Rate", utc(2026, 12, 16, 19)),
        ("FOMC Press Conference", utc(2026, 12, 16, 19, 30)),
        ("Core PCE Price Index m/m", utc(2026, 12, 18, 13, 30)),
        ("Prelim UoM Consumer Sentiment", utc(2026, 12, 18, 15))]
PCE, UOM = KEPT[4][1], KEPT[5][1]
PCE_TITLE, UOM_TITLE = KEPT[4][0], KEPT[5][0]
BAD_ROWS = [
    "not a row",
    None,
    {"title": "", "country": "USD", "date": "2026-12-15T10:00:00-05:00", "impact": "High"},
    {"title": ["a", "list"], "country": "USD", "date": "2026-12-15T10:00:00-05:00", "impact": "High"},
    {"title": "Tentative speech", "country": "USD", "date": "Tentative", "impact": "High"},
    {"title": "No offset given", "country": "USD", "date": "2026-12-15T10:00:00", "impact": "High"},
    {"title": "From another century", "country": "USD", "date": "1901-01-01T00:00:00+00:00", "impact": "High"},
    {"title": "Missing date", "country": "USD", "impact": "High"},
]


def rss(*items: str) -> str:
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/"><channel>'
            "<title>Example crypto news</title><link>https://news-a.example.test/</link>"
            + "".join(items) + "</channel></rss>")


def item(title=None, guid=None, link=None, date=None) -> str:
    parts = []
    if title is not None:
        parts.append(f"<title><![CDATA[{title}]]></title>")
    if link is not None:
        parts.append(f"<link>{link}</link>")
    if guid is not None:
        parts.append(f'<guid isPermaLink="false">{guid}</guid>')
    if date is not None:
        parts.append(f"<pubDate>{date}</pubDate>")
    parts.append("<description><![CDATA[<p>Body text is never stored.</p>]]></description>")
    return "<item>" + "".join(parts) + "</item>"


def atom(*entries: str) -> str:
    return ('<?xml version="1.0" encoding="utf-8"?>\n<feed xmlns="http://www.w3.org/2005/Atom">'
            "<title>Example Atom news</title><id>tag:news-b.example.test,2026:feed</id>"
            "<updated>2026-12-18T12:00:00Z</updated>" + "".join(entries) + "</feed>")


def entry(title, eid, href, updated="2026-12-18T11:30:00Z", published=None, kind="html") -> str:
    pub = f"<published>{published}</published>" if published else ""
    return (f'<entry><title type="{kind}">{title}</title>'
            f'<link rel="replies" href="{href}#comments"/><link rel="alternate" href="{href}"/>'
            f"<id>{eid}</id><updated>{updated}</updated>{pub}</entry>")


A1 = item("Bitcoin ETF inflows surge as BTC tops $100,000", "a-1",
          "https://news-a.example.test/markets/btc-etf-inflows", "Fri, 18 Dec 2026 11:58:00 +0000")
A2 = item("Solana DeFi protocol drained in $40M exploit", "a-2",
          "https://news-a.example.test/tech/sol-defi-drained", "Fri, 18 Dec 2026 11:40:00 +0000")
A3 = item("Bitcoin exchange hacked, $200M in BTC stolen", "a-3",
          "https://news-a.example.test/policy/exchange-hacked", "Mon, 01 Jan 2001 00:00:00 +0000")
B1 = entry("Ether &amp;amp; Bitcoin slide after hot CPI print", "tag:news-b.example.test,2026:b-1",
           "https://news-b.example.test/ether-bitcoin-slide")
B2 = entry("Ether rebounds as ETF outflows slow", "tag:news-b.example.test,2026:b-2",
           "https://news-b.example.test/ether-rebounds", "2026-12-18T12:09:00Z")

BILLION_LAUGHS = """<?xml version="1.0"?>
<!DOCTYPE lolz [
 <!ENTITY lol "lol">
 <!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
 <!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">
 <!ENTITY lol4 "&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;&lol3;">
 <!ENTITY lol5 "&lol4;&lol4;&lol4;&lol4;&lol4;&lol4;&lol4;&lol4;&lol4;&lol4;">
 <!ENTITY lol6 "&lol5;&lol5;&lol5;&lol5;&lol5;&lol5;&lol5;&lol5;&lol5;&lol5;">
 <!ENTITY lol7 "&lol6;&lol6;&lol6;&lol6;&lol6;&lol6;&lol6;&lol6;&lol6;&lol6;">
 <!ENTITY lol8 "&lol7;&lol7;&lol7;&lol7;&lol7;&lol7;&lol7;&lol7;&lol7;&lol7;">
 <!ENTITY lol9 "&lol8;&lol8;&lol8;&lol8;&lol8;&lol8;&lol8;&lol8;&lol8;&lol8;">
]>
<rss version="2.0"><channel><item><title>&lol9; Bitcoin</title><guid>boom</guid></item></channel></rss>"""
EXTERNAL_ENTITY = """<?xml version="1.0"?>
<!DOCTYPE rss [<!ENTITY secret SYSTEM "file:///etc/hostname">]>
<rss version="2.0"><channel><item><title>Bitcoin &secret;</title><guid>xxe</guid></item></channel></rss>"""


# --- calendar ----------------------------------------------------------------------------------

def test_calendar_keeps_high_impact_usd_events_with_their_offsets(tmp_path):
    web = Web({CAL_URL: (200, json.dumps(WEEK + BAD_ROWS))})
    clock = Clock(utc(2026, 12, 14, 6))
    mon = monitor(tmp_path, web, clock)
    assert run(mon.poll_calendar()) == 6
    assert web.urls() == [CAL_URL]

    got = mon.upcoming(utc(2026, 12, 14), hours=24 * 7)
    assert [(e["title"], e["ts"]) for e in got] == KEPT                      # oldest first
    assert got[0] == {"title": "Retail Sales m/m", "ts": KEPT[0][1], "impact": "High", "kind": "other"}
    assert [e["kind"] for e in got] == ["other", "CPI", "FOMC", "FOMC", "PCE", "other"]   # events.classify
    assert got[-1]["impact"] == "High"                                       # "usd" / "high" normalised
    assert all(set(e) == {"title", "ts", "impact", "kind"} and type(e["ts"]) is float for e in got)
    json.dumps(got)                                                          # plain data for the desk report
    # the range is [now - after_min (90 at the defaults), now + hours]: a later `now` is fine while the
    # monitor's own clock says the copy is fresh
    assert [e["title"] for e in mon.upcoming(utc(2026, 12, 16, 13, 30), hours=6)] == \
        ["CPI m/m", "Federal Funds Rate", "FOMC Press Conference"]
    assert [e["title"] for e in mon.upcoming(utc(2026, 12, 16, 15), hours=6)] == \
        ["CPI m/m", "Federal Funds Rate", "FOMC Press Conference"]          # CPI 90 minutes ago: still listed
    assert mon.upcoming(utc(2026, 12, 16, 15, 0, 1), hours=1) == []
    assert mon.upcoming(utc(2026, 12, 19), hours=24) == []                   # fresh, nothing in range: []

    cal = status(mon)["calendar"]
    assert cal == FeedStatus("forexfactory", "calendar", True, clock.now, cal.detail)
    assert "6 high-impact USD events" in cal.detail and "8 rows skipped" in cal.detail


def test_calendar_offsets_follow_new_york_daylight_saving():
    rows = [ff("Non-Farm Employment Change", "USD", "2026-03-06T08:30:00-05:00", "High"),   # EST
            ff("CPI m/m", "USD", "2026-03-11T08:30:00-04:00", "High"),                     # EDT from 8 March
            ff("Advance GDP q/q", "USD", "2026-10-29T08:30:00-04:00", "High"),             # still EDT
            ff("Non-Farm Employment Change", "USD", "2026-11-06T08:30:00-05:00", "High"),  # EST from 1 November
            ff("Treasury Refunding", "USD", "2026-03-20T12:30:00Z", "High"),               # plain UTC
            ff("ECB Press Conference", "EUR", "2026-03-12T09:45:00-04:00", "High")]
    events, span, skipped = parse_calendar(json.dumps(rows).encode())
    assert skipped == 0
    when = [e["ts"] for e in events]
    wall = [datetime(2026, 3, 6, 8, 30, tzinfo=NY), datetime(2026, 3, 11, 8, 30, tzinfo=NY),
            datetime(2026, 10, 29, 8, 30, tzinfo=NY), datetime(2026, 11, 6, 8, 30, tzinfo=NY)]
    assert when[:4] == [w.timestamp() for w in wall]                         # 08:30 in New York, every time
    assert when == [utc(2026, 3, 6, 13, 30), utc(2026, 3, 11, 12, 30), utc(2026, 10, 29, 12, 30),
                    utc(2026, 11, 6, 13, 30), utc(2026, 3, 20, 12, 30)]
    assert span == (utc(2026, 3, 6, 13, 30), utc(2026, 11, 6, 13, 30))      # every readable row, EUR included
    assert [e["kind"] for e in events] == ["NFP", "CPI", "other", "NFP", "other"]


@pytest.mark.parametrize("body, words", [
    (b"<html>Request denied</html>", "not valid JSON"),
    (b'{"error": "rate limited"}', "not a list"),
    (b"[]", "no events"),
    (json.dumps([{"title": "x"}, 5, None]).encode(), "0 of 3"),
])
def test_parse_calendar_says_plainly_what_is_wrong(body, words):
    with pytest.raises(ValueError, match=words):
        parse_calendar(body)


def test_calendar_repoll_replaces_the_week_without_duplicates(tmp_path):
    web = Web({CAL_URL: (200, json.dumps(WEEK))})
    clock = Clock(utc(2026, 12, 14, 6))
    mon = monitor(tmp_path, web, clock)
    assert run(mon.poll_calendar()) == 6
    clock.now += 6 * H
    assert run(mon.poll_calendar()) == 6
    everything = (utc(2026, 12, 13), 24 * 21)
    assert len(mon.upcoming(*everything)) == 6

    # the same week published again: PCE moved an hour, UoM dropped, a speech added
    changed = [dict(r, date="2026-12-18T09:30:00-05:00") if r["title"].startswith("Core PCE") else r
               for r in WEEK if not r["title"].startswith("Prelim UoM")]
    changed.append(ff("Fed Chair Powell Speaks", "USD", "2026-12-17T12:00:00-05:00", "High"))
    web.routes[CAL_URL] = (200, json.dumps(changed))
    clock.now += 6 * H
    assert run(mon.poll_calendar()) == 6
    got = {e["title"]: e["ts"] for e in mon.upcoming(*everything)}
    assert len(got) == 6 and len(mon.upcoming(*everything)) == 6
    assert got["Core PCE Price Index m/m"] == utc(2026, 12, 18, 14, 30)
    assert "Prelim UoM Consumer Sentiment" not in got and got["Fed Chair Powell Speaks"] == utc(2026, 12, 17, 17)

    # next week's file leaves this week's rows alone
    web.routes[CAL_URL] = (200, json.dumps([ff("ISM Manufacturing PMI", "USD", "2026-12-21T10:00:00-05:00", "High"),
                                            ff("Christmas Day", "USD", "2026-12-25T00:00:00-05:00", "Holiday")]))
    clock.now = utc(2026, 12, 20, 18)
    assert run(mon.poll_calendar()) == 1
    titles = [e["title"] for e in mon.upcoming(*everything)]
    assert len(titles) == 7 and titles[-1] == "ISM Manufacturing PMI" and "CPI m/m" in titles


def test_calendar_rows_are_kept_thirty_days(tmp_path):
    path = tmp_path / "perps-intel.sqlite"
    web = Web({CAL_URL: (200, json.dumps(WEEK))})
    clock = Clock(utc(2026, 12, 14, 6))
    mon = monitor(tmp_path, web, clock)
    run(mon.poll_calendar())
    later = [ff("ISM Manufacturing PMI", "USD", "2027-01-18T10:00:00-05:00", "High")]
    web.routes[CAL_URL] = (200, json.dumps(later))

    def stored():
        db = sqlite3.connect(path)
        try:
            return [row[0] for row in db.execute("SELECT title FROM news_calendar ORDER BY ts")]
        finally:
            db.close()

    clock.now = PCE + 30 * D                                                 # PCE is exactly 30 days old
    assert run(mon.poll_calendar()) == 1
    assert stored() == [PCE_TITLE, UOM_TITLE, "ISM Manufacturing PMI"]
    clock.now += 1
    run(mon.poll_calendar())
    assert stored() == [UOM_TITLE, "ISM Manufacturing PMI"]
    mon.close()


def test_upcoming_reaches_back_by_the_longest_after_window(tmp_path):
    web = Web({CAL_URL: (200, json.dumps(WEEK))})
    clock = Clock(utc(2026, 12, 18, 0))
    mon = monitor(tmp_path, web, clock)                                      # no after_min given: 90
    run(mon.poll_calendar())

    def titles(m, now, hours=0):
        return [e["title"] for e in m.upcoming(now, hours)]

    assert max(a for _, a in PERPS_DEFAULTS["events"]["windows_min"].values()) == 90   # what the engine passes
    assert titles(mon, PCE + 90 * M) == [PCE_TITLE, UOM_TITLE]               # UoM is at PCE + 90 minutes
    assert titles(mon, PCE + 90 * M + 1) == [UOM_TITLE]
    assert titles(mon, PCE - H, hours=1) == [PCE_TITLE]                      # now + hours is inclusive too
    assert titles(mon, PCE - H - 1, hours=1) == []
    short = NewsMonitor(ncfg(after_min=30), web.client(), tmp_path / "perps-intel.sqlite", clock=clock)
    assert titles(short, PCE + 30 * M) == [PCE_TITLE] and titles(short, PCE + 30 * M + 1) == []
    assert titles(short, PCE + 30 * M, hours=1.5) == [PCE_TITLE, UOM_TITLE]  # fractional hours are fine
    for bad in (float("nan"), float("inf"), True, "soon"):
        with pytest.raises(ValueError):
            mon.upcoming(bad)
    for bad in (-1, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            mon.upcoming(PCE, hours=bad)


def test_event_calendar_applies_the_windows_to_upcoming(tmp_path):
    """2.1: the monitor has no event state; EventCalendar.state(now, upcoming(now)) is the only window logic."""
    web = Web({CAL_URL: (200, json.dumps(WEEK))})
    mon = monitor(tmp_path, web, Clock(utc(2026, 12, 18, 0)))
    run(mon.poll_calendar())
    assert not hasattr(mon, "event_state")
    cal = EventCalendar(PERPS_DEFAULTS["events"])

    def state(now):
        return cal.state(now, mon.upcoming(now))

    assert state(PCE - 30 * M - 1) == {"blackout": False, "next_title": PCE_TITLE, "next_ts": PCE - 30 * M,
                                       "minutes_to_next": pytest.approx(1 / 60), "kind": "PCE",
                                       "source": "forexfactory"}
    assert state(PCE - 30 * M) == {"blackout": True, "next_title": PCE_TITLE, "next_ts": PCE - 30 * M,
                                   "minutes_to_next": 0.0, "kind": "PCE", "source": "forexfactory"}
    assert state(PCE)["blackout"] is True and state(PCE + 30 * M)["blackout"] is True    # a closed interval
    moved_on = state(PCE + 30 * M + 1)                                       # past the PCE window: UoM next
    assert moved_on["blackout"] is False and moved_on["next_title"] == UOM_TITLE and moved_on["kind"] == "other"
    assert moved_on["next_ts"] == UOM - 15 * M
    assert moved_on["minutes_to_next"] == pytest.approx((UOM - 15 * M - PCE - 30 * M - 1) / 60)
    assert state(UOM - 15 * M)["blackout"] is True and state(UOM + 15 * M)["blackout"] is True
    assert state(UOM + 15 * M + 1) == {"blackout": False, "next_title": None, "next_ts": None,
                                       "minutes_to_next": None, "kind": None, "source": "forexfactory"}


def test_the_fomc_after_window_is_still_seen_ninety_minutes_later(tmp_path):
    web = Web({CAL_URL: (200, json.dumps(WEEK))})
    mon = monitor(tmp_path, web, Clock(utc(2026, 12, 16, 12)))
    run(mon.poll_calendar())
    cal = EventCalendar(PERPS_DEFAULTS["events"])
    conference = utc(2026, 12, 16, 19, 30)
    inside = cal.state(conference + 90 * M, mon.upcoming(conference + 90 * M))
    assert inside["blackout"] is True and inside["next_title"] == "FOMC Press Conference" and inside["kind"] == "FOMC"
    after = cal.state(conference + 90 * M + 1, mon.upcoming(conference + 90 * M + 1))
    assert after["blackout"] is False and after["source"] == "forexfactory"


def test_upcoming_is_none_while_the_calendar_is_unknown(tmp_path):
    web = Web({CAL_URL: (500, "upstream down")})
    clock = Clock(utc(2026, 12, 18, 0))
    mon = monitor(tmp_path, web, clock)
    cal = EventCalendar(PERPS_DEFAULTS["events"])
    assert mon.upcoming(clock.now) is None                                   # never fetched: unknown, not []
    assert cal.state(clock.now, mon.upcoming(clock.now))["source"] == "fixed_windows"
    assert status(mon)["calendar"] == FeedStatus("forexfactory", "calendar", False, None, "not fetched yet")
    assert run(mon.poll_calendar()) == 0
    assert mon.upcoming(clock.now) is None and mon.upcoming(clock.now, 24 * 7) is None   # the only attempt failed
    st = status(mon)["calendar"]
    assert not st.ok and st.last_ts is None and "HTTP 500" in st.detail

    web.routes[CAL_URL] = (200, json.dumps(WEEK))
    fetched = clock.now = clock.now + 60
    assert run(mon.poll_calendar()) == 6

    web.routes[CAL_URL] = (503, "")                                          # a failure keeps what we had ...
    clock.now = fetched + H
    assert run(mon.poll_calendar()) == 0
    assert cal.state(PCE, mon.upcoming(PCE))["blackout"] is True
    st = status(mon)["calendar"]
    assert not st.ok and st.last_ts == fetched and "HTTP 503" in st.detail
    assert "last good data 60 min ago" in st.detail

    # ... and it ages out on the monitor's own clock, whatever `now` asks about
    clock.now = fetched + D                                                  # at its stale limit: still known
    assert mon.upcoming(clock.now) == []                                     # fresh, nothing left this week
    assert [e["title"] for e in mon.upcoming(PCE)] == [PCE_TITLE, UOM_TITLE]   # a past moment is answered too
    clock.now = fetched + D + 1                                              # older than its limit: unknown
    assert mon.upcoming(clock.now) is None and mon.upcoming(PCE) is None
    assert cal.state(PCE, mon.upcoming(PCE))["source"] == "fixed_windows"

    # the limit comes from stale_after_s, also for a restarted monitor reading the same file
    short = NewsMonitor(ncfg(stale_after_s={"calendar": 600}), web.client(), tmp_path / "perps-intel.sqlite",
                        clock=clock)
    clock.now = fetched + 600
    assert short.upcoming(clock.now) is not None
    clock.now = fetched + 601
    assert short.upcoming(clock.now) is None
    plain = {k: v for k, v in ncfg().items() if k != "stale_after_s"}       # no stale_after_s: one day
    fallback = NewsMonitor(plain, web.client(), tmp_path / "perps-intel.sqlite", clock=clock)
    clock.now = fetched + D
    assert fallback.upcoming(clock.now) == []
    clock.now = fetched + D + 1
    assert fallback.upcoming(clock.now) is None


def test_upcoming_is_none_when_the_stored_calendar_cannot_be_read(tmp_path):
    path = tmp_path / "perps-intel.sqlite"
    clock = Clock(utc(2026, 12, 18, 0))
    mon = monitor(tmp_path, Web({CAL_URL: (200, json.dumps(WEEK))}), clock)
    run(mon.poll_calendar())
    assert len(mon.upcoming(PCE)) == 2
    raw = sqlite3.connect(path, isolation_level=None)
    raw.execute("INSERT INTO news_calendar (ts, title, impact, kind) VALUES ('soon', 'Garbled row', 'High', 'other')")
    assert mon.upcoming(PCE) is None                                         # a stored row that cannot be read
    raw.execute("DELETE FROM news_calendar WHERE title = 'Garbled row'")
    assert len(mon.upcoming(PCE)) == 2
    reader = NewsMonitor(ncfg(), None, path, clock=clock)                    # read-only, as the desk opens it
    assert len(reader.upcoming(PCE)) == 2
    raw.execute("UPDATE news_meta SET value = 'not json' WHERE key = 'calendar'")
    assert reader.upcoming(PCE) is None                                      # its freshness cannot be read
    assert status(reader)["calendar"].ok is False
    raw.close()
    reader.close()
    mon.close()


def test_upcoming_is_none_past_the_days_the_last_answer_covered(tmp_path):
    """Forex Factory answers with one New York week (live answer of 2026-12-18: Sunday 16:30 to Friday 10:00
    New York time). A copy of the old week fetched just before the turn is fresh for a day yet says nothing
    about the new week: upcoming() is None there (EventCalendar falls back), never "no releases"."""
    path = tmp_path / "perps-intel.sqlite"
    clock = Clock(datetime(2026, 12, 20, 23, 0, tzinfo=NY).timestamp())     # Sunday night: FF still on last week
    web = Web({CAL_URL: (200, json.dumps(WEEK))})                            # rows Mon Dec 14 .. Fri Dec 18
    mon = monitor(tmp_path, web, clock)
    assert run(mon.poll_calendar()) == 6 and status(mon)["calendar"].ok
    cal = EventCalendar(PERPS_DEFAULTS["events"])
    covered_end = datetime(2026, 12, 19, tzinfo=NY).timestamp()             # midnight after the last row's day
    monday_ism = datetime(2026, 12, 21, 10, 0, tzinfo=NY).timestamp()
    assert mon.upcoming(covered_end - 1) == []                               # Friday 23:59:59: known, nothing left
    assert [e["title"] for e in mon.upcoming(PCE)] == [PCE_TITLE, UOM_TITLE]   # the old week still answers
    assert len(mon.upcoming(utc(2026, 12, 13), 24 * 7)) == 6                # a moment before its first day too
    assert mon.upcoming(covered_end) is None and mon.upcoming(clock.now) is None
    assert mon.upcoming(monday_ism - 30 * M) is None
    assert cal.state(monday_ism - 20 * M, mon.upcoming(monday_ism - 20 * M))["source"] == "fixed_windows"
    reader = NewsMonitor(ncfg(), None, path, clock=clock)                    # the desk reads the same answer
    assert reader.upcoming(monday_ism - 30 * M) is None and len(reader.upcoming(PCE)) == 2

    # the new week arrives: Monday is known again, and the old week's rows stay
    web.routes[CAL_URL] = (200, json.dumps([ff("ISM Manufacturing PMI", "USD", "2026-12-21T10:00:00-05:00", "High"),
                                            ff("Christmas Day", "USD", "2026-12-25T00:00:00-05:00", "Holiday")]))
    clock.now += H
    assert run(mon.poll_calendar()) == 1
    assert [e["title"] for e in mon.upcoming(monday_ism - 30 * M)] == ["ISM Manufacturing PMI"]
    assert [e["title"] for e in reader.upcoming(monday_ism - 30 * M)] == ["ISM Manufacturing PMI"]
    assert cal.state(monday_ism - 5 * M, mon.upcoming(monday_ism - 5 * M))["source"] == "forexfactory"
    assert [e["title"] for e in mon.upcoming(PCE)] == [PCE_TITLE, UOM_TITLE]
    assert mon.upcoming(datetime(2026, 12, 26, tzinfo=NY).timestamp()) is None   # past Friday Dec 25 again

    # a cache that serves the old week once more: unknown again, until the new week comes back
    web.routes[CAL_URL] = (200, json.dumps(WEEK))
    clock.now += H
    assert run(mon.poll_calendar()) == 6
    assert mon.upcoming(monday_ism - 30 * M) is None

    raw = sqlite3.connect(path, isolation_level=None)
    raw.execute("DELETE FROM news_meta WHERE key = 'calendar_until'")        # a file from before the key existed
    assert [e["title"] for e in mon.upcoming(monday_ism - 30 * M)] == ["ISM Manufacturing PMI"]
    for junk in ("'soon'", "'1e999'", "'[1]'", "'true'"):                    # anything else: unknown
        raw.execute(f"INSERT OR REPLACE INTO news_meta (key, value) VALUES ('calendar_until', {junk})")
        assert mon.upcoming(PCE) is None and reader.upcoming(PCE) is None, junk
    raw.close()
    reader.close()
    mon.close()


def test_calendar_until_is_the_end_of_the_covered_days_while_the_calendar_is_fresh(tmp_path):
    """calendar_until() is where upcoming() turns to None: the midnight after the last New York day the
    last good answer covered. Never fetched, stale, missing or unreadable: None (unknown)."""
    path = tmp_path / "perps-intel.sqlite"
    clock = Clock(datetime(2026, 12, 18, 9, 0, tzinfo=NY).timestamp())
    web = Web({CAL_URL: (500, "down")})
    mon = monitor(tmp_path, web, clock)
    assert mon.calendar_until() is None                                      # never fetched
    assert run(mon.poll_calendar()) == 0 and mon.calendar_until() is None   # a failed poll saves nothing
    web.routes[CAL_URL] = (200, json.dumps(WEEK))                            # rows Mon Dec 14 .. Fri Dec 18
    assert run(mon.poll_calendar()) == 6
    covered_end = datetime(2026, 12, 19, tzinfo=NY).timestamp()
    assert mon.calendar_until() == covered_end
    assert mon.upcoming(covered_end - 1) == [] and mon.upcoming(covered_end) is None
    reader = NewsMonitor(ncfg(), None, path, clock=clock)                    # the desk reads the same answer
    assert reader.calendar_until() == covered_end
    raw = sqlite3.connect(path, isolation_level=None)
    raw.execute("DELETE FROM news_meta WHERE key = 'calendar_until'")        # a file from before the key existed
    assert mon.calendar_until() is None and mon.upcoming(covered_end - 1) == []
    raw.execute("INSERT OR REPLACE INTO news_meta (key, value) VALUES ('calendar_until', 'soon')")
    assert mon.calendar_until() is None and reader.calendar_until() is None
    raw.close()
    assert run(mon.poll_calendar()) == 6 and mon.calendar_until() == covered_end
    clock.now += PERPS_DEFAULTS["stale_after_s"]["calendar"] + 1             # the last good answer is stale
    assert mon.calendar_until() is None and reader.calendar_until() is None
    reader.close()
    mon.close()


@pytest.mark.parametrize("over, words", [
    ({"after_min": -1}, "after_min"),
    ({"after_min": float("nan")}, "after_min"),
    ({"after_min": "90"}, "after_min"),
    ({"after_min": True}, "after_min"),
    ({"stale_after_s": {"calendar": 0}}, "stale_after_s"),
    ({"stale_after_s": {"headlines": "soon"}}, "stale_after_s"),
    ({"stale_after_s": [86400]}, "stale_after_s"),
    ({"rss": FEED_A}, "rss"),
    ({"rss": [FEED_A, 7]}, "rss"),
    ({"rss": ["http://news-a.example.test/rss"]}, "rss"),                   # https only, as section 4 says
    ({"rss": [f"https://news-{n}.example.test/rss" for n in range(21)]}, "rss"),   # at most 20 feeds
    ({"max_items": 0}, "max_items"),
    ({"max_items": 9}, "max_items"),
    ({"max_items": 10001}, "max_items"),
    ({"calendar_url": None}, "calendar_url"),
    ({"calendar_url": "http://calendar.example.test/week.json"}, "calendar_url"),
    ({"calendar_poll_s": 299}, "calendar_poll_s"),                           # Forex Factory is asked rarely
    ({"rss_poll_s": 29}, "rss_poll_s"),
])
def test_monitor_rejects_bad_settings_before_touching_the_file(tmp_path, over, words):
    with pytest.raises(ValueError, match=words):
        NewsMonitor(ncfg(**over), Web().client(), tmp_path / "perps-intel.sqlite")
    assert not (tmp_path / "perps-intel.sqlite").exists()


@pytest.mark.parametrize("body, words", [
    ("<html>Request denied</html>", "not valid JSON"),
    ('{"error": "rate limited"}', "not a list"),
    ("[]", "no events"),
    (json.dumps([{"title": "x"}, 5, None]), "0 of 3"),
    ("[" * 100000 + "]" * 100000, "not valid JSON"),
])
def test_calendar_bad_answers_keep_what_we_had(tmp_path, body, words):
    web = Web({CAL_URL: (200, json.dumps(WEEK))})
    clock = Clock(utc(2026, 12, 14, 6))
    mon = monitor(tmp_path, web, clock)
    run(mon.poll_calendar())
    first = clock.now
    web.routes[CAL_URL] = (200, body)
    clock.now += H
    assert run(mon.poll_calendar()) == 0
    cal = status(mon)["calendar"]
    assert not cal.ok and words in cal.detail and cal.last_ts == first
    assert len(mon.upcoming(utc(2026, 12, 14), 24 * 7)) == 6


def test_calendar_refuses_an_oversized_answer(tmp_path):
    web = Web({CAL_URL: (200, "[" + " " * 3_000_000 + "]")})
    mon = monitor(tmp_path, web, Clock(T0))
    assert run(mon.poll_calendar()) == 0
    assert "too large" in status(mon)["calendar"].detail
    assert mon.upcoming(T0) is None


def test_network_failures_read_plainly_and_rate_limits_wait(tmp_path):
    def slow(request):
        raise httpx.ReadTimeout("slow", request=request)

    def refused(request):
        raise httpx.ConnectError("refused", request=request)

    web = Web({CAL_URL: slow, FEED_A: refused, FEED_B: (429, "slow down")})
    clock = Clock(T0)
    mon = monitor(tmp_path, web, clock)
    assert run(mon.poll_calendar()) == 0 and run(mon.poll_headlines()) == 0
    st = status(mon)
    assert not st["calendar"].ok and "timed out" in st["calendar"].detail
    assert not st["headlines"].ok and "connection failed" in st["headlines"].detail
    assert "news-b.example.test: HTTP 429" in st["headlines"].detail
    assert mon.features("BTC", clock.now) == {}

    # a feed that said "too many requests" is left alone for 15 minutes; the others are retried
    web.requests.clear()
    clock.now += 3 * M
    run(mon.poll_headlines())
    assert web.urls() == [FEED_A]
    clock.now = T0 + 15 * M
    web.requests.clear()
    run(mon.poll_headlines())
    assert web.urls() == [FEED_A, FEED_B]

    # Retry-After is honoured when it asks for longer
    web.routes[CAL_URL] = lambda r: httpx.Response(429, headers={"Retry-After": "3600"}, text="later")
    run(mon.poll_calendar())
    web.requests.clear()
    clock.now += 30 * M
    assert run(mon.poll_calendar()) == 0 and web.urls() == []
    clock.now += 31 * M
    run(mon.poll_calendar())
    assert web.urls() == [CAL_URL]


def test_a_geo_block_reads_as_blocked(tmp_path):
    web = Web({CAL_URL: (451, "Unavailable For Legal Reasons")})
    mon = monitor(tmp_path, web, Clock(T0))
    assert run(mon.poll_calendar()) == 0
    assert "blocked in this region (HTTP 451)" in status(mon)["calendar"].detail


# --- headlines ---------------------------------------------------------------------------------

def test_rss_items_are_stored_once_with_our_own_first_seen(tmp_path):
    feed = rss(A1, A2, A1,                                                   # the same guid twice in one answer
               item("Tether mints another $1B as stablecoin supply grows",
                    link="https://news-a.example.test/markets/tether-mints"),
               item("SEC delays decision on Ethereum staking ETF"),         # neither guid nor link: the title
               item(None, "a-9", "https://news-a.example.test/untitled"))  # no title: not a headline
    web = Web({FEED_A: (200, feed), FEED_B: (200, atom(B1))})
    clock = Clock(T0)
    mon = monitor(tmp_path, web, clock)
    assert run(mon.poll_headlines()) == 5
    assert web.urls() == [FEED_A, FEED_B]

    clock.now += 3 * M
    feed2 = rss(item("SEC delays decision on Ethereum staking ETF"), A2, A1,
                item("Tether mints another $1B as stablecoin supply grows",
                     link="https://news-a.example.test/markets/tether-mints"))
    web.routes[FEED_A] = (200, feed2)
    assert run(mon.poll_headlines()) == 0                                    # nothing new: nothing stored twice

    rows = {r["title"]: r for r in mon.recent(20)}
    assert len(rows) == 5 and len(mon.recent(20)) == 5
    btc = rows["Bitcoin ETF inflows surge as BTC tops $100,000"]
    assert btc["first_seen"] == T0                                           # when we saw it, not when they said
    assert btc["published"] == utc(2026, 12, 18, 11, 58)                     # theirs, kept apart
    assert btc["source"] == "news-a.example.test" and btc["link"] == "https://news-a.example.test/markets/btc-etf-inflows"
    assert btc["assets"] == ["BTC"] and set(btc["categories"]) == {"etf", "market"} and btc["sentiment"] > 0
    assert rows["Tether mints another $1B as stablecoin supply grows"]["assets"] == []
    eth = rows["SEC delays decision on Ethereum staking ETF"]
    assert eth["assets"] == ["ETH"] and {"regulation", "etf"} <= set(eth["categories"]) and eth["link"] is None
    b1 = rows["Ether & Bitcoin slide after hot CPI print"]
    assert b1["assets"] == ["BTC", "ETH"] and b1["link"] == "https://news-b.example.test/ether-bitcoin-slide"
    assert b1["published"] == utc(2026, 12, 18, 11, 30) and b1["sentiment"] < 0
    assert set(btc) == {"title", "source", "link", "first_seen", "published", "assets", "categories",
                        "sentiment", "fresh"}
    json.dumps(mon.recent(20))


def test_dedupe_uses_the_guid_then_the_link_then_the_title(tmp_path):
    feed = rss(item("Bitcoin climbs", "g-1", "https://news-a.example.test/one"),
               item("Bitcoin climbs further (headline edited)", "g-1", "https://news-a.example.test/one-moved"),
               item("Bitcoin climbs", "g-2", "https://news-a.example.test/one"),     # its own guid: its own item
               item("Ether slides", link="https://news-a.example.test/two"),
               item("Ether slides, title edited", link="https://news-a.example.test/two"),   # no guid: the link
               item("Solana steady"),
               item("Solana steady"),                                         # neither: the title
               item("Solana steady", link="https://news-a.example.test/three"))   # a link makes another key
    web = Web({FEED_A: (200, feed), FEED_B: (200, atom(entry("Bitcoin climbs", "g-1", "https://b.example.test/x")))})
    mon = monitor(tmp_path, web, Clock(T0))
    assert run(mon.poll_headlines()) == 5                                    # B's id "g-1" is that guid again
    assert sorted(r["title"] for r in mon.recent(20)) == ["Bitcoin climbs", "Bitcoin climbs", "Ether slides",
                                                          "Solana steady", "Solana steady"]
    mon.close()


def test_feeds_are_parsed_with_defusedxml_only():
    import ast
    import inspect

    from ctmc.perps import news, polymarket

    for module in (news, polymarket):
        imported = set()
        for node in ast.walk(ast.parse(inspect.getsource(module))):
            if isinstance(node, ast.Import):
                imported |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported |= {f"{node.module}.{alias.name}" for alias in node.names} | {node.module or ""}
        assert not any(name.split(".")[0] in ("xml", "lxml", "html5lib", "bs4") for name in imported), module
    assert "defusedxml.ElementTree" in {f"{n.module}.{a.name}" for n in ast.walk(ast.parse(inspect.getsource(news)))
                                        if isinstance(n, ast.ImportFrom) for a in n.names}


def test_atom_and_rss1_feeds_parse():
    items = parse_feed(atom(B1, entry("Solana &lt;b&gt;breaks out&lt;/b&gt;", "tag:x,2026:s", "https://x.example.test/s",
                                      updated="2026-12-18T12:20:00Z", published="2026-12-18T12:15:00+01:00"))
                       .encode("utf-8"))
    assert [i["title"] for i in items] == ["Ether & Bitcoin slide after hot CPI print", "Solana breaks out"]
    assert items[0]["guid"] == "tag:news-b.example.test,2026:b-1"
    assert items[0]["link"] == "https://news-b.example.test/ether-bitcoin-slide"   # rel="alternate", not "replies"
    assert items[1]["published"] == utc(2026, 12, 18, 11, 15)                       # <published> before <updated>

    rdf = ('<?xml version="1.0"?><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
           'xmlns="http://purl.org/rss/1.0/" xmlns:dc="http://purl.org/dc/elements/1.1/">'
           '<channel rdf:about="https://r.example.test/"><title>RSS 1.0</title></channel>'
           '<item rdf:about="https://r.example.test/eth-gas"><title>ETH gas fees hit a record low</title>'
           "<link>https://r.example.test/eth-gas</link><dc:date>2026-12-18T10:00:00Z</dc:date></item></rdf:RDF>")
    (one,) = parse_feed(rdf.encode())
    assert one == {"title": "ETH gas fees hit a record low", "guid": "https://r.example.test/eth-gas",
                   "link": "https://r.example.test/eth-gas", "published": utc(2026, 12, 18, 10)}


def test_malicious_xml_is_refused_and_the_other_feed_still_counts(tmp_path):
    web = Web({FEED_A: (200, BILLION_LAUGHS), FEED_B: (200, atom(B1))})
    clock = Clock(T0)
    mon = monitor(tmp_path, web, clock)
    assert run(mon.poll_headlines()) == 1                                    # only the good feed's item
    assert [r["title"] for r in mon.recent(10)] == ["Ether & Bitcoin slide after hot CPI print"]
    news = status(mon)["headlines"]
    assert news.ok and "1 of 2 feeds ok" in news.detail and "unsafe XML refused" in news.detail

    web.routes[FEED_A] = (200, EXTERNAL_ENTITY)
    clock.now += 3 * M
    assert run(mon.poll_headlines()) == 0
    assert "unsafe XML refused" in status(mon)["headlines"].detail
    assert all("secret" not in r["title"] for r in mon.recent(10))

    for body, words in (("<rss><channel><item><title>broken", "not well-formed"),
                        ("<!DOCTYPE html><html><body>&nbsp;Just a moment...</body></html>", "not well-formed"),
                        ("<html><body>Just a moment...</body></html>", "not an RSS or Atom feed")):
        web.routes[FEED_A] = (200, body)
        clock.now += 3 * M
        run(mon.poll_headlines())
        assert words in status(mon)["headlines"].detail


@pytest.mark.parametrize("title, assets", [
    ("Bitcoin tops $100,000 for the first time", ["BTC"]),
    ("BTC slips below $95K", ["BTC"]),
    ("Whales scoop up 20,000 bitcoins", ["BTC"]),
    ("Bitcoin's hashrate hits a record", ["BTC"]),
    ("$BTC and #ETH lead the bounce", ["BTC", "ETH"]),
    ("Ether rallies 8% as ETH/BTC recovers", ["BTC", "ETH"]),
    ("Ethereum developers set the next upgrade date", ["ETH"]),
    ("ether ETFs see a quiet week", ["ETH"]),
    ("Tether mints another $1 billion USDT", []),
    ("WBTC supply shrinks on Ethereum", ["ETH"]),
    ("stETH discount widens", []),
    ("Ethena passes $10B", ["ENA"]),
    ("Traders near a decision as meme hype cools after pump", []),
    ("Hyperliquid and Pump.fun lead fees", ["HYPE", "PUMP"]),
    ("Etherscan adds a new explorer", []),
    ("Solana ETF filings pile up", ["SOL"]),
    ("SOL-USD breaks out", ["SOL"]),
    ("SOLANA, solana and Sol", ["SOL"]),
    ("A solution for console gamers", []),
    ("ETHBTC and SOLUSDT pairs", []),
    ("Bitcoin, Ether and Solana all fall", ["BTC", "ETH", "SOL"]),
    ("", []),
])
def test_asset_tags_are_word_bounded(title, assets):
    assert tag_assets(title) == assets


@pytest.mark.parametrize("title, cats", [
    ("Exchange hacked: $200M drained from hot wallet", {"security"}),
    ("DeFi protocol exploited in flash-loan attack", {"security"}),
    ("Hackers stole $30M from a bridge", {"security"}),
    ("Data breach at a crypto lender", {"security"}),
    ("Stolen funds traced to a mixer", {"security"}),
    ("SEC sues exchange over unregistered securities", {"regulation"}),
    ("Senate bill would ban stablecoin yield", {"regulation"}),
    ("Spot Solana ETF approved", {"etf"}),
    ("Fed holds as CPI cools", {"macro"}),
    ("Rate cut bets grow after jobs report", {"macro"}),
    ("Bitcoin price surges to a record high", {"market"}),
    ("Exchange to delist privacy coins", {"listing"}),
    ("Coinbase listing for a new token", {"listing"}),
    ("Developer conference opens in Lisbon", set()),
])
def test_categories(title, cats):
    assert set(_tag_categories(title)) == cats


def test_categories_come_in_a_fixed_order():
    assert _tag_categories("SEC approves spot ETF listing as Bitcoin price surges after CPI hack") == \
        ["regulation", "etf", "security", "macro", "market", "listing"]


def test_sentiment_lexicon():
    assert sentiment("Bitcoin surges to a record high") == 1.0
    assert sentiment("Exchange hacked, funds stolen") == -1.0
    assert sentiment("Bitcoin price unchanged ahead of the Fed") == 0.0
    assert sentiment("Ether rallies despite ETF outflows") == 0.0
    assert sentiment("Bitcoin fails to rally") == -1.0                      # a negation flips the word after it
    assert sentiment("Regulator does not reject the Solana ETF") == 1.0
    assert sentiment("Bitcoin surges, Ether slides, Solana plunges") == pytest.approx(-1 / 3)
    for title in ("", "!!!", "BTC " * 500, "crash " * 50 + "rally"):
        assert -1.0 <= sentiment(title) <= 1.0


def test_features_count_the_last_hour_and_raise_security_alerts(tmp_path):
    web = Web({FEED_A: (200, rss(A1, A2)), FEED_B: (200, atom(B1))})
    clock = Clock(T0)
    mon = monitor(tmp_path, web, clock)
    quiet = {"count_1h": 0, "sentiment_1h": None, "security_alert": False, "top": None}

    def poll(at):
        clock.now = at
        return run(mon.poll_headlines())

    assert mon.features("BTC", T0) == {}                                    # never fetched
    assert poll(T0) == 3                                                     # first poll: a backlog of unknown age
    assert mon.features("BTC", T0) == quiet                                  # listed, never counted as news
    assert [r["fresh"] for r in mon.recent(5)] == [False, False, False]
    # a security headline of unknown age still raises the alert for 30 minutes: unknown never helps
    assert mon.features("SOL", T0) == dict(quiet, security_alert=True)

    web.routes[FEED_A] = (200, rss(A3, A1, A2))
    web.routes[FEED_B] = (500, "")                                           # one feed down: still available
    assert poll(T0 + 10 * M) == 1
    a3 = "Bitcoin exchange hacked, $200M in BTC stolen"
    btc = mon.features("BTC", T0 + 10 * M)
    assert btc == {"count_1h": 1, "sentiment_1h": sentiment(a3), "security_alert": True,
                   "top": {"title": a3, "first_seen": T0 + 10 * M, "categories": ["security"]}}
    assert list(btc) == ["count_1h", "sentiment_1h", "security_alert", "top"]
    assert btc["sentiment_1h"] < 0                                           # an ancient pubDate changes nothing
    assert mon.features("btc", T0 + 10 * M) == btc                           # symbol case does not matter
    assert mon.features("SOL", T0 + 10 * M) == dict(quiet, security_alert=True)   # first seen 10 minutes ago
    assert mon.features("ETH", T0 + 10 * M)["count_1h"] == 0
    assert mon.features("BTC", T0 + 10 * M - 1) == quiet                     # not seen yet at that moment
    assert mon.features("XYZ", T0 + 10 * M) == {}                            # a symbol we cannot tag
    json.dumps(btc)

    web.routes[FEED_B] = (200, atom(B2, B1))
    assert poll(T0 + 20 * M) == 1
    b2 = "Ether rebounds as ETF outflows slow"
    eth = mon.features("ETH", T0 + 20 * M)
    assert eth["count_1h"] == 1 and eth["security_alert"] is False
    assert eth["top"] == {"title": b2, "first_seen": T0 + 20 * M, "categories": _tag_categories(b2)}

    poll(T0 + 30 * M)
    assert mon.features("SOL", T0 + 30 * M)["security_alert"] is True       # exactly 30 minutes: still on
    assert mon.features("SOL", T0 + 30 * M + 1)["security_alert"] is False
    assert mon.features("BTC", T0 + 40 * M)["security_alert"] is True       # 30 minutes after first seen
    late = mon.features("BTC", T0 + 40 * M + 1)
    assert late["security_alert"] is False and late["count_1h"] == 1

    poll(T0 + 65 * M)
    assert mon.features("BTC", T0 + 70 * M)["count_1h"] == 1                # exactly an hour old: still counted
    assert mon.features("BTC", T0 + 70 * M + 1) == quiet


def test_features_average_the_sentiment_and_name_the_newest_headline(tmp_path):
    web = Web({FEED_A: (200, rss(A1)), FEED_B: (200, atom())})
    clock = Clock(T0)
    mon = monitor(tmp_path, web, clock)
    run(mon.poll_headlines())                                                # the backlog
    up = item("Bitcoin surges past $110,000", "u-1")
    web.routes[FEED_A] = (200, rss(up, A1))
    clock.now = T0 + 3 * M
    run(mon.poll_headlines())
    down = "Bitcoin slides back below $100,000"
    web.routes[FEED_A] = (200, rss(item(down, "d-1"), item("Bitcoin rallies again", "r-1"), up, A1))
    clock.now = T0 + 6 * M
    assert run(mon.poll_headlines()) == 2
    got = mon.features("BTC", clock.now)
    assert got["count_1h"] == 3 and got["sentiment_1h"] == pytest.approx(1 / 3)
    assert got["top"]["title"] == down                                       # the newest; a tie keeps feed order


def test_features_are_empty_when_headlines_are_stale_or_down(tmp_path):
    web = Web({FEED_A: (200, rss(A1)), FEED_B: (200, atom(B1))})
    clock = Clock(T0)
    mon = monitor(tmp_path, web, clock)
    run(mon.poll_headlines())
    clock.now = T0 + 1800
    assert mon.features("BTC", clock.now) != {}                             # at the stale limit, on its own clock
    clock.now = T0 + 1801
    assert mon.features("BTC", clock.now) == {} and mon.features("BTC", T0) == {}   # older than it, whatever `now`
    clock.now = T0 + 5 * M
    assert mon.features("BTC", T0 + 2 * H) != {}                             # a later `now` cannot age it either
    web.routes[FEED_A] = web.routes[FEED_B] = (503, "")
    run(mon.poll_headlines())
    news = status(mon)["headlines"]
    assert not news.ok and news.last_ts == T0 and "0 of 2 feeds ok" in news.detail
    clock.now = T0 + 1800
    assert mon.features("BTC", clock.now) != {}                              # what we had is still young enough
    clock.now = T0 + 1801
    assert mon.features("BTC", clock.now) == {}
    news = status(mon)["headlines"]
    assert not news.ok and "last good data 30 min ago" in news.detail
    short = monitor(tmp_path, web, clock, stale_after_s={"headlines": 60})   # the limit comes from the section
    clock.now = T0 + 60
    assert short.features("BTC", clock.now) != {}
    clock.now = T0 + 61
    assert short.features("BTC", clock.now) == {}
    nothing = monitor(tmp_path / "other", web, clock, rss=[])
    assert run(nothing.poll_headlines()) == 0
    assert nothing.features("BTC", clock.now) == {} and "no RSS feeds configured" in status(nothing)["headlines"].detail
    assert (tmp_path / "other" / "perps-intel.sqlite").exists()


def test_items_first_seen_after_a_feed_gap_are_not_counted(tmp_path):
    web = Web({FEED_A: (200, rss(A1)), FEED_B: (200, atom(B1))})
    clock = Clock(T0)
    mon = monitor(tmp_path, web, clock)
    run(mon.poll_headlines())
    web.routes[FEED_A] = (502, "")
    for minute in (3, 6, 9):
        clock.now = T0 + minute * M
        run(mon.poll_headlines())                                            # feed B keeps headlines available
    web.routes[FEED_A] = (200, rss(A3, A1))
    clock.now = T0 + 40 * M                                                  # feed A silent for 40 minutes
    assert run(mon.poll_headlines()) == 1
    assert mon.features("BTC", clock.now)["count_1h"] == 0                  # A3 may be 40 minutes old: not fresh
    assert mon.recent(1)[0]["title"].startswith("Bitcoin exchange hacked") and mon.recent(1)[0]["fresh"] is False
    web.routes[FEED_A] = (200, rss(item("Bitcoin miners sell as hashprice drops", "a-4"), A3, A1))
    clock.now += 3 * M
    assert run(mon.poll_headlines()) == 1
    assert mon.features("BTC", clock.now)["count_1h"] == 1                  # back to normal polling: counted


@pytest.mark.parametrize("rss_poll_s, fresh", [(300, False), (1200, True)], ids=["default-5min", "slow-20min"])
def test_the_unknown_age_gap_is_thirty_minutes_or_two_poll_intervals(tmp_path, rss_poll_s, fresh):
    """An item first seen after a feed was silent longer than max(30 min, 2 x rss_poll_s) is of unknown
    age. With the 5-minute default the gap stays 30 minutes; a 20-minute poll widens it to 40."""
    web = Web({FEED_A: (200, rss(A1)), FEED_B: (200, atom(B1))})
    clock = Clock(T0)
    mon = monitor(tmp_path, web, clock, rss_poll_s=rss_poll_s)
    run(mon.poll_headlines())
    web.routes[FEED_A] = (200, rss(A3, A1))
    clock.now = T0 + 35 * M                                                  # both feeds silent for 35 minutes
    assert run(mon.poll_headlines()) == 1
    assert mon.recent(1)[0]["fresh"] is fresh
    assert mon.features("BTC", clock.now)["count_1h"] == (1 if fresh else 0)


def test_max_items_keeps_the_newest_and_never_re_adds_pruned_items(tmp_path):
    old = [item(f"Old headline {n}", f"old-{n}") for n in range(1, 9)]
    new = [item(f"New headline {n}", f"new-{n}") for n in range(1, 6)]
    web = Web({FEED_A: (200, rss(*old)), FEED_B: (200, atom())})
    clock = Clock(T0)
    mon = monitor(tmp_path, web, clock, max_items=10)                        # the smallest section 4 allows
    assert run(mon.poll_headlines()) == 8
    web.routes[FEED_A] = (200, rss(*new, *old))
    clock.now += M
    assert run(mon.poll_headlines()) == 5
    assert [r["title"] for r in mon.recent(20)] == [f"New headline {n}" for n in range(1, 6)] + \
        [f"Old headline {n}" for n in range(1, 6)]                         # newest first; a tie keeps feed order
    clock.now += M
    assert run(mon.poll_headlines()) == 0                                    # the pruned three are not "new" again
    assert len(mon.recent(20)) == 10
    db = sqlite3.connect(tmp_path / "perps-intel.sqlite")
    assert db.execute("SELECT COUNT(*) FROM news_items").fetchone()[0] == 10
    db.close()


def test_recent_filters_and_limits(tmp_path):
    web = Web({FEED_A: (200, rss(A1, A2)), FEED_B: (200, atom(B1))})
    clock = Clock(T0)
    mon = monitor(tmp_path, web, clock)
    run(mon.poll_headlines())
    web.routes[FEED_A] = (200, rss(A3, A1, A2))
    clock.now += 3 * M
    run(mon.poll_headlines())
    assert [r["title"] for r in mon.recent(1)] == ["Bitcoin exchange hacked, $200M in BTC stolen"]
    assert [r["first_seen"] for r in mon.recent()] == [T0 + 3 * M, T0, T0, T0]
    assert len(mon.recent(since=T0 + 1)) == 1 and len(mon.recent(n=50, since=T0)) == 4
    assert mon.recent(0) == [] and mon.recent(-3) == []
    assert mon.recent(1)[0]["fresh"] is True


def test_feed_text_is_sanitised(tmp_path):
    nasty = ("Bitcoin\u0085 surges\u202e \u200bpast\tresistance &lt;script&gt;alert(1)&lt;/script&gt; "
             + "very long " * 40)
    feed = rss(item(nasty, "n-1", "javascript:alert(1)"), item("ETH holds", "n-2", "https://ok.example.test/a b"))
    web = Web({FEED_A: (200, feed), FEED_B: (200, atom())})
    mon = monitor(tmp_path, web, Clock(T0))
    run(mon.poll_headlines())
    first, second = sorted(mon.recent(5), key=lambda r: r["title"])
    title = first["title"]
    assert title.startswith("Bitcoin surges past resistance alert(1) very long")
    assert len(title) <= 200 and title.endswith("…")
    assert not any(ch in title for ch in "\u0085\u202e\u200b\t<>")
    assert first["link"] is None and second["link"] is None                 # only plain http(s) links are kept

    assert _clean_text("a\x00b\x07c\u2028d  \n e", 50) == "abc d e"
    assert _clean_text("x" * 300, 200) == "x" * 199 + "…"
    assert _clean_text(None, 10) == "" and _clean_text(["list"], 10) == "" and _clean_text(True, 10) == ""
    assert _clean_text("\ud800lone surrogate", 50) == "lone surrogate"
    assert _clean_text(3.5, 10) == "3.5"


def test_status_rows(tmp_path):
    web = Web({CAL_URL: (200, json.dumps(WEEK)), FEED_A: (200, rss(A1)), FEED_B: (403, "forbidden")})
    clock = Clock(T0)
    mon = monitor(tmp_path, web, clock)
    assert [(s.source, s.kind, s.ok, s.last_ts) for s in mon.status()] == \
        [("forexfactory", "calendar", False, None), ("rss", "headlines", False, None)]
    run(mon.poll_calendar())
    run(mon.poll_headlines())
    cal, news = mon.status()
    assert (cal.ok, cal.last_ts) == (True, T0)
    assert (news.ok, news.last_ts) == (True, T0) and news.detail == "1 of 2 feeds ok; news-b.example.test: HTTP 403"
    clock.now = T0 + D + 1
    cal, news = mon.status()
    assert not cal.ok and "no fresh data" in cal.detail and not news.ok


# --- the file ----------------------------------------------------------------------------------

def test_a_read_only_monitor_reads_the_file_but_never_polls_or_writes(tmp_path):
    path = tmp_path / "perps-intel.sqlite"
    web = Web({CAL_URL: (200, json.dumps(WEEK)), FEED_A: (200, rss(A1)), FEED_B: (200, atom(B1))})
    clock = Clock(T0)
    mon = monitor(tmp_path, web, clock)
    run(mon.poll_calendar())
    run(mon.poll_headlines())
    mon.close()
    raw = sqlite3.connect(path)
    raw.execute("PRAGMA journal_mode = DELETE")                              # a plain file: no WAL left behind
    raw.close()
    before = path.read_bytes()

    reader = NewsMonitor(ncfg(), None, path, clock=clock)                    # http=None: the desk, `perps status`
    assert [e["title"] for e in reader.upcoming(T0)] == [PCE_TITLE, UOM_TITLE]
    assert [r["title"] for r in reader.recent()] == ["Bitcoin ETF inflows surge as BTC tops $100,000",
                                                     "Ether & Bitcoin slide after hot CPI print"]
    assert reader.features("BTC", T0) == {"count_1h": 0, "sentiment_1h": None, "security_alert": False, "top": None}
    assert [(s.kind, s.ok, s.last_ts) for s in reader.status()] == [("calendar", True, T0), ("headlines", True, T0)]
    assert run(reader.poll_calendar()) == 0 and run(reader.poll_headlines()) == 0
    run(reader.run())                                                        # returns at once: nothing to poll
    reader.close()
    assert path.read_bytes() == before
    raw = sqlite3.connect(path)
    assert raw.execute("PRAGMA journal_mode").fetchone()[0] == "delete"      # no writing pragma ran
    raw.close()
    assert len(web.requests) == 3

    missing = tmp_path / "nowhere" / "perps-intel.sqlite"
    ghost = NewsMonitor(ncfg(), None, missing, clock=clock)
    assert ghost.upcoming(T0) is None and ghost.features("BTC", T0) == {} and ghost.recent() == []
    assert [s.detail for s in ghost.status()] == ["not fetched yet", "not fetched yet"]
    assert not missing.exists() and not missing.parent.exists()              # never created


def test_a_read_only_monitor_picks_up_the_file_once_a_writer_makes_it(tmp_path):
    path = tmp_path / "perps-intel.sqlite"
    clock = Clock(T0)
    reader = NewsMonitor(ncfg(), None, path, clock=clock)                    # the desk may start first
    assert reader.upcoming(T0) is None and not path.exists()
    writer = monitor(tmp_path, Web({CAL_URL: (200, json.dumps(WEEK))}), clock)
    run(writer.poll_calendar())
    assert [e["title"] for e in reader.upcoming(T0)] == [PCE_TITLE, UOM_TITLE]
    assert status(reader)["calendar"].ok
    writer.close()
    reader.close()

    other = tmp_path / "other" / "perps-intel.sqlite"
    late = NewsMonitor(ncfg(), None, other, clock=clock)
    other.parent.mkdir()
    raw = sqlite3.connect(other)
    raw.execute("CREATE TABLE trades (id INTEGER PRIMARY KEY, note TEXT)")
    raw.commit()
    raw.close()
    before = other.read_bytes()
    cal, news = late.status()                                                # never an exception from a read
    assert not cal.ok and "did not make" in cal.detail and "left as it is" in cal.detail
    assert late.upcoming(T0) is None and late.features("BTC", T0) == {} and late.recent() == []
    assert other.read_bytes() == before
    late.close()


def _folder(folder) -> dict:
    """Every name in the folder with each file's bytes: what "left as it is" means."""
    return {p.name: (p.read_bytes() if p.is_file() else "folder") for p in sorted(folder.iterdir())}


def _junk_byte(path):
    path.write_bytes(b"x")                                                   # SQLite would read it as empty


def _short_notes(path):
    path.write_bytes(b"owner notes\n")


def _header_only(path):
    path.write_bytes(b"SQLite format 3\x00" + b"\x00" * 40)


def _foreign_wal_database(path):
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode = WAL")
    db.execute("CREATE TABLE trades (id INTEGER PRIMARY KEY, note TEXT)")
    db.commit()
    db.close()                                                               # a clean close leaves no log


def _marked_database(path):
    db = sqlite3.connect(path)
    db.execute("PRAGMA application_id = 1234")                               # another program's, no tables yet
    db.commit()
    db.close()


def _a_folder(path):
    path.mkdir()


def _lone_log(path):
    path.with_name(path.name + "-wal").write_bytes(b"\x37\x7f\x06\x82" + b"\x00" * 28)


def _empty_file_and_lone_log(path):
    path.write_bytes(b"")
    _lone_log(path)


@pytest.mark.parametrize("make", [_junk_byte, _short_notes, _header_only, _foreign_wal_database, _marked_database,
                                  _a_folder, _lone_log, _empty_file_and_lone_log])
def test_what_this_code_did_not_make_is_refused_without_a_trace(tmp_path, make):
    from ctmc.perps.polymarket import PolymarketWatch

    path = tmp_path / "perps-intel.sqlite"
    make(path)
    before = _folder(tmp_path)
    web = Web()
    pmcfg = dict(copy.deepcopy(PERPS_DEFAULTS["polymarket"]), stale_after_s=PERPS_DEFAULTS["stale_after_s"])
    for opener in (lambda: NewsMonitor(ncfg(), web.client(), path), lambda: NewsMonitor(ncfg(), None, path),
                   lambda: PolymarketWatch(pmcfg, web.client(), path), lambda: PolymarketWatch(pmcfg, None, path)):
        with pytest.raises(StoreError, match="perps-intel.sqlite.*left as it is"):
            opener()
        assert _folder(tmp_path) == before                                   # not one byte, not one sidecar file
    assert web.requests == []


def test_an_empty_file_is_a_new_file(tmp_path):
    path = tmp_path / "perps-intel.sqlite"
    path.write_bytes(b"")                                                    # e.g. touched by a deploy script
    reader = NewsMonitor(ncfg(), None, path, clock=Clock(T0))
    assert reader.upcoming(T0) is None and path.read_bytes() == b""          # a reader waits for a writer
    mon = monitor(tmp_path, Web({CAL_URL: (200, json.dumps(WEEK))}), Clock(T0))
    assert run(mon.poll_calendar()) == 6 and len(reader.upcoming(PCE)) == 2
    mon.close()
    reader.close()


def test_one_connection_per_class_and_every_write_is_one_immediate_transaction(tmp_path, monkeypatch):
    from ctmc.perps.polymarket import PolymarketWatch

    real_connect, opened = sqlite3.connect, []

    def traced(database, *args, **kwargs):
        conn = real_connect(database, *args, **kwargs)
        if str(database) != ":memory:":
            statements: list[str] = []
            conn.set_trace_callback(statements.append)
            opened.append((str(database), kwargs.get("uri", False), statements))
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced)
    path = tmp_path / "perps-intel.sqlite"
    gamma = "https://gamma.example.test/markets"
    row = {"id": "1", "question": "Will Bitcoin reach $150,000 in 2027?", "outcomes": '["Yes", "No"]',
           "outcomePrices": '["0.2", "0.8"]', "volume24hr": 1000.0, "endDate": "2027-12-31T00:00:00Z"}
    web = Web({CAL_URL: (200, json.dumps(WEEK)), FEED_A: (200, rss(A1, A2)), FEED_B: (200, atom(B1)),
               gamma: (200, json.dumps([row]))})
    clock = Clock(T0)
    pmcfg = dict(copy.deepcopy(PERPS_DEFAULTS["polymarket"]), url=gamma)
    mon = monitor(tmp_path, web, clock)
    pm = PolymarketWatch(pmcfg, web.client(), path, clock=clock)
    desk, desk_pm = NewsMonitor(ncfg(), None, path, clock=clock), PolymarketWatch(pmcfg, None, path, clock=clock)
    at_start = len(opened)
    for _ in range(3):
        assert run(mon.poll_calendar()) == 6 and run(pm.poll()) == 1
        run(mon.poll_headlines())
        for one in (mon, desk):
            assert one.upcoming(PCE) and one.recent() and one.features("BTC", clock.now) and one.status()
        for one in (pm, desk_pm):
            assert one.features(clock.now)["btc"] and one.top(clock.now) and one.status()
        clock.now += 5 * M
    web.routes[CAL_URL] = (500, "down")                                      # a failed poll saves its status too
    run(mon.poll_calendar())
    assert len(opened) == at_start                                           # nothing opened after start-up

    writers = [statements for _, _, statements in opened if "PRAGMA busy_timeout = 250" in statements]
    assert len(writers) == 2                                                 # one connection per class
    for statements in writers:
        in_tx, transactions = False, 0
        for sql in statements:
            word = sql.split(None, 1)[0].upper()
            if word == "BEGIN":
                assert sql.strip().upper() == "BEGIN IMMEDIATE" and not in_tx
                in_tx, transactions = True, transactions + 1
            elif word in ("COMMIT", "ROLLBACK"):
                assert in_tx
                in_tx = False
            elif word in ("INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP") or \
                    (word == "PRAGMA" and "user_version" in sql and "=" in sql):
                assert in_tx, sql                                            # never a write outside one
        assert not in_tx and transactions >= 4
    others = [(database, uri, statements) for database, uri, statements in opened
              if not any("busy_timeout" in sql for sql in statements)]
    assert len(others) >= 2                                                  # the desk's two, plus any probes
    for database, uri, statements in others:
        assert uri is True and "mode=ro" in database                         # read-only by URI
        for sql in statements:
            if sql.lstrip().startswith("--"):                                # SQLite's trace of a nested read
                assert sql.lstrip()[2:].strip().upper().startswith(("PRAGMA TABLE_INFO", "SELECT")), sql
                continue
            word = sql.split(None, 1)[0].upper()
            assert word == "SELECT" or (word == "PRAGMA" and "=" not in sql), sql   # no writing pragma
    for one in (mon, pm, desk, desk_pm):
        one.close()


def test_a_busy_file_is_reported_and_the_next_poll_recovers(tmp_path):
    path = tmp_path / "perps-intel.sqlite"
    clock = Clock(utc(2026, 12, 18, 0))
    mon = monitor(tmp_path, Web({CAL_URL: (200, json.dumps(WEEK))}), clock)
    other = sqlite3.connect(path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")                                         # another writer holds the lock
    started = time.monotonic()
    assert run(mon.poll_calendar()) == 0
    assert 0.2 <= time.monotonic() - started < 3                             # busy_timeout is 250 ms, not forever
    st = status(mon)["calendar"]
    assert not st.ok and "busy" in st.detail and st.last_ts is None
    assert mon.upcoming(clock.now) is None
    other.execute("ROLLBACK")
    other.close()
    clock.now += 60
    assert run(mon.poll_calendar()) == 6 and status(mon)["calendar"].ok
    mon.close()


def test_a_busy_file_costs_one_wait_per_poll_not_two(tmp_path, monkeypatch):
    real_connect, traces = sqlite3.connect, []

    def traced(database, *args, **kwargs):
        conn = real_connect(database, *args, **kwargs)
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        traces.append(statements)
        return conn

    path = tmp_path / "perps-intel.sqlite"
    web = Web({CAL_URL: (200, json.dumps(WEEK)), FEED_A: (200, rss(A1)), FEED_B: (200, atom(B1))})
    monkeypatch.setattr(sqlite3, "connect", traced)
    mon = monitor(tmp_path, web, Clock(T0))
    monkeypatch.setattr(sqlite3, "connect", real_connect)
    (writer,) = [statements for statements in traces if "PRAGMA busy_timeout = 250" in statements]
    other = sqlite3.connect(path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")                                         # another writer holds the lock
    start = len(writer)
    assert run(mon.poll_calendar()) == 0 and run(mon.poll_headlines()) == 0
    assert writer[start:].count("BEGIN IMMEDIATE") == 2                      # the failure is not saved on top
    assert "busy" in status(mon)["calendar"].detail and "busy" in status(mon)["headlines"].detail
    other.execute("ROLLBACK")
    other.close()
    mon.close()


def test_no_write_lock_is_held_while_a_request_is_in_flight(tmp_path):
    path = tmp_path / "perps-intel.sqlite"
    checked = []

    def answer(body):
        def handler(request):
            probe = sqlite3.connect(path, timeout=0, isolation_level=None)
            try:
                probe.execute("BEGIN IMMEDIATE")                             # fails at once if a write is open
                probe.execute("ROLLBACK")
            finally:
                probe.close()
            checked.append(str(request.url))
            return httpx.Response(200, content=body.encode("utf-8"))
        return handler

    web = Web({CAL_URL: answer(json.dumps(WEEK)), FEED_A: answer(rss(A1)), FEED_B: answer(atom(B1))})
    clock = Clock(T0)
    mon = monitor(tmp_path, web, clock)
    run(mon.poll_calendar())
    run(mon.poll_headlines())
    clock.now += 3 * M
    web.routes[FEED_A] = answer(rss(A2, A1))
    assert run(mon.poll_headlines()) == 1
    assert checked == [CAL_URL, FEED_A, FEED_B, FEED_A, FEED_B]
    mon.close()


# --- the loop ----------------------------------------------------------------------------------

def test_run_survives_a_crashing_poll_and_keeps_its_intervals(tmp_path):
    web = Web({CAL_URL: (200, json.dumps(WEEK)), FEED_A: (200, rss(A1)), FEED_B: (200, atom(B1))})
    clock = Clock(T0)
    slept, seen = [], {}

    class Stop(BaseException):
        pass

    async def sleep(seconds):
        slept.append(seconds)
        if len(slept) == 1:
            seen["calendar"] = status(mon)["calendar"]
        clock.now += seconds
        if len(slept) == 6:
            raise Stop

    mon = NewsMonitor(ncfg(), web.client(), tmp_path / "perps-intel.sqlite", clock=clock, sleep=sleep)
    real_calendar, calendar_calls = mon.poll_calendar, []

    async def calendar():
        calendar_calls.append(clock.now)
        if len(calendar_calls) == 1:
            raise RuntimeError("calendar parser bug")
        return await real_calendar()

    mon.poll_calendar = calendar
    with pytest.raises(Stop):
        run(mon.run())
    crashed = seen["calendar"]
    assert not crashed.ok and "RuntimeError" in crashed.detail and "calendar parser bug" in crashed.detail
    assert calendar_calls == [T0, T0 + 60]                                   # retried a minute later, then every 6 h
    assert slept == [60, 240, 300, 300, 300, 300]
    assert [str(r.url) for r in web.requests].count(FEED_A) == 5            # headlines kept their 5-minute pace
    assert status(mon)["calendar"].ok and mon.upcoming(clock.now) is not None


def test_run_waits_out_a_retry_after_then_backs_off_on_errors(tmp_path):
    calls = []

    def calendar(request):
        calls.append(clock.now)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "1800"}, text="later")
        if len(calls) == 2:
            return httpx.Response(500, text="down")
        return httpx.Response(200, content=json.dumps(WEEK).encode("utf-8"))

    web = Web({CAL_URL: calendar, FEED_A: (200, rss(A1)), FEED_B: (200, atom(B1))})
    clock = Clock(T0)
    slept = []

    class Stop(BaseException):
        pass

    async def sleep(seconds):
        slept.append(seconds)
        clock.now += seconds
        if clock.now > T0 + 3 * H:
            raise Stop

    mon = NewsMonitor(ncfg(), web.client(), tmp_path / "perps-intel.sqlite", clock=clock, sleep=sleep)
    with pytest.raises(Stop):
        run(mon.run())
    assert calls == [T0, T0 + 1800, T0 + 1800 + 120]                        # the wait, then 60 s doubling
    assert status(mon)["calendar"].ok
    assert all(0 < s <= 300 for s in slept)                                  # headlines kept polling meanwhile


def test_run_stops_when_cancelled(tmp_path):
    web = Web({CAL_URL: (200, json.dumps(WEEK)), FEED_A: (200, rss(A1)), FEED_B: (200, atom(B1))})
    clock = Clock(T0)
    ticks = []

    async def sleep(seconds):
        ticks.append(seconds)
        clock.now += seconds
        await asyncio.sleep(0)

    mon = NewsMonitor(ncfg(), web.client(), tmp_path / "perps-intel.sqlite", clock=clock, sleep=sleep)

    async def go():
        task = asyncio.create_task(mon.run())
        while len(ticks) < 3:
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return task

    assert run(go()).cancelled()
    assert len(ticks) >= 3 and status(mon)["headlines"].ok


def test_a_restarted_writer_waits_out_the_interval_of_a_good_poll(tmp_path):
    asked = []

    def calendar(request):
        asked.append(clock.now)
        return httpx.Response(200, content=json.dumps(WEEK).encode("utf-8"))

    web = Web({CAL_URL: calendar, FEED_A: (200, rss(A1)), FEED_B: (200, atom(B1))})
    clock = Clock(T0)
    first = monitor(tmp_path, web, clock)
    run(first.poll_calendar())
    run(first.poll_headlines())
    first.close()
    stop_at = [T0 + 7 * H]

    class Stop(BaseException):
        pass

    async def sleep(seconds):
        clock.now += seconds
        if clock.now >= stop_at[0]:
            raise Stop

    clock.now = T0 + H                                                       # the engine restarts an hour later
    web.requests.clear()
    again = NewsMonitor(ncfg(), web.client(), tmp_path / "perps-intel.sqlite", clock=clock, sleep=sleep)
    assert status(again)["calendar"].ok and again.upcoming(clock.now) is not None   # what it stored still counts
    with pytest.raises(Stop):
        run(again.run())
    assert asked == [T0, T0 + 6 * H]                                         # Forex Factory is not asked again early
    assert web.urls()[0] == FEED_A                                           # the headlines were due long ago

    web.routes[CAL_URL] = (500, "down")
    run(again.poll_calendar())                                               # the last poll failed ...
    again.close()
    web.routes[CAL_URL] = calendar
    asked.clear()
    clock.now += M
    stop_at[0] = clock.now + 1
    restarted = NewsMonitor(ncfg(), web.client(), tmp_path / "perps-intel.sqlite", clock=clock, sleep=sleep)
    with pytest.raises(Stop):
        run(restarted.run())
    assert asked == [stop_at[0] - 1]                                         # ... so a restart asks at once
    restarted.close()


def test_a_restart_keeps_the_wait_a_source_asked_for(tmp_path):
    """A 429's Retry-After (or a region block) outlives a restart: a restart loop must not ask again early."""
    asked = []

    def slow_down(request):
        asked.append(str(request.url))
        return httpx.Response(429, headers={"Retry-After": "1800"}, text="later")

    web = Web({CAL_URL: slow_down, FEED_A: (200, rss(A1)), FEED_B: slow_down})
    clock = Clock(T0)
    first = monitor(tmp_path, web, clock)
    assert run(first.poll_calendar()) == 0 and run(first.poll_headlines()) == 1
    first.close()
    assert asked == [CAL_URL, FEED_B]

    stop_at = [T0 + 25 * M]

    class Stop(BaseException):
        pass

    async def sleep(seconds):
        clock.now += seconds
        if clock.now >= stop_at[0]:
            raise Stop

    clock.now = T0 + 2 * M                                                   # the engine restarts two minutes later
    web.requests.clear()
    again = NewsMonitor(ncfg(), web.client(), tmp_path / "perps-intel.sqlite", clock=clock, sleep=sleep)
    assert "asked to slow down" in status(again)["calendar"].detail          # the stored reason is still shown
    with pytest.raises(Stop):
        run(again.run())
    assert CAL_URL not in web.urls() and FEED_B not in web.urls()            # both still inside their 30 minutes
    assert web.urls().count(FEED_A) >= 4                                     # the healthy feed kept its pace
    web.routes[CAL_URL] = (200, json.dumps(WEEK))
    web.routes[FEED_B] = (200, atom(B1))
    web.requests.clear()
    stop_at[0] = T0 + 40 * M
    with pytest.raises(Stop):
        run(again.run())
    assert web.urls().count(CAL_URL) == 1 and FEED_B in web.urls()           # asked once the wait was over
    assert status(again)["calendar"].ok and status(again)["headlines"].ok
    again.close()

    blocked = Web({CAL_URL: (451, "Unavailable For Legal Reasons"), FEED_A: (200, rss(A1)), FEED_B: (200, atom(B1))})
    clock.now = T0
    one = monitor(tmp_path / "blocked", blocked, clock)
    run(one.poll_calendar())
    one.close()
    clock.now = T0 + 10 * M
    blocked.requests.clear()
    two = monitor(tmp_path / "blocked", blocked, clock)
    assert run(two.poll_calendar()) == 0 and blocked.urls() == []           # a region block lasts an hour
    clock.now = T0 + H
    run(two.poll_calendar())
    assert blocked.urls() == [CAL_URL]
    two.close()


def test_a_garbled_or_far_off_saved_wait_never_stalls_polling(tmp_path):
    """Saved waits are read like any stored data: junk counts as no wait, and a time further ahead than any
    answer can ask (a clock that went back) is cut to the longest wait, an hour."""
    web = Web({CAL_URL: (200, json.dumps(WEEK)), FEED_A: (200, rss(A1)), FEED_B: (200, atom(B1))})
    clock = Clock(T0)
    first = monitor(tmp_path, web, clock)
    assert run(first.poll_calendar()) > 0
    first.close()
    path = tmp_path / "perps-intel.sqlite"
    raw = sqlite3.connect(path, isolation_level=None)
    raw.execute("INSERT OR REPLACE INTO news_meta (key, value) VALUES ('waits', ?)",
                (f'{{"{CAL_URL}": {T0 + 100 * H}, "{FEED_A}": "later", "{FEED_B}": NaN, '
                 f'"https://gone.example/feed": {T0 + H}}}',))
    raw.close()
    clock.now = T0 + 5 * M
    web.requests.clear()
    again = monitor(tmp_path, web, clock)
    assert run(again.poll_headlines()) == 2 and sorted(web.urls()) == sorted([FEED_A, FEED_B])
    web.requests.clear()
    assert run(again.poll_calendar()) == 0 and web.urls() == []
    clock.now = T0 + 5 * M + H - 1
    assert run(again.poll_calendar()) == 0 and web.urls() == []
    clock.now = T0 + 5 * M + H
    assert run(again.poll_calendar()) > 0 and web.urls() == [CAL_URL]
    again.close()

    for junk in ("not json", "[1, 2]", '{"x": 1', "null"):
        raw = sqlite3.connect(path, isolation_level=None)
        raw.execute("INSERT OR REPLACE INTO news_meta (key, value) VALUES ('waits', ?)", (junk,))
        raw.close()
        web.requests.clear()
        third = monitor(tmp_path, web, clock)
        assert run(third.poll_calendar()) > 0 and web.urls() == [CAL_URL], junk
        third.close()


def test_a_stored_number_too_big_for_a_float_reads_as_unknown(tmp_path):
    """JSON allows integers of hundreds of digits. A garbled status, feed list or wait list holding one
    reads as unknown (upcoming() None, status not ok), never as an OverflowError, and a writer still starts."""
    path = tmp_path / "perps-intel.sqlite"
    clock = Clock(utc(2026, 12, 18, 0))
    web = Web({CAL_URL: (200, json.dumps(WEEK)), FEED_A: (200, rss(A1)), FEED_B: (200, atom(B1))})
    mon = monitor(tmp_path, web, clock)
    run(mon.poll_calendar())
    run(mon.poll_headlines())
    mon.close()
    huge = "1" + "0" * 400
    raw = sqlite3.connect(path, isolation_level=None)
    raw.execute("UPDATE news_meta SET value = ? WHERE key = 'calendar'",
                (f'{{"last_ok": {huge}, "error": "", "summary": "", "attempted": true}}',))
    raw.execute("INSERT OR REPLACE INTO news_meta (key, value) VALUES ('feeds', ?)", (f'{{"{FEED_A}": {huge}}}',))
    raw.execute("INSERT OR REPLACE INTO news_meta (key, value) VALUES ('waits', ?)", (f'{{"{CAL_URL}": {huge}}}',))
    raw.close()
    reader = NewsMonitor(ncfg(), None, path, clock=clock)
    assert reader.upcoming(PCE) is None
    assert status(reader)["calendar"].ok is False and "could not be read" in status(reader)["calendar"].detail
    reader.close()
    web.requests.clear()
    writer = monitor(tmp_path, web, clock)
    assert status(writer)["calendar"].ok is False
    assert run(writer.poll_calendar()) > 0 and web.urls() == [CAL_URL]       # no wait read from the junk
    assert status(writer)["calendar"].ok and len(writer.upcoming(PCE)) == 2
    writer.close()
