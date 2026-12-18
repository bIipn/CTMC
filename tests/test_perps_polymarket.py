"""PolymarketWatch (ctmc/perps/polymarket.py, docs/PERPS_SPEC.md 6.15): prediction-market odds, observation only.

Gamma API answers are served by httpx.MockTransport from recorded-shape rows written below
(`outcomes` and `outcomePrices` arrive as JSON-encoded strings, as the live API sends them).
Every file lives under tmp_path; clocks and sleeps are injected; there is no network.
Revision 2.1: rows carry volume_24h and end_ts, markets ending within a day leave the coin groups,
snapshots are kept 7 days, and staleness is judged on the watch's own clock.
"""
from __future__ import annotations

import asyncio
import copy
import json
import sqlite3
from datetime import datetime, timezone

import httpx
import pytest

from ctmc.perps.config import PERPS_DEFAULTS
from ctmc.perps.events import EventCalendar
from ctmc.perps.models import FeedStatus, StoreError
from ctmc.perps.news import NewsMonitor
from ctmc.perps.polymarket import PolymarketWatch, match_groups, parse_markets

PM_URL = "https://gamma.example.test/markets"
M, H, D = 60, 3600, 86400
GROUPS = PERPS_DEFAULTS["polymarket"]["groups"]


def utc(y, mo, d, h=0, mi=0, s=0) -> float:
    return datetime(y, mo, d, h, mi, s, tzinfo=timezone.utc).timestamp()


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


T0 = utc(2026, 12, 18, 12, 0)
DEC31 = utc(2026, 12, 31, 12)


def run(coro):
    return asyncio.run(coro)


class Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Gamma:
    """The markets endpoint: answers with self.rows (or self.answer), records every request."""

    def __init__(self, rows=None) -> None:
        self.rows = list(rows or [])
        self.answer = None
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if str(request.url.copy_with(query=None)) != PM_URL:
            return httpx.Response(404, text="no such page")
        if callable(self.answer):
            return self.answer(request)
        if self.answer is not None:
            status, headers, body = self.answer
            return httpx.Response(status, headers=headers, content=body)
        return httpx.Response(200, content=json.dumps(self.rows).encode("utf-8"))

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


def pmcfg(**over) -> dict:
    cfg = copy.deepcopy(PERPS_DEFAULTS["polymarket"])
    cfg.update(url=PM_URL, stale_after_s=dict(PERPS_DEFAULTS["stale_after_s"]))
    cfg.update(over)
    return cfg


def watch(tmp_path, gamma: Gamma, clock: Clock, **over) -> PolymarketWatch:
    return PolymarketWatch(pmcfg(**over), gamma.client(), tmp_path / "perps-intel.sqlite", clock=clock)


def market(mid, question, price, vol, end="2026-12-31T12:00:00Z", **extra) -> dict:
    """One market row in the gamma API's shape (trimmed to the fields we read plus a few others)."""
    row = {"id": str(mid), "question": question, "slug": f"market-{mid}",
           "outcomes": json.dumps(["Yes", "No"]),
           "outcomePrices": json.dumps([str(price), str(round(1 - price, 4))]),
           "volume24hr": vol, "volume": str(vol * 30), "liquidity": "25000.5",
           "endDate": end, "active": True, "closed": False}
    row.update(extra)
    return row


ROWS = [
    market(101, "Will Bitcoin reach $150,000 by December 31, 2026?", 0.12, 900_000.0),
    market(102, "Bitcoin above $100,000 on December 19?", 0.64, 1_500_000.0),
    market(201, "Will Ethereum reach $5,000 in December?", 0.08, 400_000.0),
    market(202, "ETH above $4,000 on December 31?", 0.35, 600_000.0),
    market(301, "Will Solana reach $300 in 2026?", 0.04, 200_000.0),
    market(302, "Will SOL hit $250 in December?", 0.10, 250_000.0),
    market(401, "Fed decreases interest rates by 25 bps after January 2027 meeting?", 0.62, 2_000_000.0,
           "2027-01-27T00:00:00Z"),
    market(402, "No change in Fed interest rates after January 2027 meeting?", 0.35, 1_800_000.0,
           "2027-01-27T00:00:00Z"),
    market(501, "US recession in 2027?", 0.22, 300_000.0),
    market(601, "Will the method actor win the award?", 0.50, 5_000_000.0),
    market(602, "Solution found for the puzzle in 2026?", 0.10, 4_000_000.0),
    market(603, "Will Beth win the cooking show?", 0.30, 3_000_000.0),
]


def test_poll_asks_for_active_markets_and_reads_json_encoded_fields(tmp_path):
    gamma = Gamma(ROWS)
    clock = Clock(T0)
    pm = watch(tmp_path, gamma, clock)
    assert run(pm.poll()) == 9
    (request,) = gamma.requests
    assert request.method == "GET" and str(request.url.copy_with(query=None)) == PM_URL
    assert dict(request.url.params) == {"active": "true", "closed": "false", "order": "volume24hr",
                                        "ascending": "false", "limit": "100"}   # gamma's cap per answer
    got = pm.features(T0)
    assert list(got) == ["fed", "btc", "eth", "sol", "macro", "fed_cut_next", "fed_cut_d24h"]
    assert got["btc"] == [{"question": "Bitcoin above $100,000 on December 19?", "price": 0.64, "d1h": None,
                           "d24h": None, "volume_24h": 1_500_000.0, "end_ts": DEC31},
                          {"question": "Will Bitcoin reach $150,000 by December 31, 2026?", "price": 0.12,
                           "d1h": None, "d24h": None, "volume_24h": 900_000.0, "end_ts": DEC31}]
    assert [m["question"] for m in got["eth"]] == ["ETH above $4,000 on December 31?",
                                                    "Will Ethereum reach $5,000 in December?"]
    assert [m["price"] for m in got["sol"]] == [0.10, 0.04]
    assert [m["price"] for m in got["fed"]] == [0.62, 0.35]
    assert got["fed"][0]["end_ts"] == utc(2027, 1, 27)
    assert got["macro"][0]["question"] == "US recession in 2027?"
    assert got["fed_cut_next"] == 0.62 and got["fed_cut_d24h"] is None
    json.dumps(got)
    st = pm.status()
    assert st == [FeedStatus("polymarket", "polymarket", True, T0, st[0].detail)] and "9 markets" in st[0].detail


