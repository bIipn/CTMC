"""The perps desk's context sources on their real answers (docs/PERPS_SPEC.md 6.5, 6.15, 6.16, 6.19).

Every fixture here is a response body saved from the live public source on 2026-12-18 and trimmed to a few
rows: Forex Factory's weekly calendar, Polymarket's gamma markets list (legacy list and keyset shapes), the
CoinDesk, Cointelegraph and Decrypt RSS feeds, data.binance.vision USD-M files, and DexScreener for the meme
watchlist (dexs_live_*). The project's own parsers read them. No network: answers come from the fixture files
through httpx.MockTransport, and every file a test writes lives under tmp_path.
"""
from __future__ import annotations

import asyncio
import copy
import json
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from ctmc import alerts, config, constants
from ctmc.data.market import Market
from ctmc.perps import history
from ctmc.perps.config import PERPS_DEFAULTS
from ctmc.perps.events import EventCalendar
from ctmc.perps.news import NewsMonitor, parse_calendar, parse_feed, tag_assets
from ctmc.perps.polymarket import PAGE_ROWS, PARAMS, PolymarketWatch, parse_markets

ROOT = Path(__file__).parents[1]
FIX = ROOT / "tests" / "fixtures"
CFG = config.load(ROOT / "config.yaml")
WATCH = dict(CFG["perps"]["report"]["meme_watchlist"])          # the desk's configured meme watchlist
WIF, FARTCOIN, WIN = WATCH["WIF"], WATCH["FARTCOIN"], WATCH["WIN"]
WSOL = constants.WSOL
NY = ZoneInfo("America/New_York")
M = 60
FEEDS = ("coindesk", "cointelegraph", "decrypt")


def utc(y, mo, d, h=0, mi=0, s=0) -> float:
    return datetime(y, mo, d, h, mi, s, tzinfo=timezone.utc).timestamp()


def raw(name: str) -> bytes:
    return (FIX / name).read_bytes()


def load(name: str):
    return json.loads(raw(name))


def run(coro):
    return asyncio.run(coro)


class Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def web(routes: dict, seen: list | None = None) -> httpx.AsyncClient:
    """An async client whose answers come from `routes`: url without its query -> body (or a callable)."""
    def answer(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        body = routes.get(str(request.url.copy_with(query=None)))
        if body is None:
            return httpx.Response(404, text="no such page")
        return body(request) if callable(body) else httpx.Response(200, content=body)
    return httpx.AsyncClient(transport=httpx.MockTransport(answer))


def news_cfg() -> dict:
    cfg = copy.deepcopy(PERPS_DEFAULTS["news"])                 # the real calendar and feed URLs
    cfg["stale_after_s"] = dict(PERPS_DEFAULTS["stale_after_s"])
    return cfg


def pm_cfg() -> dict:
    cfg = copy.deepcopy(PERPS_DEFAULTS["polymarket"])
    cfg["stale_after_s"] = dict(PERPS_DEFAULTS["stale_after_s"])
    return cfg


# --- Forex Factory (6.5, 6.15) ----------------------------------------------------------------------

PPI = utc(2026, 12, 15, 13, 30)                     # Core PPI m/m and PPI m/m, 08:30 New York
RETAIL = utc(2026, 12, 16, 13, 30)                  # Core Retail Sales m/m and Retail Sales m/m


def test_forexfactory_week_is_text_rows_with_new_york_offsets():
    rows = load("perps_live_forexfactory_thisweek.json")
    assert len(rows) == 20 and all(set(r) == {"title", "country", "date", "impact", "forecast", "previous"}
                                   for r in rows)
    assert all(isinstance(v, str) for r in rows for v in r.values())          # numbers arrive as text too
    assert all(re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:00-05:00", r["date"]) for r in rows)
    assert {r["impact"] for r in rows} == {"Low", "Medium", "High"}
    assert {"USD", "All", "CAD", "EUR", "GBP", "JPY", "NZD"} <= {r["country"] for r in rows}
    kept, span, skipped = parse_calendar(raw("perps_live_forexfactory_thisweek.json"))
    assert [(e["title"], e["ts"], e["kind"]) for e in kept] == [
        ("Core PPI m/m", PPI, "PPI"), ("PPI m/m", PPI, "PPI"),
        ("Core Retail Sales m/m", RETAIL, "other"), ("Retail Sales m/m", RETAIL, "other")]
    assert skipped == 0                              # CAD "CPI m/m" and every other country's row stay out
    assert span == (utc(2026, 12, 13, 21, 30), utc(2026, 12, 18, 15, 0))     # Sunday 16:30 to Friday 10:00 ET


def test_forexfactory_answer_says_nothing_past_its_friday(tmp_path):
    """One weekly answer covers Sunday to Friday, New York days. Past them upcoming() is None (unknown) and
    EventCalendar falls back, never reading the next week as free of releases."""
    clock = Clock(utc(2026, 12, 18, 16, 55))                                 # when the answer was fetched
    cfg = news_cfg()
    mon = NewsMonitor(cfg, web({cfg["calendar_url"]: raw("perps_live_forexfactory_thisweek.json")}),
                      tmp_path / "perps-intel.sqlite", clock=clock)
    assert run(mon.poll_calendar()) == 4
    covered_end = datetime(2026, 12, 19, tzinfo=NY).timestamp()             # midnight after Friday, New York
    assert mon.upcoming(clock.now, 24) == [] and mon.upcoming(covered_end - 1) == []
    assert mon.upcoming(covered_end) is None
    assert [e["title"] for e in mon.upcoming(PPI - 10 * M, 1)] == ["Core PPI m/m", "PPI m/m"]
    cal = EventCalendar(PERPS_DEFAULTS["events"])
    state = cal.state(PPI - M, mon.upcoming(PPI - M))
    assert state["source"] == "forexfactory" and state["blackout"] and state["kind"] == "PPI"
    monday = utc(2026, 12, 21, 13, 30)                                       # 08:30 New York, next week
    assert mon.upcoming(monday) is None and cal.state(monday, mon.upcoming(monday))["source"] != "forexfactory"
    reader = NewsMonitor(cfg, None, tmp_path / "perps-intel.sqlite", clock=clock)   # the desk's read-only view
    assert reader.upcoming(covered_end) is None and len(reader.upcoming(PPI - 10 * M, 1)) == 2
    reader.close()
    mon.close()


# --- Polymarket gamma (6.15) ------------------------------------------------------------------------

LEGACY_IDS = ["7668851", "3215011", "7747378", "1339769", "7808001"]
KEYSET_IDS = ["3215012", "7807919", "7808001"]


def test_polymarket_answers_parse_in_both_shapes():
    legacy, keyset = load("perps_live_polymarket_markets.json"), load("perps_live_polymarket_keyset.json")
    assert isinstance(legacy, list) and set(keyset) == {"markets", "next_cursor"}
    for row in legacy + keyset["markets"]:                                   # the live row shape
        assert isinstance(row["id"], str) and row["id"].isdigit() and row["active"] is True
        assert isinstance(row["outcomes"], str) and isinstance(row["outcomePrices"], str)    # JSON in a string
        assert len(json.loads(row["outcomes"])) == len(json.loads(row["outcomePrices"])) == 2
        assert isinstance(row["volume24hr"], float) and row["endDate"].endswith("Z")
    cursor = keyset["next_cursor"]
    assert len(cursor) == 259 and re.fullmatch(r"[A-Za-z0-9_-]+", cursor)   # base64url, no padding

    markets, skipped = parse_markets(raw("perps_live_polymarket_markets.json"))
    assert skipped == 0 and [m["id"] for m in markets] == LEGACY_IDS
    assert [m["price"] for m in markets] == [0.345, 0.0035, 0.0085, 0.027, 0.0305]   # first outcome ("Yes")
    assert [m["end_ts"] for m in markets] == [utc(2026, 12, 18, 16), utc(2027, 1, 28, 4, 59),
                                              utc(2026, 12, 18, 17), utc(2027, 1, 1, 5), utc(2026, 12, 21, 5)]
    assert markets[1]["vol24"] == pytest.approx(435543.08425)
    markets, skipped = parse_markets(raw("perps_live_polymarket_keyset.json"))
    assert skipped == 0 and [m["id"] for m in markets] == KEYSET_IDS


def questions(features: dict, group: str) -> list[str]:
    return [row["question"] for row in features[group]]


def test_polymarket_legacy_answer_fills_the_groups(tmp_path):
    """A short answer is one page. The game that ended an hour ago and the bitcoin market ending within the
    day stay out (6.15); the Fed cut market gives fed_cut_next."""
    seen: list[httpx.Request] = []
    clock = Clock(utc(2026, 12, 18, 16, 57))
    cfg = dict(pm_cfg(), url="https://gamma-api.polymarket.com/markets")    # the legacy list, set by hand
    watch = PolymarketWatch(cfg, web({cfg["url"]: raw("perps_live_polymarket_markets.json")}, seen),
                            tmp_path / "perps-intel.sqlite", clock=clock)
    assert run(watch.poll()) == 3
    assert len(seen) == 1 and dict(seen[0].url.params) == PARAMS and PARAMS["limit"] == str(PAGE_ROWS) == "100"
    assert watch.status()[0].ok and watch.status()[0].detail == "3 markets kept (5 read)"
    features = watch.features(clock.now)
    fed_cut = "Will the Fed decrease interest rates by 25 bps after the January 2027 meeting?"
    assert questions(features, "fed") == [fed_cut]
    assert questions(features, "btc") == ["Will Bitcoin dip to $30,000 by December 31, 2026?"]
    assert questions(features, "eth") == ["Will Ethereum dip to $1,300 December 14-20?"]
    assert features["sol"] == [] and features["macro"] == []
    assert features["fed_cut_next"] == 0.0035 and features["fed_cut_d24h"] is None
    watch.close()


def test_polymarket_full_keyset_page_follows_its_real_cursor(tmp_path):
    """Gamma answers 100 rows at most: a full page is followed by the next one, asked with the cursor exactly
    as the answer gave it. Of a market on both pages the first page's row wins."""
    keyset, legacy = load("perps_live_polymarket_keyset.json"), load("perps_live_polymarket_markets.json")
    fillers = []
    for n in range(PAGE_ROWS - len(keyset["markets"])):                     # real row shape, no group keyword
        row = copy.deepcopy(legacy[0])
        row.update(id=f"filler-{n}", question=f"Filler market {n}")
        fillers.append(row)
    first = {"markets": keyset["markets"] + fillers, "next_cursor": keyset["next_cursor"]}

    def answer(request: httpx.Request) -> httpx.Response:
        page = {"markets": legacy} if "after_cursor" in request.url.params else first
        return httpx.Response(200, json=page)

    seen: list[httpx.Request] = []
    clock = Clock(utc(2026, 12, 18, 16, 58))
    cfg = pm_cfg()
    assert cfg["url"] == "https://gamma-api.polymarket.com/markets/keyset"   # the default since revision 2.5
    watch = PolymarketWatch(cfg, web({cfg["url"]: answer}, seen), tmp_path / "perps-intel.sqlite", clock=clock)
    assert run(watch.poll()) == 5
    assert [dict(r.url.params) for r in seen] == [PARAMS, {**PARAMS, "after_cursor": keyset["next_cursor"]}]
    assert watch.status()[0].detail == "5 markets kept (104 read); 1 row skipped"
    features = watch.features(clock.now)
    assert questions(features, "fed") == [
        "Will the Fed decrease interest rates by 25 bps after the January 2027 meeting?",
        "Will there be no change in Fed interest rates after the January 2027 meeting?"]
    assert questions(features, "btc") == ["Will Bitcoin dip to $30,000 by December 31, 2026?",
                                          "Will Bitcoin reach $50,000 December 14-20?"]
    assert questions(features, "eth") == ["Will Ethereum dip to $1,300 December 14-20?"]
    assert features["fed_cut_next"] == 0.0035                               # "no change" is not a cut
    watch.close()


# --- RSS headlines (6.15) ---------------------------------------------------------------------------

@pytest.mark.parametrize("feed, tags", [
    ("coindesk", [["BTC"], [], [], [], ["BTC"]]),
    ("cointelegraph", [[], ["BTC"], ["BTC", "ETH"], ["ETH", "SOL"], ["SOL"]]),
    ("decrypt", [[], ["BTC"], ["BTC", "ETH"], ["BTC", "ETH"], ["BTC"]]),
])
def test_rss_feeds_parse_with_ids_dates_and_tags(feed, tags):
    items = parse_feed(raw(f"perps_live_{feed}_rss.xml"))
    assert len(items) == 5 and [tag_assets(i["title"]) for i in items] == tags
    published = [i["published"] for i in items]
    assert published == sorted(published, reverse=True)                     # newest first, as published
    assert utc(2026, 12, 15) < published[-1] and published[0] < utc(2026, 12, 18, 17)   # Decrypt spans 3 days
    for item in items:
        assert item["guid"] and item["link"].startswith(f"https://{'www.' if feed == 'coindesk' else ''}{feed}.")
    if feed == "coindesk":                    # CDATA titles keep their curly quotes; guids are UUIDs
        assert items[0]["title"] == "Bitcoin\u2019s year in summary: More pain, less gain"
        assert all(re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", i["guid"]) for i in items)
        assert all("?" not in i["link"] for i in items)
    elif feed == "cointelegraph":             # the guid is the article; the link adds tracking parameters
        assert all(i["link"] == i["guid"] + "?utm_source=rss_feed&utm_medium=rss&utm_campaign=rss_partner_inbound"
                   for i in items)
    else:                                     # entities decoded once; guids are "?p=<post id>"
        assert items[0]["title"] == "North Korean Hackers Posed as Crypto Firm 'CITA Lab' to Target DevOps Staff: FBI"
        assert all(re.fullmatch(r"https://decrypt\.co/\?p=\d+", i["guid"]) for i in items)


def test_rss_headlines_through_the_monitor(tmp_path):
    """First poll: every item is of unknown age, so nothing counts as news, yet a security headline naming
    the coin raises security_alert for 30 minutes whatever its age (live: a quantum 'theft' explainer and a
    cryptography research story). A story that appears on the next poll counts."""
    cfg = news_cfg()
    bodies = {url: raw(f"perps_live_{feed}_rss.xml") for url, feed in zip(cfg["rss"], FEEDS)}
    coindesk = bodies[cfg["rss"][0]].decode("utf-8")
    newest = re.search(r"<item>.*?</item>", coindesk, re.DOTALL)
    routes = dict(bodies)
    routes[cfg["rss"][0]] = (coindesk[:newest.start()] + coindesk[newest.end():]).encode("utf-8")
    clock = Clock(utc(2026, 12, 18, 16, 59))
    mon = NewsMonitor(cfg, web(routes), tmp_path / "perps-intel.sqlite", clock=clock)
    assert run(mon.poll_headlines()) == 14
    assert mon.features("BTC", clock.now) == {"count_1h": 0, "sentiment_1h": None, "security_alert": True,
                                              "top": None}
    assert mon.features("ETH", clock.now)["security_alert"] is True
    assert mon.features("SOL", clock.now) == {"count_1h": 0, "sentiment_1h": None, "security_alert": False,
                                              "top": None}

    routes.update(bodies)                                                    # the newest story appears
    clock.now += 180
    assert run(mon.poll_headlines()) == 1
    btc = mon.features("BTC", clock.now)
    assert btc["count_1h"] == 1 and btc["top"]["title"] == "Bitcoin\u2019s year in summary: More pain, less gain"
    assert mon.recent(1)[0]["source"] == "www.coindesk.com" and mon.recent(1)[0]["fresh"] is True

    clock.now += 1680                                                        # 31 minutes after the first poll
    assert run(mon.poll_headlines()) == 0
    btc = mon.features("BTC", clock.now)
    assert btc["security_alert"] is False and btc["count_1h"] == 1
    mon.close()


def test_rss_restart_on_the_same_file_does_not_raise_old_security_stories_again(tmp_path):
    """The headline keys stay in the intel file (news_seen, 30 days), so a restarted monitor reads the stories
    it already saw as seen: security_alert runs 30 minutes from the first sighting, never again from a
    restart. Only an empty file (a first poll) reads every story as new."""
    cfg = news_cfg()
    bodies = {url: raw(f"perps_live_{feed}_rss.xml") for url, feed in zip(cfg["rss"], FEEDS)}
    path = tmp_path / "perps-intel.sqlite"
    clock = Clock(utc(2026, 12, 18, 16, 59))
    first = NewsMonitor(cfg, web(bodies), path, clock=clock)
    assert run(first.poll_headlines()) == 15
    assert [first.features(c, clock.now)["security_alert"] for c in ("BTC", "ETH", "SOL")] == [True, True, False]
    first.close()

    clock.now += 5 * M                                                       # a quick restart: the first alert runs on
    soon = NewsMonitor(cfg, web(bodies), path, clock=clock)
    assert run(soon.poll_headlines()) == 0
    assert soon.features("BTC", clock.now)["security_alert"] is True
    soon.close()

    clock.now += 26 * M                                                      # 31 minutes after the first sighting
    later = NewsMonitor(cfg, web(bodies), path, clock=clock)
    assert run(later.poll_headlines()) == 0
    assert [later.features(c, clock.now)["security_alert"] for c in ("BTC", "ETH", "SOL")] == [False] * 3
    later.close()

    (tmp_path / "fresh").mkdir()
    fresh = NewsMonitor(cfg, web(bodies), tmp_path / "fresh" / "perps-intel.sqlite", clock=clock)
    assert run(fresh.poll_headlines()) == 15
    assert fresh.features("BTC", clock.now)["security_alert"] is True
    fresh.close()


# --- data.binance.vision (6.16, 6.18) ---------------------------------------------------------------

def zipped(tmp_path: Path, fixture: str, member: str) -> Path:
    """A fixture CSV inside a zip named as the site names it (the readers check rows against the period)."""
    path = tmp_path / member.replace(".csv", ".zip")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(member, raw(fixture))
    return path


def test_binance_vision_klines_with_and_without_a_header(tmp_path):
    bars = history.read_klines([zipped(tmp_path, "perps_live_binancevision_klines_1m.csv",
                                       "BTCUSDT-1m-2026-12-16.csv")])
    assert len(bars) == 12 and bars.malformed == 0 and bars.bad_files == 0
    first = bars[0]
    assert (first.t, first.o, first.h, first.l, first.c, first.v, first.buy_v, first.n, first.src) == (
        utc(2026, 12, 16), 44281.3, 44304.8, 44243.7, 44262.9, 200.731, 80.696, 6408, "binance")
    assert [b.t for b in bars] == [utc(2026, 12, 16) + 60 * i for i in range(12)]   # ms open times, whole minutes
    old = history.read_klines([zipped(tmp_path, "perps_live_binancevision_klines_1d_2021-01_noheader.csv",
                                      "BTCUSDT-1d-2021-01.csv")])
    assert raw("perps_live_binancevision_klines_1d_2021-01_noheader.csv")[:1].isdigit()     # no header row
    assert len(old) == 5 and old.malformed == 0 and old[0].t == utc(2021, 1, 1) and old[0].c == 29337.16


def test_binance_vision_metrics_are_unsorted_and_known_one_period_late(tmp_path):
    lines = raw("perps_live_binancevision_metrics.csv").decode("ascii").splitlines()
    assert lines[0].startswith("create_time,symbol,sum_open_interest,")
    assert lines[1].startswith("2026-12-16 00:55:00,") and lines[-1].startswith("2026-12-16 00:00:00,")
    rows = history.read_metrics([zipped(tmp_path, "perps_live_binancevision_metrics.csv",
                                        "BTCUSDT-metrics-2026-12-16.csv")])
    assert len(rows) == 13 and rows.malformed == 0 and list(rows) == sorted(rows)
    assert rows[0] == (utc(2026, 12, 16, 0, 5), 109238.031)                 # the 00:00 row, known at 00:05
    assert history.METRICS_KNOWN_AFTER_S == 300


def test_binance_vision_funding_settles_on_the_whole_second(tmp_path):
    """The files stamp calc_time up to a few ms after the settlement (live: 40 of 90 rows in 2026-11)."""
    stamps = [int(line.split(",")[0]) for line in raw("perps_live_binancevision_funding.csv").decode().splitlines()[1:]]
    assert sorted({s % 1000 for s in stamps}) == [0, 1, 2, 3, 5]
    rows = history.read_funding([zipped(tmp_path, "perps_live_binancevision_funding.csv",
                                        "BTCUSDT-fundingRate-2026-11.csv")])
    assert len(rows) == 14 and rows.malformed == 0
    assert all(ts % (8 * 3600) == 0 and type(ts) is float for ts, _, _ in rows)     # every 8 h, on the hour
    assert rows[1] == (utc(2026, 11, 1, 8), 0.0001, 8.0) and rows[9] == (utc(2026, 11, 21), -0.00006069, 8.0)


def test_binance_vision_download_checks_the_real_checksum_and_skips_a_404(tmp_path):
    rel = "monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2026-11.zip"
    later = "daily/klines/BTCUSDT/1m/BTCUSDT-1m-2026-12-19.zip"              # not published yet on the 18th
    url, later_url = f"{history.BASE}/{rel}", f"{history.BASE}/{later}"
    body, checksum = raw("perps_live_binancevision_klines_1d_2026-11.zip"), raw(
        "perps_live_binancevision_klines_1d_2026-11.CHECKSUM")
    digest, name = checksum.decode("ascii").split()
    assert name == "BTCUSDT-1d-2026-11.zip" and checksum.endswith(b"\n")
    not_found = raw("perps_live_binancevision_404_nosuchkey.xml")
    assert b"<Code>NoSuchKey</Code>" in not_found

    def site(zip_body: bytes):
        routes = {url: zip_body, url + ".CHECKSUM": checksum}

        def answer(request: httpx.Request) -> httpx.Response:
            found = routes.get(str(request.url))
            return httpx.Response(200, content=found) if found is not None else httpx.Response(404, content=not_found)
        return httpx.AsyncClient(transport=httpx.MockTransport(answer))

    dest = tmp_path / "bv"
    result = run(history.download([(url, rel), (later_url, later)], dest, site(body)))
    target = dest / rel
    assert result.fetched == [target] and result.missing == [later] and result.failed == []
    assert (dest / (rel + ".sha256ok")).read_text() == digest + "\n"
    bars = history.read_klines([target])
    assert len(bars) == 30 and bars[0].t == utc(2026, 11, 1) and bars[-1].t == utc(2026, 11, 30)

    asked: list[httpx.Request] = []
    offline = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: asked.append(r) or httpx.Response(503)))
    again = run(history.download([(url, rel)], dest, offline))               # verified before: no network
    assert again.present == [target] and asked == []

    broken = bytearray(body)
    broken[len(broken) // 2] ^= 0xFF
    other = tmp_path / "bv2"
    result = run(history.download([(url, rel)], other, site(bytes(broken))))
    assert result.failed == [rel] and not (other / rel).exists()
    assert list((other / rel).parent.iterdir()) == []                        # no part file left behind


# --- DexScreener, meme side (6.19) --------------------------------------------------------------------

PAIRS = {WIF: "dexs_live_token_pairs_wif.json", FARTCOIN: "dexs_live_token_pairs_fartcoin.json",
         WIN: "dexs_live_token_pairs_win.json"}


def dex_client(bodies: dict[str, bytes], seen: list[str]) -> httpx.Client:
    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        found = bodies.get(str(request.url).removeprefix(alerts.DEX_URL))
        return httpx.Response(200, content=found) if found is not None else httpx.Response(404)
    return httpx.Client(transport=httpx.MockTransport(answer))


def test_dexscreener_movers_take_each_coins_deepest_base_pool():
    """token-pairs lists every pool of a coin, its first row being the one tokens/v1 returns alone (for WIF a
    thin Orca pool). The row comes from the deepest pool with the coin as its base token."""
    wif = load(PAIRS[WIF])
    first = wif[0]
    assert first["dexId"] == "orca" and first["liquidity"]["usd"] == 81613.05 and first["priceChange"]["h1"] == -0.15
    assert first["pairAddress"] == load("dexs_live_tokens_watchlist.json")[0]["pairAddress"]   # tokens/v1's pick
    assert sum(p["quoteToken"]["address"] == WIF for p in wif) == 3          # pools pricing another token
    assert any(p["priceChange"].get("h1") == 304 for p in wif)               # a thin pool's 1h move: +304%

    seen: list[str] = []
    with dex_client({mint: raw(name) for mint, name in PAIRS.items()}, seen) as client:
        rows = alerts.fetch_movers(client, WATCH)
    assert seen == [alerts.DEX_URL + mint for mint in (WIF, FARTCOIN, WIN)]  # one call per coin
    got = {r["symbol"]: (r["mint"], r["price"], r["h1"], r["h24"], r["liquidity_usd"]) for r in rows}
    assert got == {"WIF": (WIF, 0.114, 1.63, -1.14, 3240811.81),
                   "FARTCOIN": (FARTCOIN, 0.06955, 2.54, 0.59, 3893023.7),
                   "WIN": (WIN, 1.41e-06, 0.55, -15.07, 1389.19)}
    assert all(r["url"].startswith("https://dexscreener.com/solana/") for r in rows)


def test_dexscreener_cut_off_answer_leaves_that_coin_unknown():
    bodies = {mint: raw(name) for mint, name in PAIRS.items()}
    bodies[WIF] = bodies[WIF][: len(bodies[WIF]) // 2]
    seen: list[str] = []
    with dex_client(bodies, seen) as client:
        rows = {r["symbol"]: r for r in alerts.fetch_movers(client, WATCH)}
    assert len(seen) == 3                                                    # one bad answer does not end the round
    assert [rows["WIF"][k] for k in ("price", "h1", "h24", "liquidity_usd")] == [None] * 4     # never 0
    assert rows["FARTCOIN"]["price"] == 0.06955 and rows["WIN"]["h24"] == -15.07


async def _search(ticker: str, min_liquidity: float):
    def answer(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/latest/dex/search" and request.url.params["q"] == ticker
        name = "wif" if "wif" in ticker.lower() else "fartcoin"
        return httpx.Response(200, content=raw(f"dexs_live_search_{name}.json"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
        return await Market(http=http).search_ticker(ticker, min_liquidity)


@pytest.mark.parametrize("ticker", ["FARTCOIN", "$FARTCOIN", "fartcoin", "$Fartcoin "])
def test_dexscreener_ticker_search_reads_raw_symbols(ticker):
    """DexScreener passes symbols through raw: the real Fartcoin is "Fartcoin " (trailing space) on its main
    pools and "Fartcoin" on others, beside copycats on Solana and other chains."""
    pairs = load("dexs_live_search_fartcoin.json")["pairs"]
    real = {p["baseToken"]["symbol"] for p in pairs if p["baseToken"]["address"] == FARTCOIN}
    assert real == {"Fartcoin ", "Fartcoin"}
    assert {p["chainId"] for p in pairs} == {"solana", "base", "ethereum"}
    snap = run(_search(ticker, CFG["twitter"]["ticker_min_liquidity_usd"]))
    assert snap is not None and snap.token == FARTCOIN and snap.dex == "raydium" and snap.price_usd == 0.06955
    assert snap.liquidity_usd == pytest.approx(4383349.14)                  # its pools under both spellings


def test_dexscreener_ticker_search_skips_pairs_without_a_symbol_or_an_address():
    """A pair whose base token has a null symbol, no address or no base token at all is skipped, never a
    crash (the comparison used to call .upper() on the symbol), and adds nothing to the real coin's pools."""
    body = load("dexs_live_search_fartcoin.json")
    real = next(p for p in body["pairs"] if p["baseToken"]["address"] == FARTCOIN)
    body["pairs"] = [dict(real, baseToken={**real["baseToken"], "symbol": None}),
                     dict(real, baseToken={"symbol": "Fartcoin", "name": "Fartcoin"}),
                     dict(real, baseToken=None)] + body["pairs"]

    async def go():
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json=body))
        async with httpx.AsyncClient(transport=transport) as http:
            return await Market(http=http).search_ticker("FARTCOIN", CFG["twitter"]["ticker_min_liquidity_usd"])

    snap = run(go())
    assert snap is not None and snap.token == FARTCOIN
    assert snap.liquidity_usd == pytest.approx(4383349.14)                  # the same pools as without them


def test_dexscreener_ticker_search_can_miss_the_real_coin():
    """The search answers 30 pairs across every chain: for "WIF" not one dogwifhat pool came back, only other
    chains and copycats. The configured minimum liquidity is what keeps a copycat out."""
    pairs = load("dexs_live_search_wif.json")["pairs"]
    assert all(p["baseToken"]["address"] != WIF for p in pairs)
    assert run(_search("WIF", CFG["twitter"]["ticker_min_liquidity_usd"])) is None


def test_dexscreener_marks_and_snapshot_read_the_real_shapes():
    tokens = load("dexs_live_tokens_watchlist.json")

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/tokens/v1/solana/{WSOL}":
            return httpx.Response(200, content=raw("dexs_live_tokens_wsol.json"))
        if path == f"/tokens/v1/solana/{WIF},{FARTCOIN},{WIN}":
            return httpx.Response(200, content=raw("dexs_live_tokens_watchlist.json"))
        if path == f"/token-pairs/v1/solana/{WIF}":
            return httpx.Response(200, content=raw(PAIRS[WIF]))
        return httpx.Response(404)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            market = Market(http=http)
            marks = await market.marks([WIF, FARTCOIN, WIN])
            sol = await market.marks([WSOL])
            market.cap_observer = lambda *args: None          # set by the runner: base-side pools only
            return marks, sol, await market.snapshot(WIF)

    marks, sol, snap = run(go())
    assert marks == {row["baseToken"]["address"]: (float(row["priceUsd"]), row["pairAddress"], row["liquidity"]["usd"])
                     for row in tokens}
    assert marks[WIF][0] == 0.1131 and marks[WIF][2] == 81613.05            # DexScreener's pick, not the deepest
    assert sol[WSOL][0] == 56.94
    assert (snap.token, snap.dex, snap.price_usd, snap.change_h1) == (WIF, "raydium", 0.114, 1.63)
    assert snap.liquidity_usd == pytest.approx(3343543.11)
    assert snap.pools == pytest.approx({"orca": 88455.04, "raydium": 3240811.81, "meteora": 14276.26})


# --- answers cut off or empty --------------------------------------------------------------------------

@pytest.mark.parametrize("fixture, parse, why", [
    ("perps_live_forexfactory_thisweek.json", parse_calendar, "answer is not valid JSON"),
    ("perps_live_polymarket_markets.json", parse_markets, "answer is not valid JSON"),
    ("perps_live_polymarket_keyset.json", parse_markets, "answer is not valid JSON"),
] + [(f"perps_live_{feed}_rss.xml", parse_feed, "not well-formed XML") for feed in FEEDS])
def test_cut_off_or_empty_answers_are_refused_never_half_read(fixture, parse, why):
    body = raw(fixture)
    for cut in (body[: len(body) // 2], body[:-20], b""):
        with pytest.raises(ValueError, match=why):
            parse(cut)


def test_cut_off_zip_is_an_unreadable_file(tmp_path):
    path = tmp_path / "BTCUSDT-1d-2026-11.zip"
    path.write_bytes(raw("perps_live_binancevision_klines_1d_2026-11.zip")[:1000])
    bars = history.read_klines([path])
    assert list(bars) == [] and bars.bad_files == 1