def test_already_decoded_lists_are_accepted():
    row = market(1, "Will Bitcoin hit $1m?", 0.02, 10.0)
    row.update(outcomes=["Yes", "No"], outcomePrices=[0.02, 0.98], volume24hr="10.5")
    (m,), skipped = parse_markets(json.dumps([row]).encode())
    assert skipped == 0 and m["price"] == 0.02 and m["vol24"] == 10.5 and m["id"] == "1"
    assert m["end_ts"] == DEC31


@pytest.mark.parametrize("end, ts", [
    ("2026-12-31T12:00:00Z", DEC31),
    ("2026-12-31T12:00:00.000Z", DEC31),
    ("2026-12-31T14:00:00+02:00", DEC31),
    ("2026-12-31", utc(2026, 12, 31)),
    ("2026-12-31T12:00:00", None),                                           # no offset: unknown, not guessed
    ("soon", None),
    ("2026-02-30T12:00:00Z", None),
    ("1901-01-01T00:00:00Z", None),
    (1798718400, None),
    (None, None),
])
def test_end_dates_are_read_strictly(end, ts):
    (m,), skipped = parse_markets(json.dumps([market(1, "Will Bitcoin hit $1m?", 0.02, 10.0, end=end)]).encode())
    assert skipped == 0 and m["end_ts"] == ts


def test_bad_market_rows_are_skipped(tmp_path):
    bad = [
        "not a market",
        ["also", "not"],
        market(1, "Will Bitcoin hit $1m?", 0.5, 10.0, outcomePrices="not json"),
        market(2, "Will Bitcoin hit $2m?", 0.5, 10.0, outcomePrices='["1.5", "-0.5"]'),
        market(3, "Will Bitcoin hit $3m?", 0.5, 10.0, outcomePrices='["NaN", "0.5"]'),
        market(4, "Will Bitcoin hit $4m?", 0.5, 10.0, outcomePrices="[NaN, 0.5]"),
        market(5, "Will Bitcoin hit $5m?", 0.5, 10.0, outcomePrices="[true, false]"),
        market(6, "Will Bitcoin hit $6m?", 0.5, 10.0, outcomes='["Yes"]'),
        market(7, "Will Bitcoin hit $7m?", 0.5, 10.0, outcomes='"Yes, No"'),
        market(8, "Will Bitcoin hit $8m?", 0.5, 10.0, outcomePrices="[]", outcomes="[]"),
        market(9, "", 0.5, 10.0),
        market(10, "\x00\x01\u202e", 0.5, 10.0),
        dict(market(11, "Will Bitcoin hit $11m?", 0.5, 10.0), question=None),
        dict(market(12, "Will Bitcoin hit $12m?", 0.5, 10.0), volume24hr=-5),
        dict(market(13, "Will Bitcoin hit $13m?", 0.5, 10.0), volume24hr="lots"),
        dict(market(14, "Will Bitcoin hit $14m?", 0.5, 10.0), volume24hr=float("inf")),
        {k: v for k, v in market(15, "Will Bitcoin hit $15m?", 0.5, 10.0).items() if k not in ("id", "slug")},
        dict(market(16, "Will Bitcoin hit $16m?", 0.5, 10.0), closed=True),
        dict(market(17, "Will Bitcoin hit $17m?", 0.5, 10.0), id=True),
        dict(market(18, "Will Bitcoin hit $18m?", 0.5, 10.0), slug=None, id=""),
    ]
    good = [market(102, "Bitcoin above $100,000 on December 19?", 0.64, 1_500_000.0),
            {k: v for k, v in market(103, "Bitcoin dips below $90,000 this week?", 0.2, 5.0).items()
             if k not in ("volume24hr", "endDate")},
            dict(market(104, "Will BTC close the year green?", 0.55, 7.0), id=None)]
    repeated = [market(102, "Bitcoin above $100,000 on December 19? (the same id again)", 0.99, 9e9)]
    rows = bad + good + repeated
    markets, skipped = parse_markets(json.dumps(rows).encode())
    assert [m["question"] for m in markets] == ["Bitcoin above $100,000 on December 19?",
                                                "Bitcoin dips below $90,000 this week?",
                                                "Will BTC close the year green?"]
    assert skipped == len(bad) + 1                                           # the first of a repeated id wins
    assert markets[0]["price"] == 0.64 and markets[0]["vol24"] == 1_500_000.0
    assert markets[1]["vol24"] is None and markets[1]["end_ts"] is None     # unknown stays unknown
    assert markets[2]["id"] == "slug:market-104"                             # no id: the slug names it

    gamma = Gamma(rows)
    pm = watch(tmp_path, gamma, Clock(T0))
    assert run(pm.poll()) == 3
    st = pm.status()[0]
    assert st.ok and "3 markets" in st.detail and f"{len(bad) + 1} rows skipped" in st.detail
    btc = pm.features(T0)["btc"]
    assert [m["question"] for m in btc] == ["Bitcoin above $100,000 on December 19?",
                                            "Will BTC close the year green?",
                                            "Bitcoin dips below $90,000 this week?"]   # unknown volume last
    assert btc[2]["volume_24h"] is None and btc[2]["end_ts"] is None


@pytest.mark.parametrize("question, groups", [
    ("Will the method actor win the award?", []),
    ("Solution found for the puzzle in 2026?", []),
    ("Will Beth win the cooking show?", []),
    ("Consol Energy beats earnings?", []),
    ("Will the Federal Reserve chair resign?", []),
    ("ETH above $4,000 on December 31?", ["eth"]),
    ("Will ETH, SOL and BTC all close green?", ["btc", "eth", "sol"]),
    ("Price of ETH?", ["eth"]),
    ("Will SOL hit $250 in December?", ["sol"]),
    ("Will Solana flip Ethereum?", ["eth", "sol"]),
    ("Fed rate cut in March?", ["fed"]),
    ("FOMC: 50 bps cut?", ["fed"]),
    ("Powell out as chair in 2026?", ["fed"]),
    ("Interest-rate decision: hold?", ["fed"]),
    ("Will December CPI be above 3%?", ["macro"]),
    ("Will wBTC depeg?", []),
    ("#Bitcoin to $200k?", ["btc"]),
])
def test_group_keywords_match_whole_words_only(question, groups):
    assert match_groups(question, GROUPS) == groups


def test_keep_per_group_by_24h_volume(tmp_path):
    volumes = [10.0, 70.0, 30.0, 60.0, 50.0, 20.0, 40.0]
    rows = [market(700 + n, f"Will Bitcoin close above ${n + 90},000 on Friday?", 0.1 * (n + 1), v)
            for n, v in enumerate(volumes)]
    rows.append(market(800, "Will Bitcoin and Ethereum both hit a record in 2026?", 0.07, 65.0))
    gamma = Gamma(rows)
    pm = watch(tmp_path, gamma, Clock(T0))
    assert run(pm.poll()) == 5                                               # one market sits in two groups
    btc = pm.features(T0)["btc"]
    assert len(btc) == 5
    assert [m["question"] for m in btc] == ["Will Bitcoin close above $91,000 on Friday?",
                                            "Will Bitcoin and Ethereum both hit a record in 2026?",
                                            "Will Bitcoin close above $93,000 on Friday?",
                                            "Will Bitcoin close above $94,000 on Friday?",
                                            "Will Bitcoin close above $96,000 on Friday?"]
    assert [m["question"] for m in pm.features(T0)["eth"]] == ["Will Bitcoin and Ethereum both hit a record in 2026?"]

    pm2 = watch(tmp_path / "two", Gamma(rows), Clock(T0), keep_per_group=2)
    run(pm2.poll())
    assert len(pm2.features(T0)["btc"]) == 2

    # a market that falls out of the top is gone at the next poll
    gamma.rows = [dict(r, volume24hr=1.0) if r["id"] == "701" else r for r in rows]
    pm.clock.now += 5 * M
    run(pm.poll())
    assert "Will Bitcoin close above $91,000 on Friday?" not in [m["question"] for m in pm.features(pm.clock.now)["btc"]]


def test_a_market_climbing_into_the_top_keeps_its_price_history(tmp_path):
    rows = [market(1, "Bitcoin above $100,000 on December 31?", 0.50, 300.0),
            market(2, "Bitcoin above $110,000 on December 31?", 0.30, 200.0),
            market(3, "Bitcoin above $120,000 on December 31?", 0.10, 100.0)]
    gamma = Gamma(rows)
    clock = Clock(T0)
    pm = watch(tmp_path, gamma, clock, keep_per_group=2)
    assert run(pm.poll()) == 2
    assert [m["price"] for m in pm.features(T0)["btc"]] == [0.50, 0.30]
    gamma.rows = [rows[0], dict(rows[2], volume24hr=900.0, outcomePrices='["0.25", "0.75"]'), rows[1]]
    clock.now = T0 + D
    run(pm.poll())
    btc = pm.features(T0 + D)["btc"]
    assert [m["question"] for m in btc] == ["Bitcoin above $120,000 on December 31?",
                                            "Bitcoin above $100,000 on December 31?"]
    assert btc[0]["d24h"] == pytest.approx(0.15)                             # it sat just below the cut line
    assert pm.top(T0 + D, 1)[0]["question"] == "Bitcoin above $120,000 on December 31?"


def test_markets_ending_within_a_day_leave_the_coin_groups_only(tmp_path):
    rows = [
        market(901, "Bitcoin above $105,000 on December 19?", 0.40, 5_000_000.0, end=iso(T0 + D)),
        market(902, "Bitcoin above $95,000 on December 19?", 0.80, 4_000_000.0, end=iso(T0 + D + 1)),
        market(903, "Will Bitcoin reach $150,000 by December 31, 2026?", 0.12, 900_000.0),
        market(904, "ETH above $4,000 tonight?", 0.30, 3_000_000.0, end=iso(T0 + 6 * H)),
        market(905, "Will SOL close above $200 tonight?", 0.20, 2_000_000.0, end=iso(T0 + 6 * H)),
        market(906, "Fed rate cut announced by tomorrow noon?", 0.10, 1_000_000.0, end=iso(T0 + D)),
        market(907, "Will CPI come in above 3% tomorrow?", 0.55, 800_000.0, end=iso(T0 + D)),
        market(908, "Bitcoin above $90,000 yesterday?", 0.99, 9_000_000.0, end=iso(T0 - D)),
    ]
    clock = Clock(T0)
    pm = watch(tmp_path, Gamma(rows), clock)
    assert run(pm.poll()) == 4
    got = pm.features(T0)
    assert [(m["question"], m["end_ts"]) for m in got["btc"]] == [("Bitcoin above $95,000 on December 19?", T0 + D + 1),
                                                                  ("Will Bitcoin reach $150,000 by December 31, 2026?",
                                                                   DEC31)]
    assert got["eth"] == [] and got["sol"] == []                             # priced off spot: they confirm nothing
    assert [m["question"] for m in got["fed"]] == ["Fed rate cut announced by tomorrow noon?"]   # other groups keep
    assert [m["question"] for m in got["macro"]] == ["Will CPI come in above 3% tomorrow?"]
    assert got["fed_cut_next"] == 0.10
    later = pm.features(T0 + 1)                                              # the same rule at the moment asked about
    assert [m["question"] for m in later["btc"]] == ["Will Bitcoin reach $150,000 by December 31, 2026?"]
    assert len(later["fed"]) == 1
    ended = pm.features(T0 + D)                                              # a market that has ended is not shown
    assert ended["fed"] == [] and ended["macro"] == [] and ended["fed_cut_next"] is None


def test_price_changes_come_from_stored_snapshots(tmp_path):
    gamma = Gamma([market(401, "Fed decreases interest rates by 25 bps after January 2027 meeting?", 0.40, 2e6,
                          "2027-01-27T00:00:00Z")])
    clock = Clock(T0)
    pm = watch(tmp_path, gamma, clock)

    def poll_at(at, price):
        clock.now = at
        gamma.rows[0]["outcomePrices"] = json.dumps([str(price), str(round(1 - price, 4))])
        run(pm.poll())

    def fed(at):
        return pm.features(at)["fed"][0]

    poll_at(T0, 0.40)
    assert fed(T0) == {"question": "Fed decreases interest rates by 25 bps after January 2027 meeting?",
                       "price": 0.40, "d1h": None, "d24h": None, "volume_24h": 2e6, "end_ts": utc(2027, 1, 27)}
    poll_at(T0 + H, 0.45)
    assert fed(T0 + H)["d1h"] == pytest.approx(0.05) and fed(T0 + H)["d24h"] is None
    assert fed(T0 + H - 1)["price"] == 0.40                                 # nothing from the future
    poll_at(T0 + D, 0.70)
    day = fed(T0 + D)
    assert day["price"] == 0.70 and day["d24h"] == pytest.approx(0.30)       # the snapshot at or before now - 24h
    assert day["d1h"] is None                                                # the last one before now - 1h is far older
    assert pm.features(T0 + D)["fed_cut_d24h"] == pytest.approx(0.30)

    # steady polling: d1h is the change since the latest snapshot at or before an hour ago
    for k in range(1, 25):
        poll_at(T0 + D + k * 5 * M, round(0.70 + 0.01 * k, 2))
    now = T0 + D + 120 * M
    assert fed(now)["price"] == pytest.approx(0.94)
    assert fed(now)["d1h"] == pytest.approx(0.94 - 0.82)                     # the snapshot of T0 + D + 60 min
    assert fed(now + 4 * M)["d1h"] == pytest.approx(0.94 - 0.82)             # still that one 4 minutes later
    assert fed(now)["d24h"] == pytest.approx(0.94 - 0.45)                    # T0 + H is the last before now - 24h


def test_fed_cut_next_is_the_soonest_ending_cut_market(tmp_path):
    rows = [
        market(401, "Fed decreases interest rates by 25 bps after January 2027 meeting?", 0.50, 700_000.0,
               "2027-01-27T00:00:00Z"),
        market(402, "No change in Fed interest rates after January 2027 meeting?", 0.45, 800_000.0,
               "2027-01-27T00:00:00Z"),
        market(403, "Fed decreases interest rates by 50+ bps after January 2027 meeting?", 0.03, 100_000.0,
               "2027-01-27T00:00:00Z"),
        market(404, "Fed rate cut in March 2027?", 0.55, 950_000.0, "2027-03-17T00:00:00Z"),
        market(405, "Fed decreases interest rates by 25 bps after December 2026 meeting?", 0.99, 600_000.0,
               "2026-12-16T00:00:00Z"),
        market(406, "Fed increases interest rates by 25+ bps after January 2027 meeting?", 0.02, 50_000.0,
               "2027-01-26T00:00:00Z"),
        market(407, "Powell out as Fed Chair in 2026?", 0.05, 990_000.0, "2026-12-31T00:00:00Z"),
        market(408, "FOMC cuts with no end date?", 0.40, 10.0, end=None),
        market(409, "Fed executive board shake-up by January 2027?", 0.20, 5.0, "2027-01-02T00:00:00Z"),
    ]
    gamma = Gamma(rows)
    clock = Clock(T0)
    pm = watch(tmp_path, gamma, clock, keep_per_group=2)
    run(pm.poll())
    got = pm.features(T0)
    assert [m["question"] for m in got["fed"]] == ["Powell out as Fed Chair in 2026?", "Fed rate cut in March 2027?"]
    assert got["fed_cut_next"] == 0.50                                       # tracked although outside the top two
    assert got["fed_cut_d24h"] is None                                       # "executive" is not a cut

    gamma.rows[0] = dict(rows[0], outcomePrices=json.dumps(["0.62", "0.38"]))
    clock.now = T0 + D
    run(pm.poll())
    got = pm.features(T0 + D)
    assert got["fed_cut_next"] == 0.62 and got["fed_cut_d24h"] == pytest.approx(0.12)

    gamma.rows = [r for r in rows if r["id"] in ("402", "405", "406", "407")]   # no future cut market left
    clock.now += 5 * M
    run(pm.poll())
    got = pm.features(clock.now)
    assert got["fed_cut_next"] is None and got["fed_cut_d24h"] is None

    nofed = watch(tmp_path / "nofed", Gamma(rows), Clock(T0), groups={"btc": ["bitcoin"]})
    run(nofed.poll())
    assert nofed.features(T0) == {"btc": [], "fed_cut_next": None, "fed_cut_d24h": None}


def test_unavailable_or_stale_odds_read_as_empty(tmp_path):
    gamma = Gamma(ROWS)
    gamma.answer = (500, {}, b"upstream down")
    clock = Clock(T0)
    pm = watch(tmp_path, gamma, clock)
    assert pm.features(T0) == {} and pm.top(T0) == []                       # never polled
    assert pm.status() == [FeedStatus("polymarket", "polymarket", False, None, "not fetched yet")]
    assert run(pm.poll()) == 0
    st = pm.status()[0]
    assert not st.ok and st.last_ts is None and "HTTP 500" in st.detail
    assert pm.features(T0) == {}

    gamma.answer = None
    polled = clock.now = T0 + M
    assert run(pm.poll()) == 9
    clock.now = polled + 900                                                 # at the stale limit, on its own clock
    assert pm.features(clock.now) != {} and pm.top(clock.now) != []
    assert pm.features(polled) != {}                                         # an earlier moment is answered too
    clock.now = polled + 901                                                 # older than it, whatever `now` asks
    assert pm.features(clock.now) == {} and pm.top(clock.now) == [] and pm.features(polled) == {}
    st = pm.status()[0]
    assert not st.ok and st.last_ts == polled and "no fresh data" in st.detail
    short = watch(tmp_path, gamma, clock, stale_after_s={"polymarket": 60})  # the limit comes from the section
    clock.now = polled + 60
    assert short.features(clock.now) != {}
    clock.now = polled + 61
    assert short.features(clock.now) == {}
    plain = {k: v for k, v in pmcfg().items() if k != "stale_after_s"}
    fallback = PolymarketWatch(plain, gamma.client(), tmp_path / "perps-intel.sqlite", clock=clock)
    clock.now = polled + 900
    assert fallback.features(clock.now) != {}
    clock.now = polled + 901
    assert fallback.features(clock.now) == {}


@pytest.mark.parametrize("answer, words", [
    ((200, {}, b"<html>oops</html>"), "not valid JSON"),
    ((200, {}, b'{"error": "bad request"}'), "not a list"),
    ((200, {}, b"[]"), "no markets"),
    ((200, {}, json.dumps([{"id": "1"}, 7]).encode()), "0 of 2"),
    ((429, {"Retry-After": "120"}, b""), "HTTP 429"),
])
def test_bad_answers_are_recorded_and_keep_the_last_odds(tmp_path, answer, words):
    gamma = Gamma(ROWS)
    clock = Clock(T0)
    pm = watch(tmp_path, gamma, clock)
    run(pm.poll())
    gamma.answer = answer
    clock.now += 5 * M
    assert run(pm.poll()) == 0
    st = pm.status()[0]
    assert not st.ok and words in st.detail and st.last_ts == T0
    assert pm.features(T0 + 5 * M)["btc"]                                    # the last good odds are still young


def test_timeouts_and_oversized_answers(tmp_path):
    def slow(request):
        raise httpx.ConnectTimeout("slow", request=request)

    gamma = Gamma(ROWS)
    gamma.answer = slow
    clock = Clock(T0)
    pm = watch(tmp_path, gamma, clock)
    assert run(pm.poll()) == 0 and "timed out" in pm.status()[0].detail
    gamma.answer = (200, {}, b"[" + b" " * 9_000_000 + b"]")
    clock.now += M
    assert run(pm.poll()) == 0 and "too large" in pm.status()[0].detail


def test_rate_limit_waits_before_asking_again(tmp_path):
    gamma = Gamma(ROWS)
    gamma.answer = (429, {}, b"slow down")
    clock = Clock(T0)
    pm = watch(tmp_path, gamma, clock)
    run(pm.poll())
    clock.now += 10 * M
    assert run(pm.poll()) == 0 and len(gamma.requests) == 1                 # still inside the 15-minute wait
    gamma.answer = None
    clock.now = T0 + 15 * M
    assert run(pm.poll()) == 9 and len(gamma.requests) == 2


def filler(n: int, start: int = 9000, vol: float = 50_000_000.0) -> list[dict]:
    """n busy markets that match no group, busiest first (a full page of the live list is mostly these)."""
    return [market(start + i, f"Will team {i} win the cup final?", 0.5, vol - i) for i in range(n)]


def paged(pages: dict, seen: list):
    """A gamma answer per page: pages maps the request's offset/after_cursor ("" for the first) to a body."""
    def answer(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        seen.append(params)
        key = params.get("after_cursor", params.get("offset", ""))
        body = pages.get(key)
        if body is None:
            return httpx.Response(404, text="no such page")
        if isinstance(body, tuple):
            status, headers, content = body
            return httpx.Response(status, headers=headers, content=content)
        return httpx.Response(200, content=json.dumps(body).encode("utf-8"))
    return answer


def test_a_full_page_is_followed_by_the_next_one_by_offset(tmp_path):
    """Gamma answers at most 100 rows whatever `limit` asks (live, 2026-12-18), so the 200 busiest markets
    take two answers. A row repeated across the pages keeps the first page's copy."""
    first = filler(98) + [ROWS[1], ROWS[6]]                                  # BTC Dec 19 and the Fed cut market
    second = [dict(ROWS[1], outcomePrices=json.dumps(["0.99", "0.01"]))] + ROWS[2:4] + [ROWS[0]] + filler(3, 9500)
    seen: list = []
    gamma = Gamma()
    gamma.answer = paged({"": first, "100": second}, seen)
    pm = watch(tmp_path, gamma, Clock(T0))
    assert run(pm.poll()) == 5
    base = {"active": "true", "closed": "false", "order": "volume24hr", "ascending": "false", "limit": "100"}
    assert seen == [base, dict(base, offset="100")]
    got = pm.features(T0)
    assert [m["price"] for m in got["btc"]] == [0.64, 0.12]                  # page 1's copy of the repeated row
    assert [m["question"] for m in got["eth"]] == ["ETH above $4,000 on December 31?",
                                                    "Will Ethereum reach $5,000 in December?"]
    assert got["fed_cut_next"] == 0.62
    assert "5 markets kept (106 read); 1 row skipped" in pm.status()[0].detail


def test_keyset_answers_follow_their_cursor(tmp_path):
    """/markets/keyset (the endpoint Polymarket points to) answers {"markets": [...], "next_cursor": ...}."""
    cursor = "eyJpZCI6IjEyMzQ1Iiwidm9sdW1lMjRociI6IjEyMzQ1Ni43OCJ9"
    seen: list = []
    gamma = Gamma()
    gamma.answer = paged({"": {"markets": filler(99) + [ROWS[1]], "next_cursor": cursor},
                          cursor: {"markets": ROWS[2:4], "next_cursor": "bm90IGFza2Vk"}}, seen)
    pm = watch(tmp_path, gamma, Clock(T0))
    assert run(pm.poll()) == 3
    assert [p.get("after_cursor") for p in seen] == [None, cursor] and "offset" not in seen[1]
    assert [m["question"] for m in pm.features(T0)["eth"]] == ["ETH above $4,000 on December 31?",
                                                                "Will Ethereum reach $5,000 in December?"]
    assert "(102 read)" in pm.status()[0].detail and "page 2" not in pm.status()[0].detail
    assert parse_markets(json.dumps({"markets": ROWS, "next_cursor": None}))[1] == 0


@pytest.mark.parametrize("cursor", [None, "", 7, "has spaces in it", "x" * 3000, ["list"]])
def test_no_second_page_without_a_usable_cursor_or_after_a_short_page(tmp_path, cursor):
    seen: list = []
    gamma = Gamma()
    gamma.answer = paged({"": {"markets": filler(98) + ROWS[:2], "next_cursor": cursor}}, seen)
    pm = watch(tmp_path, gamma, Clock(T0))
    assert run(pm.poll()) == 2 and len(seen) == 1
    short = Gamma(filler(60) + ROWS)                                         # a list shorter than a page
    pm2 = watch(tmp_path / "short", short, Clock(T0))
    assert run(pm2.poll()) == 9 and len(short.requests) == 1


@pytest.mark.parametrize("second, words", [
    ((503, {}, b"upstream down"), "page 2 failed: HTTP 503"),
    ((200, {}, b"<html>oops</html>"), "page 2 failed: answer is not valid JSON"),
    ((200, {}, b"[]"), "page 2 failed: answer has no markets"),
])
def test_a_failed_second_page_keeps_the_first(tmp_path, second, words):
    seen: list = []
    gamma = Gamma()
    gamma.answer = paged({"": filler(99) + [ROWS[1]], "100": second}, seen)
    pm = watch(tmp_path, gamma, Clock(T0))
    assert run(pm.poll()) == 1 and len(seen) == 2
    st = pm.status()[0]
    assert st.ok and st.last_ts == T0 and words in st.detail and "(100 read)" in st.detail
    assert [m["price"] for m in pm.features(T0)["btc"]] == [0.64]


def test_a_rate_limited_second_page_keeps_the_first_and_waits(tmp_path):
    seen: list = []
    gamma = Gamma()
    gamma.answer = paged({"": filler(99) + [ROWS[1]], "100": (429, {"Retry-After": "1200"}, b"slow down")}, seen)
    clock = Clock(T0)
    pm = watch(tmp_path, gamma, clock)
    assert run(pm.poll()) == 1 and "page 2 failed: HTTP 429" in pm.status()[0].detail
    clock.now += 15 * M
    assert run(pm.poll()) == 0 and len(seen) == 2                            # Retry-After 1200 s is honoured
    again = watch(tmp_path, gamma, clock)                                    # and survives a restart
    assert run(again.poll()) == 0 and len(seen) == 2
    clock.now = T0 + 20 * M
    assert run(again.poll()) == 1 and len(seen) == 4


def test_top_movers_by_absolute_24h_change(tmp_path):
    rows = [market(1, "Bitcoin above $100,000 on December 31?", 0.50, 100.0),
            market(2, "ETH above $4,000 on December 31?", 0.50, 200.0),
            market(3, "Will Solana reach $300 in 2026?", 0.50, 300.0),
            market(4, "US recession in 2027?", 0.50, 400.0)]
    gamma = Gamma(rows)
    clock = Clock(T0)
    pm = watch(tmp_path, gamma, clock)
    run(pm.poll())
    later = [dict(rows[0], outcomePrices='["0.60", "0.40"]'), dict(rows[1], outcomePrices='["0.25", "0.75"]'),
             dict(rows[2], outcomePrices='["0.75", "0.25"]'), rows[3],
             market(5, "Will Bitcoin reach $150,000 by December 31, 2026?", 0.12, 999.0)]
    gamma.rows = later
    clock.now = T0 + D
    run(pm.poll())
    top = pm.top(T0 + D, 3)
    # the rows of features() plus the group that keeps the market; d1h is unknown (the last snapshot is a day old)
    assert top == [{"question": "Will Solana reach $300 in 2026?", "price": 0.75, "d1h": None,
                    "d24h": pytest.approx(0.25), "volume_24h": 300.0, "end_ts": DEC31, "group": "sol"},
                   {"question": "ETH above $4,000 on December 31?", "price": 0.25, "d1h": None,
                    "d24h": pytest.approx(-0.25), "volume_24h": 200.0, "end_ts": DEC31, "group": "eth"},
                   {"question": "Bitcoin above $100,000 on December 31?", "price": 0.60, "d1h": None,
                    "d24h": pytest.approx(0.10), "volume_24h": 100.0, "end_ts": DEC31, "group": "btc"}]
    assert [row for row in pm.features(T0 + D)["sol"]] == [{k: v for k, v in top[0].items() if k != "group"}]
    everything = pm.top(T0 + D, 10)
    assert [m["question"][:12] for m in everything][3:] == ["US recession", "Will Bitcoin"]
    assert everything[3]["d24h"] == 0 and everything[4]["d24h"] is None    # a new market's change is unknown, last
    assert pm.top(T0 + D) == everything[:4] and pm.top(T0 + D, 0) == []


def test_top_ties_go_to_volume_and_a_market_is_listed_once(tmp_path):
    rows = [market(1, "Bitcoin above $100,000 on December 31?", 0.50, 100.0),
            market(2, "Will Bitcoin and Ethereum both hit a record in 2026?", 0.50, 300.0),   # in two groups
            market(3, "US recession in 2027?", 0.50, 200.0)]
    gamma = Gamma(rows)
    clock = Clock(T0)
    pm = watch(tmp_path, gamma, clock)
    run(pm.poll())
    gamma.rows = [dict(r, outcomePrices='["0.6", "0.4"]') for r in rows]    # every market moved by +0.10
    clock.now = T0 + D
    run(pm.poll())
    top = pm.top(T0 + D)
    assert [(r["question"][:12], r["group"]) for r in top] == [("Will Bitcoin", "btc"), ("US recession", "macro"),
                                                              ("Bitcoin abov", "btc")]   # busiest first; first group
    assert pm.features(T0 + D)["eth"][0]["question"] == rows[1]["question"]  # still in both feature lists
    with pytest.raises(ValueError):
        pm.top(T0 + D, 2.5)


def test_snapshots_older_than_seven_days_are_pruned(tmp_path):
    gamma = Gamma(ROWS[:2])
    clock = Clock(T0)
    pm = watch(tmp_path, gamma, clock)
    for k in range(10):
        clock.now = T0 + k * D
        run(pm.poll())
    db = sqlite3.connect(tmp_path / "perps-intel.sqlite")
    stamps = sorted({row[0] for row in db.execute("SELECT ts FROM pm_snapshots")})
    db.close()
    assert stamps == [T0 + k * D for k in range(2, 10)]
    assert pm.features(clock.now)["btc"][0]["d24h"] == 0.0                   # yesterday's snapshot is still there


def test_questions_are_cleaned_and_length_limited(tmp_path):
    long_q = "Will Bitcoin\u202e reach\x07 $1,000,000\n in " + "a very long time " * 20 + "?"
    pm = watch(tmp_path, Gamma([market(9, long_q, 0.01, 10.0)]), Clock(T0))
    run(pm.poll())
    (one,) = pm.features(T0)["btc"]
    assert one["question"].startswith("Will Bitcoin reach $1,000,000 in a very long time")
    assert len(one["question"]) <= 200 and not any(ch in one["question"] for ch in "\u202e\x07\n")


def test_news_and_polymarket_share_one_versioned_file(tmp_path):
    path = tmp_path / "perps-intel.sqlite"
    clock = Clock(T0)
    cal = json.dumps([{"title": "CPI m/m", "country": "USD", "date": "2026-12-18T13:30:00Z", "impact": "High",
                       "forecast": "", "previous": ""}])
    feed = ('<?xml version="1.0"?><rss version="2.0"><channel><item><title>Bitcoin climbs</title>'
            "<guid>g-1</guid></item></channel></rss>")
    seen = []

    def web(request):
        seen.append(str(request.url))
        if request.url.host == "gamma.example.test":
            return httpx.Response(200, content=json.dumps(ROWS).encode())
        if request.url.path.endswith(".json"):
            return httpx.Response(200, content=cal.encode())
        return httpx.Response(200, content=feed.encode())

    http = httpx.AsyncClient(transport=httpx.MockTransport(web))
    ncfg = dict(copy.deepcopy(PERPS_DEFAULTS["news"]), calendar_url="https://cal.example.test/week.json",
                rss=["https://rss.example.test/feed"], stale_after_s=PERPS_DEFAULTS["stale_after_s"], after_min=90)
    news = NewsMonitor(ncfg, http, path, clock=clock)
    pm = PolymarketWatch(pmcfg(), http, path, clock=clock)                  # both open at once

    async def both():
        return await asyncio.gather(news.poll_calendar(), news.poll_headlines(), pm.poll())

    assert run(both()) == [1, 1, 9]
    assert EventCalendar(PERPS_DEFAULTS["events"]).state(T0, news.upcoming(T0)) == {
        "blackout": False, "next_title": "CPI m/m", "next_ts": utc(2026, 12, 18, 13), "minutes_to_next": 60.0,
        "kind": "CPI", "source": "forexfactory"}
    assert pm.features(T0)["fed_cut_next"] == 0.62 and news.recent(1)[0]["title"] == "Bitcoin climbs"

    db = sqlite3.connect(path)
    assert db.execute("PRAGMA user_version").fetchone()[0] == 1
    assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    db.close()
    mine = [t for t in tables if not t.startswith("sqlite_")]
    assert mine and all(t.startswith(("news_", "pm_")) for t in mine)
    assert any(t.startswith("news_") for t in mine) and any(t.startswith("pm_") for t in mine)

    # the desk and `perps status` open the same file read-only and read the same answers
    desk_news = NewsMonitor(ncfg, None, path, clock=clock)
    desk_pm = PolymarketWatch(pmcfg(), None, path, clock=clock)
    assert desk_news.upcoming(T0) == news.upcoming(T0) and desk_news.recent() == news.recent()
    assert desk_news.features("BTC", T0) == news.features("BTC", T0) and desk_news.status() == news.status()
    assert desk_pm.features(T0) == pm.features(T0) and desk_pm.top(T0) == pm.top(T0)
    assert desk_pm.status() == pm.status()
    before = len(seen)
    assert run(desk_pm.poll()) == 0 and run(desk_news.poll_calendar()) == 0 and run(desk_news.poll_headlines()) == 0
    run(desk_pm.run())                                                       # returns at once: nothing to poll
    assert len(seen) == before
    for one in (news, pm, desk_news, desk_pm):
        one.close()


def test_a_read_only_watch_never_creates_the_file(tmp_path):
    missing = tmp_path / "nowhere" / "perps-intel.sqlite"
    pm = PolymarketWatch(pmcfg(), None, missing, clock=Clock(T0))
    assert pm.features(T0) == {} and pm.top(T0) == []
    assert pm.status() == [FeedStatus("polymarket", "polymarket", False, None, "not fetched yet")]
    assert run(pm.poll()) == 0
    assert not missing.exists() and not missing.parent.exists()


def _not_sqlite(path):
    path.write_bytes(b"notes the owner keeps here, not a database\n" * 40)


def _foreign_tables(path):
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE trades (id INTEGER PRIMARY KEY, note TEXT)")
    db.commit()
    db.close()


def _other_version(path):
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE news_items (id INTEGER PRIMARY KEY, title TEXT)")
    db.execute("PRAGMA user_version = 2")
    db.commit()
    db.close()


def _version_one_with_extras(path):
    PolymarketWatch(pmcfg(), Gamma().client(), path).close()
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE extra_notes (note TEXT)")
    db.commit()
    db.close()


def _version_one_missing_a_table(path):
    PolymarketWatch(pmcfg(), Gamma().client(), path).close()
    db = sqlite3.connect(path)
    db.execute("DROP TABLE pm_meta")
    db.commit()
    db.close()


@pytest.mark.parametrize("make", [_not_sqlite, _foreign_tables, _other_version, _version_one_with_extras,
                                  _version_one_missing_a_table])
def test_files_this_code_did_not_make_are_refused_and_left_alone(tmp_path, make):
    path = tmp_path / "perps-intel.sqlite"
    make(path)
    before = path.read_bytes()
    gamma = Gamma(ROWS)
    ncfg = dict(copy.deepcopy(PERPS_DEFAULTS["news"]), stale_after_s=PERPS_DEFAULTS["stale_after_s"])
    openers = [lambda: NewsMonitor(ncfg, gamma.client(), path), lambda: NewsMonitor(ncfg, None, path),
               lambda: PolymarketWatch(pmcfg(), gamma.client(), path), lambda: PolymarketWatch(pmcfg(), None, path)]
    for opener in openers:
        with pytest.raises(StoreError, match="perps-intel.sqlite"):
            opener()
    assert path.read_bytes() == before
    assert gamma.requests == []


@pytest.mark.parametrize("over, words", [
    ({"groups": {}}, "groups"),
    ({"groups": {"btc": []}}, "groups"),
    ({"groups": {"btc": ["", "bitcoin"]}}, "groups"),
    ({"groups": {"btc": ["!!!"]}}, "groups"),
    ({"groups": ["btc"]}, "groups"),
    ({"keep_per_group": 0}, "keep_per_group"),
    ({"keep_per_group": 2.5}, "keep_per_group"),
    ({"keep_per_group": True}, "keep_per_group"),
    ({"stale_after_s": {"polymarket": -1}}, "stale_after_s"),
    ({"keep_per_group": 51}, "keep_per_group"),                              # section 4: 1 to 50
    ({"groups": {"fed_cut_next": ["fed "]}}, "groups"),                     # would hide a feature key
    ({"groups": {"fed_cut_d24h": ["fed "]}}, "groups"),
    ({"poll_s": 0}, "poll_s"),
    ({"poll_s": 29}, "poll_s"),                                              # section 4: at least 30 s
    ({"url": ""}, "url"),
    ({"url": "http://gamma.example.test/markets"}, "url"),                  # https only
])
def test_watch_rejects_bad_settings_before_touching_the_file(tmp_path, over, words):
    with pytest.raises(ValueError, match=words):
        PolymarketWatch(pmcfg(**over), Gamma().client(), tmp_path / "perps-intel.sqlite")
    assert not (tmp_path / "perps-intel.sqlite").exists()


def test_run_survives_a_crashing_poll_and_stops_on_cancel(tmp_path):
    gamma = Gamma(ROWS)
    clock = Clock(T0)
    slept, calls = [], []

    class Stop(BaseException):
        pass

    async def sleep(seconds):
        slept.append(seconds)
        clock.now += seconds
        if len(slept) == 4:
            raise Stop

    pm = PolymarketWatch(pmcfg(), gamma.client(), tmp_path / "perps-intel.sqlite", clock=clock, sleep=sleep)
    real = pm.poll

    async def poll():
        calls.append(clock.now)
        if len(calls) == 1:
            raise ValueError("unexpected field")
        return await real()

    pm.poll = poll
    with pytest.raises(Stop):
        run(pm.run())
    assert calls == [T0, T0 + 60, T0 + 360, T0 + 660] and slept == [60, 300, 300, 300]
    assert pm.status()[0].ok

    ticks = []

    async def yielding(seconds):
        ticks.append(seconds)
        clock.now += seconds
        await asyncio.sleep(0)

    pm2 = PolymarketWatch(pmcfg(), gamma.client(), tmp_path / "perps-intel.sqlite", clock=clock, sleep=yielding)

    async def go():
        task = asyncio.create_task(pm2.run())
        while len(ticks) < 2:
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return task

    assert run(go()).cancelled()


def test_a_crash_is_reported_in_plain_words(tmp_path):
    clock = Clock(T0)
    seen = {}

    class Stop(BaseException):
        pass

    async def sleep(seconds):
        seen["status"] = pm.status()[0]
        raise Stop

    pm = PolymarketWatch(pmcfg(), Gamma(ROWS).client(), tmp_path / "perps-intel.sqlite", clock=clock, sleep=sleep)

    async def broken():
        raise KeyError("outcomePrices")

    pm.poll = broken
    with pytest.raises(Stop):
        run(pm.run())
    st = seen["status"]
    assert not st.ok and st.detail.startswith("poll failed unexpectedly (KeyError")


def test_run_waits_out_a_retry_after(tmp_path):
    answers = []
    clock = Clock(T0)

    def answer(request):
        answers.append(clock.now)
        if len(answers) == 1:
            return httpx.Response(429, headers={"Retry-After": "1200"}, text="later")
        return httpx.Response(200, content=json.dumps(ROWS).encode("utf-8"))

    gamma = Gamma(ROWS)
    gamma.answer = answer
    slept = []

    class Stop(BaseException):
        pass

    async def sleep(seconds):
        slept.append(seconds)
        clock.now += seconds
        if len(slept) == 3:
            raise Stop

    pm = PolymarketWatch(pmcfg(), gamma.client(), tmp_path / "perps-intel.sqlite", clock=clock, sleep=sleep)
    with pytest.raises(Stop):
        run(pm.run())
    assert answers == [T0, T0 + 1200, T0 + 1500] and slept == [1200, 300, 300]
    assert pm.status()[0].ok


def test_a_restarted_watch_waits_out_the_interval_of_a_good_poll(tmp_path):
    asked = []
    clock = Clock(T0)

    def answer(request):
        asked.append(clock.now)
        return httpx.Response(200, content=json.dumps(ROWS).encode("utf-8"))

    gamma = Gamma(ROWS)
    gamma.answer = answer
    path = tmp_path / "perps-intel.sqlite"
    first = PolymarketWatch(pmcfg(), gamma.client(), path, clock=clock)
    run(first.poll())
    first.close()

    class Stop(BaseException):
        pass

    async def sleep(seconds):
        clock.now += seconds
        if clock.now > T0 + 10 * M:
            raise Stop

    clock.now = T0 + 2 * M                                                   # restarted two minutes later
    again = PolymarketWatch(pmcfg(), gamma.client(), path, clock=clock, sleep=sleep)
    assert again.status()[0].ok and again.features(clock.now) != {}
    with pytest.raises(Stop):
        run(again.run())
    assert asked == [T0, T0 + 5 * M, T0 + 10 * M]                           # not again at the restart
    again.close()


def test_a_restart_keeps_the_wait_the_api_asked_for(tmp_path):
    """A 429's Retry-After outlives a restart: a restart loop must not ask Polymarket again early."""
    asked = []
    clock = Clock(T0)

    def answer(request):
        asked.append(clock.now)
        if len(asked) == 1:
            return httpx.Response(429, headers={"Retry-After": "1200"}, text="later")
        return httpx.Response(200, content=json.dumps(ROWS).encode("utf-8"))

    gamma = Gamma(ROWS)
    gamma.answer = answer
    path = tmp_path / "perps-intel.sqlite"
    first = PolymarketWatch(pmcfg(), gamma.client(), path, clock=clock)
    assert run(first.poll()) == 0
    first.close()

    class Stop(BaseException):
        pass

    async def sleep(seconds):
        clock.now += seconds
        if clock.now > T0 + 26 * M:
            raise Stop

    clock.now = T0 + M                                                       # restarted a minute later
    again = PolymarketWatch(pmcfg(), gamma.client(), path, clock=clock, sleep=sleep)
    assert "HTTP 429" in again.status()[0].detail
    assert run(again.poll()) == 0 and asked == [T0]                          # still inside the 20 minutes
    with pytest.raises(Stop):
        run(again.run())
    assert asked == [T0, T0 + 20 * M, T0 + 25 * M]                           # then the usual pace
    assert again.status()[0].ok
    again.close()


def test_numbers_too_big_for_a_float_are_bad_rows_not_a_failed_poll(tmp_path):
    """JSON allows integers of hundreds of digits; one such row is skipped like any bad row (it must not
    fail the whole answer), and a numeric id keeps the same length limit as a text id."""
    huge = "1" + "0" * 400
    good = market(102, "Bitcoin above $100,000 on December 19?", 0.64, 1_500_000.0)
    body = json.dumps([good,
                       dict(market(5, "Will Bitcoin hit $5m?", 0.5, 10.0), volume24hr=10 ** 400),
                       market(6, "Will Bitcoin hit $6m?", 0.5, 10.0, outcomePrices=f"[{huge}, 0]"),
                       dict(market(7, "Will BTC close the year green?", 0.55, 7.0), id=10 ** 400)])
    markets, skipped = parse_markets(body)
    assert [m["question"] for m in markets] == ["Bitcoin above $100,000 on December 19?",
                                                "Will BTC close the year green?"]
    assert skipped == 2 and all(len(m["id"]) <= 100 for m in markets)

    gamma = Gamma()
    gamma.answer = (200, {}, body.encode("utf-8"))
    pm = watch(tmp_path, gamma, Clock(T0))
    assert run(pm.poll()) == 2
    st = pm.status()[0]
    assert st.ok and "2 rows skipped" in st.detail


def test_a_stored_number_too_big_for_a_float_reads_as_unknown(tmp_path):
    """A garbled status or fed cut list holding an integer of hundreds of digits reads as unknown ({} and a
    status that is not ok), never as an OverflowError, and a writer still starts."""
    huge = "1" + "0" * 400
    path = tmp_path / "perps-intel.sqlite"
    clock = Clock(T0)
    gamma = Gamma(ROWS)
    first = watch(tmp_path, gamma, clock)
    assert run(first.poll()) > 0
    first.close()
    raw = sqlite3.connect(path, isolation_level=None)
    raw.execute("UPDATE pm_meta SET value = ? WHERE key = 'fed_cut'", (f'[{{"id": "1", "end_ts": {huge}}}]',))
    raw.close()
    reader = PolymarketWatch(pmcfg(), None, path, clock=clock)
    assert reader.status()[0].ok and reader.features(T0) == {}
    raw = sqlite3.connect(path, isolation_level=None)
    raw.execute("UPDATE pm_meta SET value = ? WHERE key = 'polymarket'",
                (f'{{"last_ok": {huge}, "error": "", "summary": "", "attempted": true}}',))
    raw.close()
    assert reader.status()[0].ok is False and reader.features(T0) == {} and reader.top(T0) == []
    reader.close()
    again = watch(tmp_path, gamma, clock)
    assert again.status()[0].ok is False
    assert run(again.poll()) > 0 and again.status()[0].ok and again.features(T0) != {}
    again.close()
