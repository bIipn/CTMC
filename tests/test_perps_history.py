"""history.py: data.binance.vision file lists, the checksum-verified downloader and the readers.

No network: the site is an httpx.MockTransport serving zips built under tmp_path. Rows are
recorded-shape samples written inline (the real column layout, made-up prices).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import lzma
import os
import random
import re
import time
import weakref
import zipfile
import zlib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from ctmc.perps import history
from ctmc.perps.history import BASE
from ctmc.perps.models import Bar

T0 = 1736899200                                   # 2025-01-15 00:00:00 UTC
JAN1 = T0 - 14 * 86400                            # 2025-01-01 00:00:00 UTC
FEB1 = T0 + 17 * 86400                            # 2025-02-01 00:00:00 UTC
SRC = "binance"                                   # every kline read from data.binance.vision carries this venue
SEED_TFS = ("5m", "15m", "30m", "1h", "4h")
KLINE_HEADER = ("open_time,open,high,low,close,volume,close_time,quote_volume,count,"
                "taker_buy_volume,taker_buy_quote_volume,ignore")
METRICS_HEADER = ("create_time,symbol,sum_open_interest,sum_open_interest_value,count_toptrader_long_short_ratio,"
                  "sum_toptrader_long_short_ratio,count_long_short_ratio,sum_taker_long_short_vol_ratio")
FUNDING_HEADER = "calc_time,funding_interval_hours,last_funding_rate"


def run(coro):
    return asyncio.run(coro)


def rels(files: list[tuple[str, str]]) -> list[str]:
    return [rel for _, rel in files]


def first_day(rel: str) -> date:
    """The first day of the period a file name carries ("...-2025-01.zip" -> 2025-01-01)."""
    m = re.search(r"-(\d{4})-(\d{2})(?:-(\d{2}))?\.zip$", rel)
    assert m, rel
    return date(int(m[1]), int(m[2]), int(m[3] or 1))


def kline(t: int, o=100.0, h=101.0, l=99.0, c=100.5, v=10.0, n=42, buy=4.0, unit=1000) -> str:
    """One kline CSV row in Binance's column order (open time in ms, or µs with unit=1_000_000)."""
    ot = t * unit
    return f"{ot},{o},{h},{l},{c},{v},{ot + 60 * unit - 1},{v * 100},{n},{buy},{buy * 100},0"


def write_zip(path: Path, text: str) -> Path:
    """A data.binance.vision-style zip: one CSV named like the zip, fixed timestamps."""
    path.parent.mkdir(parents=True, exist_ok=True)
    info = zipfile.ZipInfo(path.name[:-4] + ".csv", date_time=(2025, 1, 16, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(info, text)
    return path


def damaged_zip(path: Path, text: str, how: str) -> Path:
    """A zip that zipfile opens but cannot read, as disk rot or a download made without verify can
    leave one: a broken deflate stream (zlib.error), a broken LZMA stream (LZMAError), an encrypted
    member (RuntimeError) or a compression method zipfile does not know (NotImplementedError)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    info = zipfile.ZipInfo(path.name[:-4] + ".csv", date_time=(2025, 1, 16, 0, 0, 0))
    info.compress_type = zipfile.ZIP_LZMA if how == "lzma" else zipfile.ZIP_DEFLATED
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(info, text)
    raw = bytearray(path.read_bytes())
    central = raw.rfind(b"PK\x01\x02")
    data = 30 + int.from_bytes(raw[26:28], "little") + int.from_bytes(raw[28:30], "little")
    if how == "deflate":
        raw[data] = 0x07                                      # a final block of the reserved type 3
    elif how == "lzma":
        for i in range(data + 4, data + 24):                  # past the 4-byte LZMA properties header
            raw[i] ^= 0xFF
    elif how == "encrypted":
        raw[6] |= 1                                           # the "encrypted" flag, in both headers
        raw[central + 8] |= 1
    elif how == "method":
        raw[8:10] = raw[central + 10:central + 12] = (99).to_bytes(2, "little")
    else:
        raise AssertionError(how)
    path.write_bytes(bytes(raw))
    return path


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Site:
    """data.binance.vision as a dict of url -> body; anything else answers 404.

    `forced` maps a url to a status code or to a handler (request -> Response). The handler
    yields a few times so concurrent requests really overlap, and records the peak."""

    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.files: dict[str, bytes] = {}
        self.forced: dict = {}
        self.calls: list[str] = []
        self.inflight = 0
        self.peak = 0

    def publish(self, url: str, rows: list[str], checksum: str | None = None) -> bytes:
        name = url.rsplit("/", 1)[1]
        data = write_zip(self.tmp / "site" / name, "\n".join(rows) + "\n").read_bytes()
        self.files[url] = data
        self.files[url + ".CHECKSUM"] = f"{checksum or sha(data)}  {name}\n".encode()
        return data

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.calls.append(url)
        self.inflight += 1
        self.peak = max(self.peak, self.inflight)
        try:
            for _ in range(5):
                await asyncio.sleep(0)
            forced = self.forced.get(url)
            if callable(forced):
                return forced(request)
            if forced is not None:
                return httpx.Response(forced)
            if url in self.files:
                return httpx.Response(200, content=self.files[url])
            return httpx.Response(404)
        finally:
            self.inflight -= 1


def fetch(site, files, dest: Path, **kw) -> list[Path]:
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(site)) as http:
            return await history.download(files, dest, http, **kw)
    return run(go())


def publish_days(site: Site, first: date, last: date) -> list[tuple[str, str]]:
    files = history.kline_files("BTC", "1m", first, last)
    for i, (url, _) in enumerate(files):
        site.publish(url, [kline(T0 + 86400 * i), kline(T0 + 86400 * i + 60)])
    return files


def marker(path: Path) -> Path:
    return path.parent / (path.name + ".sha256ok")


def leftovers(dest: Path) -> list[Path]:
    return [p for p in dest.rglob("*") if p.name.endswith(".part")]


# --- file lists -------------------------------------------------------------------------------

def test_pair():
    assert history.pair("BTC") == "BTCUSDT"
    assert history.pair("sol") == "SOLUSDT"
    assert history.pair("ETHUSDT") == "ETHUSDT"
    for bad in ("", "BTC/USD", "../BTC", "B TC", "X" * 30, "BTC;rm"):
        with pytest.raises(ValueError):
            history.pair(bad)
    # an unknown symbol is refused, never turned into a name ("NONEUSDT", "7USDT")
    for bad in (None, 7, b"BTC", ["BTC"]):
        with pytest.raises(ValueError, match="symbol"):
            history.pair(bad)


def test_file_lists_name_files_by_the_utc_day_of_an_aware_time():
    """The site names files by UTC day. A time zone-aware time is converted to UTC first, so a
    Pacific evening on a DST switch day asks for the right (next) day's file."""
    la = ZoneInfo("America/Los_Angeles")
    spring = datetime(2025, 3, 9, 20, 0, tzinfo=la)          # PDT since 02:00 that day: 03:00 UTC on the 10th
    assert rels(history.kline_files("BTC", "1m", spring, spring)) == ["daily/klines/BTCUSDT/1m/BTCUSDT-1m-2025-03-10.zip"]
    fall = datetime(2025, 11, 2, 16, 30, tzinfo=la)          # PST again since 02:00: 00:30 UTC on the 3rd
    assert rels(history.metrics_files("BTC", fall, fall)) == ["daily/metrics/BTCUSDT/BTCUSDT-metrics-2025-11-03.zip"]
    before = datetime(2025, 11, 2, 15, 59, tzinfo=la)        # 23:59 UTC on the 2nd
    assert rels(history.metrics_files("BTC", before, before)) == ["daily/metrics/BTCUSDT/BTCUSDT-metrics-2025-11-02.zip"]
    naive = datetime(2025, 3, 9, 20, 0)                      # a naive time is taken as UTC already
    assert rels(history.kline_files("BTC", "1m", naive, naive)) == ["daily/klines/BTCUSDT/1m/BTCUSDT-1m-2025-03-09.zip"]
    assert history.backtest_files("BTC", spring, spring, 1) == history.backtest_files("BTC", date(2025, 3, 10),
                                                                                       date(2025, 3, 10), 1)


def test_kline_files_use_monthly_files_for_whole_months():
    assert history.kline_files("BTC", "1m", date(2025, 1, 1), date(2025, 3, 31)) == [
        (f"{BASE}/monthly/klines/BTCUSDT/1m/BTCUSDT-1m-2025-01.zip", "monthly/klines/BTCUSDT/1m/BTCUSDT-1m-2025-01.zip"),
        (f"{BASE}/monthly/klines/BTCUSDT/1m/BTCUSDT-1m-2025-02.zip", "monthly/klines/BTCUSDT/1m/BTCUSDT-1m-2025-02.zip"),
        (f"{BASE}/monthly/klines/BTCUSDT/1m/BTCUSDT-1m-2025-03.zip", "monthly/klines/BTCUSDT/1m/BTCUSDT-1m-2025-03.zip"),
    ]


def test_kline_files_split_the_leftover_days_into_daily_files():
    files = history.kline_files("BTC", "1m", date(2025, 1, 15), date(2025, 3, 2))
    r = rels(files)
    assert len(r) == 17 + 1 + 2
    assert r[0] == "daily/klines/BTCUSDT/1m/BTCUSDT-1m-2025-01-15.zip"
    assert r[16] == "daily/klines/BTCUSDT/1m/BTCUSDT-1m-2025-01-31.zip"
    assert r[17] == "monthly/klines/BTCUSDT/1m/BTCUSDT-1m-2025-02.zip"
    assert r[18:] == ["daily/klines/BTCUSDT/1m/BTCUSDT-1m-2025-03-01.zip",
                      "daily/klines/BTCUSDT/1m/BTCUSDT-1m-2025-03-02.zip"]
    assert all(url == f"{BASE}/{rel}" for url, rel in files)       # the relative path mirrors the url
    assert len(set(r)) == len(r)


def test_kline_files_leap_years():
    monthly = "monthly/klines/ETHUSDT/1m/ETHUSDT-1m-{}.zip"
    daily = "daily/klines/ETHUSDT/1m/ETHUSDT-1m-{}.zip"
    assert rels(history.kline_files("ETH", "1m", date(2024, 2, 1), date(2024, 2, 29))) == [monthly.format("2024-02")]
    feb = rels(history.kline_files("ETH", "1m", date(2024, 2, 1), date(2024, 2, 28)))   # the 29th is missing: not whole
    assert len(feb) == 28 and feb[-1] == daily.format("2024-02-28") and all(f.startswith("daily/") for f in feb)
    assert rels(history.kline_files("ETH", "1m", date(2023, 2, 1), date(2023, 2, 28))) == [monthly.format("2023-02")]
    assert rels(history.kline_files("ETH", "1m", date(2024, 2, 28), date(2024, 3, 1))) == [
        daily.format("2024-02-28"), daily.format("2024-02-29"), daily.format("2024-03-01")]
    assert rels(history.kline_files("ETH", "1m", date(2023, 2, 28), date(2023, 3, 1))) == [
        daily.format("2023-02-28"), daily.format("2023-03-01")]
    assert rels(history.kline_files("ETH", "1m", date(2000, 2, 1), date(2000, 2, 29))) == [monthly.format("2000-02")]
    assert rels(history.kline_files("ETH", "1m", date(2100, 2, 1), date(2100, 2, 28))) == [monthly.format("2100-02")]


def test_kline_files_single_days_and_year_edges():
    assert history.kline_files("SOL", "1m", date(2025, 1, 15), date(2025, 1, 15)) == [
        (f"{BASE}/daily/klines/SOLUSDT/1m/SOLUSDT-1m-2025-01-15.zip", "daily/klines/SOLUSDT/1m/SOLUSDT-1m-2025-01-15.zip")]
    # the first of a month alone is a day, not a month
    assert rels(history.kline_files("SOL", "1m", date(2025, 1, 1), date(2025, 1, 1))) == [
        "daily/klines/SOLUSDT/1m/SOLUSDT-1m-2025-01-01.zip"]
    assert rels(history.kline_files("SOL", "1m", date(2024, 12, 31), date(2025, 1, 1))) == [
        "daily/klines/SOLUSDT/1m/SOLUSDT-1m-2024-12-31.zip", "daily/klines/SOLUSDT/1m/SOLUSDT-1m-2025-01-01.zip"]
    year = rels(history.kline_files("SOL", "1m", date(2024, 1, 1), date(2024, 12, 31)))
    assert len(year) == 12 and all(f.startswith("monthly/") for f in year)
    assert year[0].endswith("-2024-01.zip") and year[-1].endswith("-2024-12.zip")
    assert rels(history.kline_files("SOL", "1m", date(2024, 12, 1), date(2025, 1, 31))) == [
        "monthly/klines/SOLUSDT/1m/SOLUSDT-1m-2024-12.zip", "monthly/klines/SOLUSDT/1m/SOLUSDT-1m-2025-01.zip"]


def test_file_lists_end_on_the_last_day_a_date_can_name():
    """9999-12-31 is a day a command line can pass: the lists must end on it rather than crash with
    OverflowError stepping past it, and an aware time whose UTC day no date can name is refused with
    ValueError, as 2 days before 0001-01-01 already is."""
    assert rels(history.kline_files("BTC", "1m", "9999-12-31", "9999-12-31")) == [
        "daily/klines/BTCUSDT/1m/BTCUSDT-1m-9999-12-31.zip"]
    assert rels(history.kline_files("BTC", "1m", "9999-11-30", "9999-12-31")) == [
        "daily/klines/BTCUSDT/1m/BTCUSDT-1m-9999-11-30.zip", "monthly/klines/BTCUSDT/1m/BTCUSDT-1m-9999-12.zip"]
    assert rels(history.funding_files("BTC", "9999-11-15", "9999-12-31")) == [
        "monthly/fundingRate/BTCUSDT/BTCUSDT-fundingRate-9999-11.zip",
        "monthly/fundingRate/BTCUSDT/BTCUSDT-fundingRate-9999-12.zip"]
    assert rels(history.metrics_files("BTC", "9999-12-31", "9999-12-31")) == [
        "daily/metrics/BTCUSDT/BTCUSDT-metrics-9999-12-31.zip"]
    files = rels(history.backtest_files("BTC", "9999-12-31", "9999-12-31", 60))
    assert files[0] == "daily/klines/BTCUSDT/1m/BTCUSDT-1m-9999-12-29.zip" and len(set(files)) == len(files)
    with pytest.raises(ValueError):                  # 0000-12-31 20:00 UTC
        history.kline_files("BTC", "1m", datetime(1, 1, 1, 1, tzinfo=timezone(timedelta(hours=5))), "2025-01-01")
    with pytest.raises(ValueError):                  # 10000-01-01 04:00 UTC
        history.metrics_files("BTC", "2025-01-01", datetime(9999, 12, 31, 23, tzinfo=timezone(timedelta(hours=-5))))


def test_kline_files_other_timeframes_and_bad_input():
    # the ISO strings a command line passes work as well as dates
    assert rels(history.kline_files("BTC", "1h", "2025-01-01", "2025-01-31")) == [
        "monthly/klines/BTCUSDT/1h/BTCUSDT-1h-2025-01.zip"]
    assert rels(history.kline_files("BTC", "1M", date(2025, 1, 1), date(2025, 1, 31))) == [
        "monthly/klines/BTCUSDT/1mo/BTCUSDT-1mo-2025-01.zip"]
    with pytest.raises(ValueError, match="after"):
        history.kline_files("BTC", "1m", date(2025, 2, 1), date(2025, 1, 31))
    with pytest.raises(ValueError, match="10m"):
        history.kline_files("BTC", "10m", date(2025, 1, 1), date(2025, 1, 2))     # Binance publishes no 10m
    for tf in ("../1m", "", "1m/../../x"):
        with pytest.raises(ValueError):
            history.kline_files("BTC", tf, date(2025, 1, 1), date(2025, 1, 2))
    with pytest.raises(ValueError, match="date"):
        history.kline_files("BTC", "1m", "yesterday", "2025-01-02")


def test_the_premium_index_lies_beside_the_klines():
    got = rels(history.premium_files("WIF", "1m", "2025-01-30", "2025-02-28"))
    assert got == ["daily/premiumIndexKlines/WIFUSDT/1m/WIFUSDT-1m-2025-01-30.zip",
                   "daily/premiumIndexKlines/WIFUSDT/1m/WIFUSDT-1m-2025-01-31.zip",
                   "monthly/premiumIndexKlines/WIFUSDT/1m/WIFUSDT-1m-2025-02.zip"]


def test_metrics_and_funding_files():
    assert history.metrics_files("BTC", date(2025, 1, 14), date(2025, 1, 15)) == [
        (f"{BASE}/daily/metrics/BTCUSDT/BTCUSDT-metrics-2025-01-14.zip", "daily/metrics/BTCUSDT/BTCUSDT-metrics-2025-01-14.zip"),
        (f"{BASE}/daily/metrics/BTCUSDT/BTCUSDT-metrics-2025-01-15.zip", "daily/metrics/BTCUSDT/BTCUSDT-metrics-2025-01-15.zip"),
    ]
    assert len(history.metrics_files("BTC", date(2024, 2, 1), date(2024, 2, 29))) == 29     # daily, even for whole months
    funding = history.funding_files("ETH", date(2025, 1, 20), date(2025, 3, 5))      # monthly, partial months included
    assert funding[0] == (f"{BASE}/monthly/fundingRate/ETHUSDT/ETHUSDT-fundingRate-2025-01.zip",
                          "monthly/fundingRate/ETHUSDT/ETHUSDT-fundingRate-2025-01.zip")
    assert rels(funding)[1:] == ["monthly/fundingRate/ETHUSDT/ETHUSDT-fundingRate-2025-02.zip",
                                 "monthly/fundingRate/ETHUSDT/ETHUSDT-fundingRate-2025-03.zip"]
    assert rels(history.funding_files("ETH", date(2024, 2, 29), date(2024, 2, 29))) == [
        "monthly/fundingRate/ETHUSDT/ETHUSDT-fundingRate-2024-02.zip"]
    assert rels(history.funding_files("ETH", date(2024, 12, 31), date(2025, 1, 1))) == [
        "monthly/fundingRate/ETHUSDT/ETHUSDT-fundingRate-2024-12.zip",
        "monthly/fundingRate/ETHUSDT/ETHUSDT-fundingRate-2025-01.zip"]
    with pytest.raises(ValueError):
        history.metrics_files("BTC", date(2025, 1, 2), date(2025, 1, 1))
    with pytest.raises(ValueError):
        history.funding_files("BTC", date(2025, 2, 2), date(2025, 1, 1))


# --- backtest file list -----------------------------------------------------------------------

def test_backtest_files_cover_each_input_over_its_own_window():
    start, end = date(2025, 3, 10), date(2025, 4, 30)
    files = history.backtest_files("BTC", start, end, 60)
    want = history.kline_files("BTC", "1m", date(2025, 3, 8), end)                  # [start - 2 days, end]
    for tf in SEED_TFS:
        want += history.kline_files("BTC", tf, date(2025, 1, 9), date(2025, 3, 9))  # [start - 60 days, start)
    want += history.kline_files("BTC", "1d", date(2020, 7, 14), end)                 # start - 1700 days .. end
    want += history.metrics_files("BTC", date(2025, 1, 9), end)                      # [start - 60 days, end]
    want += history.funding_files("BTC", date(2025, 1, 9), end)
    assert files == want
    r = rels(files)
    assert len(r) == len(set(r)) == 25 + 5 * 33 + 75 + 112 + 4
    assert all(url == f"{BASE}/{rel}" for url, rel in files)      # (url, relative path): ready for download()
    # the edges, spelled out
    assert r[0] == "daily/klines/BTCUSDT/1m/BTCUSDT-1m-2025-03-08.zip"
    assert r[24] == "monthly/klines/BTCUSDT/1m/BTCUSDT-1m-2025-04.zip"
    assert r[25] == "daily/klines/BTCUSDT/5m/BTCUSDT-5m-2025-01-09.zip"
    assert "daily/klines/BTCUSDT/4h/BTCUSDT-4h-2025-03-09.zip" in r          # the day before the start ...
    assert "daily/klines/BTCUSDT/4h/BTCUSDT-4h-2025-03-10.zip" not in r      # ... but not the start: half open
    assert "daily/klines/BTCUSDT/1d/BTCUSDT-1d-2020-07-14.zip" in r
    assert "daily/klines/BTCUSDT/1d/BTCUSDT-1d-2020-07-13.zip" not in r
    assert "monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2025-04.zip" in r
    assert r[-5] == "daily/metrics/BTCUSDT/BTCUSDT-metrics-2025-04-30.zip"
    assert r[-4:] == [f"monthly/fundingRate/BTCUSDT/BTCUSDT-fundingRate-2025-0{m}.zip" for m in (1, 2, 3, 4)]
    # nothing the backtester builds itself: 10m is resampled from 5m, 1w and 1M come from 1d
    assert not any(f"/{tf}/" in rel for rel in r for tf in ("10m", "1w", "1mo", "3m", "2h"))
    kinds = [rel.split("/")[3] if rel.split("/")[1] == "klines" else rel.split("/")[1] for rel in r]
    assert [k for i, k in enumerate(kinds) if i == 0 or k != kinds[i - 1]] == [
        "1m", "5m", "15m", "30m", "1h", "4h", "1d", "metrics", "fundingRate"]


def test_backtest_files_keep_the_monthly_and_daily_choice_of_the_file_lists():
    """A warmup that spans whole months is fetched as monthly files, exactly as kline_files picks them."""
    r = rels(history.backtest_files("ETH", date(2025, 3, 1), date(2025, 3, 31), 59))   # warmup 2025-01-01 .. 02-28
    for tf in SEED_TFS:
        assert [x for x in r if f"/{tf}/" in x] == [f"monthly/klines/ETHUSDT/{tf}/ETHUSDT-{tf}-2025-01.zip",
                                                    f"monthly/klines/ETHUSDT/{tf}/ETHUSDT-{tf}-2025-02.zip"]
    assert [x for x in r if "/1m/" in x] == ["daily/klines/ETHUSDT/1m/ETHUSDT-1m-2025-02-27.zip",
                                            "daily/klines/ETHUSDT/1m/ETHUSDT-1m-2025-02-28.zip",
                                            "monthly/klines/ETHUSDT/1m/ETHUSDT-1m-2025-03.zip"]
    assert len([x for x in r if "/metrics/" in x]) == 31 + 28 + 31        # metrics are daily only
    assert [x for x in r if "fundingRate" in x] == [
        f"monthly/fundingRate/ETHUSDT/ETHUSDT-fundingRate-2025-0{m}.zip" for m in (1, 2, 3)]


def test_backtest_files_are_built_from_the_file_lists_and_drop_duplicates_in_order(monkeypatch):
    calls = []

    def klines(symbol, tf, start, end):
        calls.append((symbol, tf, start, end))
        return [("u-shared", "shared"), (f"u-{tf}", tf)]

    def metrics(symbol, start, end):
        calls.append((symbol, "metrics", start, end))
        return [("u-1m", "1m"), ("u-metrics", "metrics")]

    def funding(symbol, start, end):
        calls.append((symbol, "funding", start, end))
        return [("u-funding", "funding"), ("u-shared", "shared")]

    monkeypatch.setattr(history, "kline_files", klines)
    monkeypatch.setattr(history, "metrics_files", metrics)
    monkeypatch.setattr(history, "funding_files", funding)
    got = history.backtest_files("ETH", date(2025, 3, 1), date(2025, 3, 31), 59)
    assert got == [("u-shared", "shared"), ("u-1m", "1m")] + [(f"u-{tf}", tf) for tf in SEED_TFS] + [
        ("u-1d", "1d"), ("u-metrics", "metrics"), ("u-funding", "funding")]
    warm, before = date(2025, 1, 1), date(2025, 2, 28)
    assert calls == [("ETH", "1m", date(2025, 2, 27), date(2025, 3, 31))] + [
        ("ETH", tf, warm, before) for tf in SEED_TFS] + [
        ("ETH", "1d", date(2020, 7, 5), date(2025, 3, 31)),
        ("ETH", "metrics", warm, date(2025, 3, 31)),
        ("ETH", "funding", warm, date(2025, 3, 31))]


def test_backtest_files_warmup_edges():
    one = rels(history.backtest_files("SOL", date(2025, 3, 10), date(2025, 3, 10), 1))   # a one-day backtest
    for tf in SEED_TFS:
        assert [x for x in one if f"/{tf}/" in x] == [f"daily/klines/SOLUSDT/{tf}/SOLUSDT-{tf}-2025-03-09.zip"]
    assert [x for x in one if "/1m/" in x] == [f"daily/klines/SOLUSDT/1m/SOLUSDT-1m-2025-03-{d:02d}.zip"
                                              for d in (8, 9, 10)]
    assert [x for x in one if "/metrics/" in x] == [f"daily/metrics/SOLUSDT/SOLUSDT-metrics-2025-03-{d:02d}.zip"
                                                   for d in (9, 10)]
    assert [x for x in one if "fundingRate" in x] == ["monthly/fundingRate/SOLUSDT/SOLUSDT-fundingRate-2025-03.zip"]
    # no warmup: nothing to seed from the 5m..4h files, metrics and funding from the start
    none = rels(history.backtest_files("SOL", date(2025, 3, 10), date(2025, 3, 10), 0))
    assert not any(f"/{tf}/" in x for x in none for tf in SEED_TFS)
    assert [x for x in none if "/metrics/" in x] == ["daily/metrics/SOLUSDT/SOLUSDT-metrics-2025-03-10.zip"]
    assert [x for x in none if "/1m/" in x] == [x for x in one if "/1m/" in x]
    assert [x for x in none if "/1d/" in x] == [x for x in one if "/1d/" in x]
    assert none[-1] == "monthly/fundingRate/SOLUSDT/SOLUSDT-fundingRate-2025-03.zip"


def test_backtest_files_refuse_bad_input():
    good = (date(2025, 3, 10), date(2025, 3, 12))
    # ISO strings, as a command line passes them, work like dates
    assert history.backtest_files("BTC", "2025-03-10", "2025-03-12", 60) == history.backtest_files("BTC", *good, 60)
    with pytest.raises(ValueError, match="after"):
        history.backtest_files("BTC", date(2025, 3, 12), date(2025, 3, 10), 60)
    for bad in (-1, 2.5, 60.0, True, None, "60"):
        with pytest.raises(ValueError, match="warmup"):
            history.backtest_files("BTC", *good, bad)
    with pytest.raises(ValueError):
        history.backtest_files("BTC", *good, 10**9)                 # before any date: a plain error, not OverflowError
    with pytest.raises(ValueError):
        history.backtest_files("BTC", date(1, 1, 5), date(1, 1, 6), 1)   # 1700 days before the year 1
    for symbol in (None, "", "BTC/USD", "../BTC"):
        with pytest.raises(ValueError):
            history.backtest_files(symbol, *good, 60)
    for day in (None, "soon", 1741564800):
        with pytest.raises(ValueError, match="date"):
            history.backtest_files("BTC", day, date(2025, 3, 12), 60)


# --- download ---------------------------------------------------------------------------------

def test_download_verifies_each_file_and_writes_it_under_dest(tmp_path):
    site = Site(tmp_path)
    files = publish_days(site, date(2025, 1, 15), date(2025, 1, 16))
    dest = tmp_path / "hist"
    got = fetch(site, files, dest)
    assert got == [dest / rel for _, rel in files]
    for (url, _), path in zip(files, got):
        assert path.read_bytes() == site.files[url]
        assert marker(path).read_text(encoding="ascii").strip() == sha(site.files[url])
    assert got.fetched == got and got.present == [] and got.missing == [] and got.failed == []
    assert sorted(site.calls) == sorted([u for u, _ in files] + [u + ".CHECKSUM" for u, _ in files])
    assert leftovers(dest) == []


def test_download_deletes_a_file_whose_checksum_does_not_match(tmp_path, caplog):
    site = Site(tmp_path)
    files = publish_days(site, date(2025, 1, 15), date(2025, 1, 16))
    site.publish(files[0][0], [kline(T0)], checksum=sha(b"some other file"))
    dest = tmp_path / "hist"
    with caplog.at_level(logging.WARNING, logger="ctmc.perps.history"):
        got = fetch(site, files, dest)
    assert got == [dest / files[1][1]]
    assert got.failed == [files[0][1]]
    assert not (dest / files[0][1]).exists() and not marker(dest / files[0][1]).exists()
    assert files[0][1] in caplog.text and "checksum" in caplog.text
    assert leftovers(dest) == []


def test_download_skips_files_already_verified_and_catches_a_changed_one(tmp_path):
    site = Site(tmp_path)
    files = publish_days(site, date(2025, 1, 15), date(2025, 1, 16))
    dest = tmp_path / "hist"
    first = fetch(site, files, dest)
    site.calls.clear()
    again = fetch(site, files, dest)
    assert again == first and again.present == first and again.fetched == []
    assert site.calls == []                                    # the markers answer: no network at all
    # a file truncated since it was verified no longer matches its marker: fetched again
    (dest / files[0][1]).write_bytes(b"truncated")
    third = fetch(site, files, dest)
    assert third == first and third.fetched == [dest / files[0][1]] and third.present == [dest / files[1][1]]
    assert (dest / files[0][1]).read_bytes() == site.files[files[0][0]]
    assert sorted(site.calls) == sorted([files[0][0], files[0][0] + ".CHECKSUM"])


def test_download_checks_a_file_without_marker_against_the_published_checksum(tmp_path):
    site = Site(tmp_path)
    (url, rel), = publish_days(site, date(2025, 1, 15), date(2025, 1, 15))
    dest = tmp_path / "hist"
    path = dest / rel
    path.parent.mkdir(parents=True)
    path.write_bytes(site.files[url])                          # put there by hand, or by verify=False
    got = fetch(site, [(url, rel)], dest)
    assert got == [path] and got.present == [path]
    assert site.calls == [url + ".CHECKSUM"]                   # checked, not downloaded again
    assert marker(path).read_text(encoding="ascii").strip() == sha(site.files[url])


def test_download_skips_and_reports_files_not_published_yet(tmp_path, caplog):
    site = Site(tmp_path)
    files = history.kline_files("BTC", "1m", date(2025, 1, 15), date(2025, 1, 17))
    site.publish(files[0][0], [kline(T0)])
    site.publish(files[1][0], [kline(T0 + 86400)])
    del site.files[files[1][0]]                                # the checksum is up, the zip not yet
    dest = tmp_path / "hist"
    with caplog.at_level(logging.WARNING, logger="ctmc.perps.history"):
        got = fetch(site, files, dest)
    assert got == [dest / files[0][1]]
    assert got.missing == [files[1][1], files[2][1]] and got.failed == []
    assert "not published" in caplog.text and files[2][1] in caplog.text
    assert not (dest / files[1][1]).exists() and leftovers(dest) == []
    assert files[2][0] not in site.calls                       # no checksum, so the zip is not even asked for


@pytest.mark.parametrize("verify", [True, False])
def test_download_reports_files_from_before_a_listing_as_missing(tmp_path, verify):
    """backtest_files reaches 1700 days back and guesses no listing date: the site answers 404 for
    every file older than the symbol, and download() lists those as missing instead of failing."""
    site = Site(tmp_path)
    files = history.backtest_files("SOL", date(2025, 1, 15), date(2025, 1, 16), 2)
    listed = date(2023, 6, 1)                                  # a made-up listing day
    early = [rel for _, rel in files if first_day(rel) < listed]
    assert early[0] == "daily/klines/SOLUSDT/1d/SOLUSDT-1d-2020-05-21.zip"
    assert early[-1] == "monthly/klines/SOLUSDT/1d/SOLUSDT-1d-2023-05.zip"
    for url, rel in files:
        if first_day(rel) >= listed:
            site.publish(url, [kline(T0)])
    dest = tmp_path / "hist"
    got = fetch(site, files, dest, verify=verify)
    assert got.missing == early and got.failed == []
    assert got == [dest / rel for _, rel in files if rel not in early]
    assert got.fetched == got and leftovers(dest) == []
    assert not any((dest / rel).exists() for rel in early)


@pytest.mark.parametrize("status", [500, 503, 403, 429])
def test_download_raises_a_plain_error_on_other_http_answers(tmp_path, status):
    site = Site(tmp_path)
    files = publish_days(site, date(2025, 1, 15), date(2025, 1, 18))
    site.forced[files[2][0]] = status
    dest = tmp_path / "hist"
    with pytest.raises(history.HistoryError, match=f"HTTP {status}") as err:
        fetch(site, files, dest)
    assert files[2][1] in str(err.value)
    assert not (dest / files[2][1]).exists() and leftovers(dest) == []


def test_download_raises_when_the_checksum_request_fails(tmp_path):
    site = Site(tmp_path)
    (url, rel), = publish_days(site, date(2025, 1, 15), date(2025, 1, 15))
    site.forced[url + ".CHECKSUM"] = 502
    with pytest.raises(history.HistoryError, match="HTTP 502"):
        fetch(site, [(url, rel)], tmp_path / "hist")
    assert url not in site.calls


def test_download_turns_network_failures_into_a_plain_error(tmp_path):
    site = Site(tmp_path)
    (url, rel), = publish_days(site, date(2025, 1, 15), date(2025, 1, 15))

    def refuse(request):
        raise httpx.ConnectError("connection refused", request=request)
    site.forced[url + ".CHECKSUM"] = refuse
    with pytest.raises(history.HistoryError, match="could not download") as err:
        fetch(site, [(url, rel)], tmp_path / "hist")
    assert rel in str(err.value)


class BrokenStream(httpx.AsyncByteStream):
    """A body that stops half way, like a dropped connection."""

    async def __aiter__(self):
        yield b"PK\x03\x04 the first part of a zip"
        raise httpx.ReadError("connection reset by peer")


def test_download_never_leaves_a_partial_file(tmp_path):
    site = Site(tmp_path)
    (url, rel), = publish_days(site, date(2025, 1, 15), date(2025, 1, 15))
    site.forced[url] = lambda request: httpx.Response(200, stream=BrokenStream())
    dest = tmp_path / "hist"
    with pytest.raises(history.HistoryError, match="could not download"):
        fetch(site, [(url, rel)], dest)
    assert not (dest / rel).exists() and leftovers(dest) == []


def test_download_refuses_a_file_far_larger_than_any_real_one(tmp_path, monkeypatch):
    site = Site(tmp_path)
    (url, rel), = publish_days(site, date(2025, 1, 15), date(2025, 1, 15))
    monkeypatch.setattr(history, "MAX_FILE_BYTES", 64)
    dest = tmp_path / "hist"
    with pytest.raises(history.HistoryError, match="larger"):
        fetch(site, [(url, rel)], dest)
    assert not (dest / rel).exists() and leftovers(dest) == []


def test_download_without_verify_fetches_no_checksums(tmp_path):
    site = Site(tmp_path)
    files = publish_days(site, date(2025, 1, 15), date(2025, 1, 16))
    dest = tmp_path / "hist"
    got = fetch(site, files, dest, verify=False)
    assert got == [dest / rel for _, rel in files]
    assert sorted(site.calls) == sorted(u for u, _ in files)
    assert not any(marker(p).exists() for p in got)
    site.calls.clear()
    assert fetch(site, files, dest, verify=False) == got and site.calls == []   # what is there is kept


def test_download_runs_at_most_four_requests_at_once(tmp_path):
    site = Site(tmp_path)
    files = publish_days(site, date(2025, 1, 1), date(2025, 1, 12))       # 12 daily files
    got = fetch(site, files, tmp_path / "hist")
    assert len(got) == 12
    assert 2 <= site.peak <= 4


def test_download_refuses_paths_outside_dest_and_plain_http(tmp_path):
    site = Site(tmp_path)
    dest = tmp_path / "hist"
    for rel in ("../escape.zip", "/etc/escape.zip", "a/../../b.zip", "", "a/\x00b.zip", "C:/escape.zip", "c:escape.zip"):
        with pytest.raises(ValueError):
            fetch(site, [(f"{BASE}/x.zip", rel)], dest)
    with pytest.raises(ValueError, match="https"):
        fetch(site, [("http://data.binance.vision/x.zip", "x.zip")], dest)
    assert site.calls == [] and not dest.exists()


def test_download_of_nothing_is_empty(tmp_path):
    got = fetch(Site(tmp_path), [], tmp_path / "hist")
    assert got == [] and got.missing == []


@pytest.mark.parametrize("verify", [True, False])
def test_download_can_be_told_that_files_may_not_exist(tmp_path, caplog, verify):
    """A caller that only asks whether a file is out yet gets the same answer without a warning for each."""
    site = Site(tmp_path)
    files = history.kline_files("BTC", "1m", date(2025, 1, 15), date(2025, 1, 16))
    site.publish(files[0][0], [kline(T0)])
    got = fetch(site, files, tmp_path / "data", verify=verify, may_be_missing=True)
    assert [p.name for p in got] == ["BTCUSDT-1m-2025-01-15.zip"] and got.missing == [files[1][1]]
    assert [r for r in caplog.records if r.levelname == "WARNING"] == []


# --- readers ----------------------------------------------------------------------------------

def test_read_klines_without_header(tmp_path):
    path = write_zip(tmp_path / "BTCUSDT-1m-2025-01-15.zip", "\n".join([
        kline(T0),
        kline(T0 + 60, o=100.5, h=102.0, l=100.0, c=101.5, v=12.5, n=50, buy=7.25),
    ]) + "\n")
    bars = history.read_klines([path])
    assert bars == [Bar(T0, 100.0, 101.0, 99.0, 100.5, 10.0, 4.0, 42, True, SRC),
                    Bar(T0 + 60, 100.5, 102.0, 100.0, 101.5, 12.5, 7.25, 50, True, SRC)]
    assert all(type(b.t) is int for b in bars)
    assert isinstance(bars, history.ReadResult)
    assert bars.files == 1 and bars.malformed == 0 and bars.duplicates == 0 and bars.bad_files == 0


def test_read_klines_with_header_and_microsecond_times(tmp_path):
    path = write_zip(tmp_path / "BTCUSDT-1m-2025-01.zip", "\n".join([
        KLINE_HEADER,
        kline(T0, unit=1_000_000),
        kline(T0 + 60, unit=1_000_000),
    ]))                                                       # no newline after the last row either
    bars = history.read_klines([path])
    assert [b.t for b in bars] == [T0, T0 + 60]
    assert bars.malformed == 0
    assert all(b.src == SRC and b.closed for b in bars)


def test_read_klines_aligns_open_times_to_the_minute(tmp_path):
    row = kline(T0).split(",")
    row[0] = str(T0 * 1000 + 1234)                            # 1.234 s past the minute
    bars = history.read_klines([write_zip(tmp_path / "a.zip", ",".join(row))])
    assert [b.t for b in bars] == [T0]


def test_read_klines_sorts_and_keeps_the_last_copy_of_a_duplicate(tmp_path):
    a = write_zip(tmp_path / "a.zip", "\n".join([
        kline(T0 + 120, c=99.5),
        kline(T0, c=100.0),
        kline(T0 + 60, c=100.25),
        kline(T0, c=100.75),                                  # same minute again: this copy wins over the first
    ]))
    b = write_zip(tmp_path / "b.zip", kline(T0 + 60, c=101.0))   # read after a: wins over a's copy
    bars = history.read_klines([a, b])
    assert [b.t for b in bars] == [T0, T0 + 60, T0 + 120]
    assert [b.c for b in bars] == [100.75, 101.0, 99.5]
    assert bars.duplicates == 2 and bars.files == 2


def test_read_klines_skips_malformed_rows_and_never_invents_flow(tmp_path, caplog):
    rows = [
        kline(T0),
        "garbage,row",                                        # too few columns
        "not-a-time,1,2,3,4,5,6,7,8,9,10,11",                 # a second header is not allowed
        kline(T0 + 60, h=98.0),                               # high below open and close
        kline(T0 + 120, o=float("nan")),                      # nan price
        kline(T0 + 180, v=-1.0),                              # negative volume
        kline(T0 + 240, o=0.0, l=0.0),                        # zero price
        kline(60),                                            # 1970: not a real open time
        "9" * 10_000,                                         # an absurdly long line
        "",                                                   # a blank line is not a row
        kline(T0 + 300),
        kline(T0 + 360, v=5.0, buy=6.0),                      # taker buys above the volume: flow unknown
        kline(T0 + 420, n="many"),                            # trade count not a number: unknown
    ]
    with caplog.at_level(logging.WARNING, logger="ctmc.perps.history"):
        bars = history.read_klines([write_zip(tmp_path / "BTCUSDT-1m-2025-01-15.zip", "\n".join(rows))])
    assert [b.t for b in bars] == [T0, T0 + 300, T0 + 360, T0 + 420]
    assert bars.malformed == 8
    assert bars[2].buy_v is None and bars[2].v == 5.0 and bars[2].n == 42
    assert bars[3].n is None and bars[3].buy_v == 4.0
    assert "malformed" in caplog.text


def test_read_klines_survives_unreadable_files(tmp_path, caplog):
    broken = tmp_path / "broken.zip"
    broken.write_bytes(b"this is not a zip file")
    empty = tmp_path / "empty.zip"
    with zipfile.ZipFile(empty, "w"):
        pass                                                  # a zip with no CSV inside
    good = write_zip(tmp_path / "good.zip", kline(T0))
    with caplog.at_level(logging.WARNING, logger="ctmc.perps.history"):
        bars = history.read_klines([broken, tmp_path / "missing.zip", empty, good])
    assert bars == [Bar(T0, 100.0, 101.0, 99.0, 100.5, 10.0, 4.0, 42, True, SRC)]
    assert bars.bad_files == 3 and bars.files == 1
    assert "broken.zip" in caplog.text


def test_read_klines_reads_plain_csv_and_nothing(tmp_path):
    plain = tmp_path / "BTCUSDT-1m-2025-01-15.csv"
    plain.write_text(KLINE_HEADER + "\n" + kline(T0) + "\n", encoding="utf-8")
    bars = history.read_klines([plain])
    assert [b.t for b in bars] == [T0] and bars[0].src == SRC
    nothing = history.read_klines([])
    assert nothing == [] and nothing.files == 0 and isinstance(nothing, history.ReadResult)


def test_read_metrics(tmp_path):
    text = "\n".join([
        METRICS_HEADER,
        "2025-01-15 00:10:00,BTCUSDT,80010.5,7600000000.0,1.1,1.2,1.3,0.9",
        "2025-01-15 00:05:00,BTCUSDT,80000.25,7590000000.0,1.1,1.2,1.3,0.9",
        "2025-01-15 00:10:00,BTCUSDT,80020.75,7610000000.0,1.1,1.2,1.3,0.9",   # same time again: the last copy wins
        "yesterday,BTCUSDT,1,1,1,1,1,1",                                         # not a time
        "2025-01-15 00:15:00,BTCUSDT,lots,1,1,1,1,1",                            # open interest not a number
        "2025-01-15 00:20:00,BTCUSDT,0,0,1,1,1,1",                               # zero is not an open interest
        "2025-01-15 00:25:00,BTCUSDT,nan,1,1,1,1,1",
        "2025-01-15 00:30:00",                                                    # cut short
    ])
    rows = history.read_metrics([write_zip(tmp_path / "BTCUSDT-metrics-2025-01-15.zip", text)])
    # each row is known one 5-minute period after its create_time: 00:05 -> 00:10, 00:10 -> 00:15
    assert rows == [(T0 + 600.0, 80000.25), (T0 + 900.0, 80020.75)]
    assert all(isinstance(ts, float) and isinstance(oi, float) for ts, oi in rows)
    assert rows.malformed == 5 and rows.duplicates == 1


def test_read_metrics_follows_the_header_columns(tmp_path):
    text = "symbol,sum_open_interest,create_time\nBTCUSDT,81000.5,2025-01-15 00:05:00\n"
    rows = history.read_metrics([write_zip(tmp_path / "m.zip", text)])
    assert rows == [(T0 + 600.0, 81000.5)]


def test_read_metrics_returns_the_time_each_row_became_known(tmp_path):
    """known_at = create_time + 300 s (one period later) whatever form the time takes, so a backtest
    never uses open interest before it is known to have existed (spec 6.16, VERIFY)."""
    assert history.METRICS_KNOWN_AFTER_S == 300
    text = "\n".join([
        METRICS_HEADER,
        "2025-01-15 23:55:00,BTCUSDT,80000.5,1,1,1,1,1",       # the day's last row is known at midnight, the next day
        f"{(T0 + 300) * 1000},BTCUSDT,80001.5,1,1,1,1,1",    # epoch milliseconds
        f"{T0 + 600},BTCUSDT,80002.5,1,1,1,1,1",             # epoch seconds
        "2025-01-15T00:15:00,BTCUSDT,80003.5,1,1,1,1,1",     # ISO with a T
        "2025-01-15 00:00:00,BTCUSDT,80004.5,1,1,1,1,1",     # the first row of the day: known at 00:05, not 00:00
    ])
    rows = history.read_metrics([write_zip(tmp_path / "BTCUSDT-metrics-2025-01-15.zip", text)])
    assert rows == [(T0 + 300.0, 80004.5), (T0 + 600.0, 80001.5), (T0 + 900.0, 80002.5), (T0 + 1200.0, 80003.5),
                    (T0 + 86400.0, 80000.5)]
    assert all(type(ts) is float for ts, _ in rows) and rows.malformed == 0
    # two stamps of one instant are one row: the copy read last wins, as before
    same = "\n".join([METRICS_HEADER, "2025-01-15 00:05:00,BTCUSDT,1.5,1,1,1,1,1", f"{T0 + 300},BTCUSDT,2.5,1,1,1,1,1"])
    rows = history.read_metrics([write_zip(tmp_path / "same.zip", same)])
    assert rows == [(T0 + 600.0, 2.5)] and rows.duplicates == 1


def test_read_metrics_reads_create_time_as_utc_whatever_the_local_time_zone(tmp_path):
    """create_time has no zone and is UTC: a machine set to Pacific time, on both DST switch days,
    must read the same instants (the two 01:55s of 2 November stay an hour apart)."""
    if not hasattr(time, "tzset"):
        pytest.skip("needs time.tzset")
    text = "\n".join([
        METRICS_HEADER,
        "2025-03-09 09:55:00,BTCUSDT,1.5,1,1,1,1,1",     # 01:55 PST, just before the clocks jump
        "2025-03-09 10:00:00,BTCUSDT,2.5,1,1,1,1,1",     # 03:00 PDT: 02:00-03:00 Pacific never existed
        "2025-11-02 08:55:00,BTCUSDT,3.5,1,1,1,1,1",     # 01:55 PDT, the first of two
        "2025-11-02 09:55:00,BTCUSDT,4.5,1,1,1,1,1",     # 01:55 PST, the second
    ])
    path = write_zip(tmp_path / "m.zip", text)
    old = os.environ.get("TZ")
    os.environ["TZ"] = "America/Los_Angeles"
    time.tzset()
    try:
        rows = history.read_metrics([path])
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        time.tzset()

    def utc(*parts) -> float:
        return datetime(*parts, tzinfo=timezone.utc).timestamp() + 300

    assert rows == [(utc(2025, 3, 9, 9, 55), 1.5), (utc(2025, 3, 9, 10, 0), 2.5),
                    (utc(2025, 11, 2, 8, 55), 3.5), (utc(2025, 11, 2, 9, 55), 4.5)]


def test_read_funding(tmp_path):
    text = "\n".join([
        FUNDING_HEADER,
        f"{(T0 + 28800) * 1000},8,-0.00005000",
        f"{T0 * 1000},8,0.00010000",
        f"{(T0 + 57600) * 1000 + 5},4,0",                       # 5 ms late, a 4-hour interval, a zero rate (all real)
        f"{(T0 + 28800) * 1000},8,-0.00002500",                 # same time again: the last copy wins
        f"{(T0 + 86400) * 1_000_000},8,0.0001",                  # microseconds
        "soon,8,0.0001",                                         # not a time
        f"{T0 * 1000 + 1},0,0.0001",                             # zero-hour interval
        f"{T0 * 1000 + 2},8,nan",                                # rate not a number
        f"{T0 * 1000 + 3},8,lots",
        f"{T0 * 1000 + 4},8,5",                                  # 500% per interval is not a funding rate
    ])
    rows = history.read_funding([write_zip(tmp_path / "BTCUSDT-fundingRate-2025-01.zip", text)])
    assert list(rows) == [(float(T0), 0.0001, 8.0), (T0 + 28800.0, -0.000025, 8.0), (T0 + 57600.0, 0.0, 4.0),
                          (T0 + 86400.0, 0.0001, 8.0)]
    late = rows[2]                                           # 5 ms late in the file: the settlement second itself
    assert late[0] == T0 + 57600 and type(late[0]) is float and late[1:] == (0.0, 4.0)
    assert rows.malformed == 5 and rows.duplicates == 1


def test_readers_count_absurd_numbers_as_rows_not_crashes(tmp_path):
    """A file is untrusted input: a 400-digit time or a digit int() refuses ("²") is one malformed
    row, never a crash and never a reason to drop the good rows beside it."""
    huge = "9" * 400
    metrics = write_zip(tmp_path / "m.zip", "\n".join([
        METRICS_HEADER,
        "2025-01-15 00:05:00,BTCUSDT,80000.25,1,1,1,1,1",
        f"{huge},BTCUSDT,80000.25,1,1,1,1,1",
        "\u00b2,BTCUSDT,80000.25,1,1,1,1,1",                      # superscript two: isdigit() yet not a number
        f"2025-01-15 00:10:00,BTCUSDT,{huge},1,1,1,1,1",        # 1e400 open interest is not finite
    ]))
    rows = history.read_metrics([metrics])
    assert rows == [(T0 + 600.0, 80000.25)] and rows.malformed == 3 and rows.bad_files == 0
    funding = write_zip(tmp_path / "f.zip", "\n".join([
        FUNDING_HEADER,
        f"{T0 * 1000},8,0.0001",
        f"{huge},8,0.0001",
        f"{T0 * 1000 + 1},{huge},0.0001",
        f"-{T0 * 1000},8,0.0001",
    ]))
    rows = history.read_funding([funding])
    assert rows == [(float(T0), 0.0001, 8.0)] and rows.malformed == 3 and rows.bad_files == 0
    klines = write_zip(tmp_path / "k.zip", "\n".join([kline(T0), ",".join([huge] + kline(T0 + 60).split(",")[1:])]))
    bars = history.read_klines([klines])
    assert [b.t for b in bars] == [T0] and bars.malformed == 1 and bars.bad_files == 0


@pytest.mark.parametrize("how, raised", [("deflate", zlib.error), ("lzma", lzma.LZMAError),
                                         ("encrypted", RuntimeError), ("method", NotImplementedError)])
def test_readers_count_a_damaged_zip_as_a_bad_file_instead_of_crashing(tmp_path, caplog, how, raised):
    """zipfile lets these errors through for a zip it can open but not read. One damaged file is one
    bad file: it never stops a backtest from reading every other file (spec rule 3)."""
    kl = damaged_zip(tmp_path / "BTCUSDT-1m-2025-01-15.zip", "\n".join(kline(T0 + 60 * i) for i in range(30)), how)
    with zipfile.ZipFile(kl) as zf, pytest.raises(raised):
        zf.read(zf.infolist()[0])                             # the damage is what this test says it is
    good = write_zip(tmp_path / "BTCUSDT-1m-2025-01-16.zip", kline(T0 + 86400))
    with caplog.at_level(logging.WARNING, logger="ctmc.perps.history"):
        bars = history.read_klines([kl, good])
        streamed = list(history.iter_klines([kl, good]))
    assert [b.t for b in bars] == [T0 + 86400] and bars.bad_files == 1 and bars.files == 1
    assert streamed == list(bars)
    assert kl.name in caplog.text
    metrics = damaged_zip(tmp_path / "BTCUSDT-metrics-2025-01-15.zip",
                          METRICS_HEADER + "\n2025-01-15 00:05:00,BTCUSDT,80000.25,1,1,1,1,1\n", how)
    rows = history.read_metrics([metrics])
    assert rows == [] and rows.bad_files == 1 and rows.files == 0
    funding = damaged_zip(tmp_path / "BTCUSDT-fundingRate-2025-01.zip", f"{FUNDING_HEADER}\n{T0 * 1000},8,0.0001\n", how)
    rows = history.read_funding([funding])
    assert rows == [] and rows.bad_files == 1 and rows.files == 0


def test_read_warnings_show_untrusted_text_without_control_characters(tmp_path, caplog, monkeypatch):
    """The names inside a zip are untrusted text that reaches the log through an error message. A
    warning carries them without control characters (a newline could forge a log line) and cut
    short, never kilobytes of name."""
    crc = tmp_path / "BTCUSDT-1m-2025-01-15.zip"
    with zipfile.ZipFile(crc, "w") as zf:
        zf.writestr("z" * 3000 + ".csv", kline(T0))
    raw = bytearray(crc.read_bytes())
    for offset in (14, raw.rfind(b"PK\x01\x02") + 16):       # the CRC-32 in both headers: "Bad CRC-32 for file ..."
        raw[offset] ^= 0xFF
    crc.write_bytes(bytes(raw))
    big = tmp_path / "BTCUSDT-1m-2025-01-16.zip"
    with zipfile.ZipFile(big, "w") as zf:
        zf.writestr("x\n2025-01-01 WARNING a forged line\x1b[2J" + "y" * 3000 + ".csv", kline(T0 + 86400))
    with caplog.at_level(logging.WARNING, logger="ctmc.perps.history"):
        assert history.read_klines([crc]).bad_files == 1
        monkeypatch.setattr(history, "MAX_CSV_BYTES", 10)     # big's CSV is now "too large to be real"
        assert history.read_klines([big]).bad_files == 1
        assert list(history.iter_klines([crc, big])) == []
    messages = [record.getMessage() for record in caplog.records]
    assert sum(crc.name in m for m in messages) == 2 and sum(big.name in m for m in messages) == 2
    for m in messages:
        assert m.isprintable() and len(m) <= 400, m[:120]


# --- streaming reader -------------------------------------------------------------------------

def test_iter_klines_streams_bars_in_time_order_across_files_sorted_by_period(tmp_path):
    month = write_zip(tmp_path / "monthly" / "BTCUSDT-1m-2025-01.zip",
                      "\n".join([kline(T0 + 60), kline(JAN1), kline(T0)]))          # out of order inside the file
    feb1 = write_zip(tmp_path / "daily" / "BTCUSDT-1m-2025-02-01.zip", "\n".join([kline(FEB1), kline(FEB1 + 60)]))
    feb2 = write_zip(tmp_path / "daily" / "BTCUSDT-1m-2025-02-02.zip", kline(FEB1 + 86400))
    want = [JAN1, T0, T0 + 60, FEB1, FEB1 + 60, FEB1 + 86400]
    for order in ([month, feb1, feb2], [feb2, feb1, month], [feb1, month, str(feb2)]):
        bars = list(history.iter_klines(order))
        assert [b.t for b in bars] == want
        assert all(isinstance(b, Bar) and b.src == SRC and b.closed for b in bars)
    # a directory listing puts daily/ before monthly/: the periods in the names decide, not the listing
    assert [b.t for b in history.iter_klines(sorted(tmp_path.rglob("*.zip")))] == want
    stream = history.iter_klines([month])
    assert iter(stream) is stream                                           # an iterator, not a list


def test_iter_klines_equals_read_klines_on_overlapping_files(tmp_path):
    jan31 = FEB1 - 60                                                        # 2025-01-31 23:59
    month = write_zip(tmp_path / "BTCUSDT-1m-2025-01.zip", "\n".join([
        KLINE_HEADER,
        kline(JAN1, c=100.0), kline(JAN1, c=100.25),     # one minute twice in one file: the later copy wins in both
        kline(T0 + 60, c=101.0), kline(T0), "garbage,row", kline(jan31),
    ]))
    day01 = write_zip(tmp_path / "BTCUSDT-1m-2025-01-01.zip", kline(JAN1, c=100.25))   # days that overlap the
    day15 = write_zip(tmp_path / "BTCUSDT-1m-2025-01-15.zip",                          # month, holding the same
                      "\n".join([kline(T0), kline(T0 + 60, c=101.0)]))                 # bars as the month does
    day31 = write_zip(tmp_path / "BTCUSDT-1m-2025-01-31.zip", kline(jan31))
    feb = write_zip(tmp_path / "BTCUSDT-1m-2025-02-01.zip", "\n".join([kline(FEB1), kline(FEB1 + 60, h=98.0)]))
    broken = tmp_path / "BTCUSDT-1m-2025-02-02.zip"
    broken.write_bytes(b"not a zip at all")
    plain = tmp_path / "BTCUSDT-1m-2025-02-03.csv"
    plain.write_text(KLINE_HEADER + "\n" + kline(FEB1 + 2 * 86400) + "\n", encoding="utf-8")
    absent = tmp_path / "BTCUSDT-1m-2025-02-04.zip"
    micro = write_zip(tmp_path / "BTCUSDT-1m-2025-02-05.zip",                        # newer files stamp in µs
                      "\n".join([KLINE_HEADER, kline(FEB1 + 4 * 86400, unit=1_000_000)]))
    paths = [month, day01, day15, day31, feb, broken, plain, absent, micro]
    rng = random.Random(7)
    for _ in range(6):
        order = paths[:]
        rng.shuffle(order)
        assert list(history.iter_klines(order)) == list(history.read_klines(order))
    got = list(history.iter_klines(paths))
    assert [b.t for b in got] == [JAN1, T0, T0 + 60, jan31, FEB1, FEB1 + 2 * 86400, FEB1 + 4 * 86400]
    assert got[0].c == 100.25 and got[2].c == 101.0 and all(b.src == SRC for b in got)


def test_iter_klines_never_goes_back_in_time_when_files_disagree(tmp_path):
    """The first copy of a minute in period order is kept: a later file can neither take back a bar
    already yielded nor slip in an earlier one. (read_klines, which holds everything, keeps the copy
    read last; the two readers differ only when overlapping files disagree.)"""
    month = write_zip(tmp_path / "BTCUSDT-1m-2025-01.zip",
                      "\n".join([kline(JAN1, c=100.0), kline(T0, c=100.0), kline(T0 + 120, c=100.0)]))
    day01 = write_zip(tmp_path / "BTCUSDT-1m-2025-01-01.zip", kline(JAN1, c=99.5))     # a day sorts before its month
    day15 = write_zip(tmp_path / "BTCUSDT-1m-2025-01-15.zip",                          # and a later day after it
                      "\n".join([kline(T0, c=100.5), kline(T0 + 60, c=100.5)]))
    bars = list(history.iter_klines([month, day15, day01]))
    assert [(b.t, b.c) for b in bars] == [(JAN1, 99.5), (T0, 100.0), (T0 + 120, 100.0)]
    assert all(a.t < b.t for a, b in zip(bars, bars[1:]))


def test_a_kline_row_outside_its_files_period_is_malformed(tmp_path):
    """iter_klines orders files by the period in their names, so one row stamped after its file's
    period (a damaged or hand-made file) would hide every later file's bars up to that time, and in
    read_klines a row stamped before it would replace the real bar of that minute (the copy read
    last wins). In a file named as the site names it, such a row is malformed, in both readers."""
    stray = FEB1 + 30 * 86400                                 # 2025-03-03, inside the file of 2025-01-15
    day15 = write_zip(tmp_path / "BTCUSDT-1m-2025-01-15.zip", "\n".join([kline(T0), kline(stray), kline(T0 + 60)]))
    day16 = write_zip(tmp_path / "BTCUSDT-1m-2025-01-16.zip", "\n".join([kline(T0 + 86400), kline(T0 + 86460)]))
    want = [T0, T0 + 60, T0 + 86400, T0 + 86460]
    assert [b.t for b in history.iter_klines([day16, day15])] == want
    bars = history.read_klines([day15, day16])
    assert [b.t for b in bars] == want and bars.malformed == 1
    # the exact edges: a month's first and last minutes are its own, the minutes either side are not
    month = write_zip(tmp_path / "BTCUSDT-1m-2025-01.zip",
                      "\n".join([kline(JAN1 - 60), kline(JAN1), kline(FEB1 - 60), kline(FEB1)]))
    feb1 = write_zip(tmp_path / "BTCUSDT-1m-2025-02-01.zip", "\n".join([kline(FEB1, c=101.0), kline(FEB1 + 60)]))
    got = list(history.iter_klines([feb1, month]))
    assert [(b.t, b.c) for b in got] == [(JAN1, 100.5), (FEB1 - 60, 100.5), (FEB1, 101.0), (FEB1 + 60, 100.5)]
    assert got == list(history.read_klines([month, feb1]))
    assert history.read_klines([month]).malformed == 2
    # a damaged day file cannot overwrite the bar its own day's file holds
    dec31 = write_zip(tmp_path / "BTCUSDT-1m-2024-12-31.zip", kline(JAN1 - 60, c=100.25))
    rewrite = write_zip(tmp_path / "BTCUSDT-1m-2025-01-02.zip", "\n".join([kline(JAN1 - 60, c=55.0), kline(JAN1 + 86400)]))
    bars = history.read_klines([dec31, rewrite])
    assert [(b.t, b.c) for b in bars] == [(JAN1 - 60, 100.25), (JAN1 + 86400, 100.5)] and bars.malformed == 1
    assert list(history.iter_klines([rewrite, dec31])) == list(bars)
    # a daily bar is filed by its own day too, but a 3d, 1w or 1mo bar may open before the period of
    # the file that holds it, so for those only a bar after the period is refused
    daily = write_zip(tmp_path / "BTCUSDT-1d-2025-02.zip", "\n".join([kline(JAN1), kline(FEB1), kline(FEB1 + 28 * 86400)]))
    assert [b.t for b in history.read_klines([daily])] == [FEB1]
    weekly = write_zip(tmp_path / "BTCUSDT-1w-2025-02.zip", "\n".join([kline(FEB1 - 5 * 86400), kline(FEB1 + 28 * 86400)]))
    assert [b.t for b in history.read_klines([weekly])] == [FEB1 - 5 * 86400]
    # names in other forms may be the user's own files and are not judged
    mine = write_zip(tmp_path / "btc-mine-2025-01-15.zip", "\n".join([kline(JAN1), kline(T0), kline(stray)]))
    assert [b.t for b in history.read_klines([mine])] == [JAN1, T0, stray]
    assert [b.t for b in history.iter_klines([mine])] == [JAN1, T0, stray]


def test_a_ticker_used_for_two_coins_is_read_from_the_second_coins_first_day(tmp_path):
    """Binance gave PUMPUSDT to a second coin, and its files hold both as one series: another token's bars
    until June 2025, then bars without a trade, then pump.fun's PUMP from 10 July 2025. Read whole, the daily
    file starts PUMP three months early with another coin's prices, and a backtest counts PUMP as ready to
    trade on that history. Bars that open before the second coin's first day are never read, by either
    reader; they are another coin's bars, not malformed rows."""
    listed = history.REUSED_TICKER_SINCE["PUMPUSDT"]
    assert listed == datetime(2025, 7, 10, tzinfo=timezone.utc).timestamp()
    day = 86400
    flat = dict(o=0.0471, h=0.0471, l=0.0471, c=0.0471, v=0.0, n=0, buy=0.0)        # the first coin, no longer traded
    pump = dict(o=0.00595, h=0.00595, l=0.0047, c=0.00518)
    july = "\n".join([kline(listed - 2 * day, **flat), kline(listed - day, **flat), kline(listed, **pump),
                      kline(listed + day, **pump)])
    daily = write_zip(tmp_path / "PUMPUSDT-1d-2025-07.zip", july)
    bars = history.read_klines([daily])
    assert [(b.t, b.c) for b in bars] == [(listed, 0.00518), (listed + day, 0.00518)]
    assert bars.files == 1 and bars.malformed == 0 and bars.bad_files == 0
    assert list(history.iter_klines([daily])) == list(bars)
    # the last minute of the day before is the first coin's, the first minute of the day is the second's
    edge = "\n".join([kline(listed - 60, **flat), kline(listed, **pump)])
    assert [b.t for b in history.read_klines([write_zip(tmp_path / "PUMPUSDT-1m-2025-07.zip", edge)])] == [listed]
    # a file wholly from before that day holds nothing of the coin
    june = write_zip(tmp_path / "PUMPUSDT-1d-2025-06.zip", kline(listed - 30 * day, o=0.057, h=0.064, l=0.053, c=0.055))
    old = history.read_klines([june])
    assert old == [] and old.files == 1 and old.malformed == 0
    assert list(history.iter_klines([june, daily])) == list(bars)
    # every other coin's files are read whole, and so is a file under a name that is not the site's
    assert [b.t for b in history.read_klines([write_zip(tmp_path / "BTCUSDT-1d-2025-07.zip", july)])] == [
        listed - 2 * day, listed - day, listed, listed + day]
    assert len(history.read_klines([write_zip(tmp_path / "pump-mine.zip", july)])) == 4


def test_read_dollars_gives_what_was_traded_and_what_aggressive_buyers_spent_of_it(tmp_path):
    t = 1_766_707_200                                  # 2025-12-26 00:00 UTC
    row = f"{t * 1000},100,101,99,100.5,10,{(t + 3599) * 1000 + 999},1003.5,42,4,401.25,0"
    path = write_zip(tmp_path / "WIFUSDT-1h-2025-12-26.zip", KLINE_HEADER + "\n" + row + "\n")
    assert history.read_dollars([path]) == [(t, 100.5, 1003.5, 401.25)]


@pytest.mark.parametrize("dollars,bought", [("", "4"), ("10", ""), ("nan", "4"), ("10", "11"), ("-1", "0"), ("10", "-1")])
def test_read_dollars_skips_a_candle_whose_dollars_make_no_sense(tmp_path, dollars, bought):
    t = 1_766_707_200
    good = f"{t * 1000},100,101,99,100.5,10,0,1003.5,42,4,401.25,0"
    bad = f"{(t + 3600) * 1000},100,101,99,100.5,10,0,{dollars},42,4,{bought},0"
    got = history.read_dollars([write_zip(tmp_path / "WIFUSDT-1h-2025-12-26.zip", good + "\n" + bad + "\n")])
    assert [row[0] for row in got] == [t]
    assert got.malformed == 1


def test_read_dollars_keeps_to_the_files_day_and_to_the_second_coin_of_a_reused_ticker(tmp_path):
    listed = history.REUSED_TICKER_SINCE["PUMPUSDT"]
    rows = [f"{t * 1000},100,101,99,100.5,10,0,1000,42,4,400,0" for t in (listed - 3600, listed, listed + 86400)]
    monthly = write_zip(tmp_path / "PUMPUSDT-1h-2025-07.zip", "\n".join(rows) + "\n")
    daily = write_zip(tmp_path / "PUMPUSDT-1h-2025-07-10.zip", "\n".join(rows) + "\n")
    assert [row[0] for row in history.read_dollars([monthly])] == [listed, listed + 86400]
    assert [row[0] for row in history.read_dollars([daily])] == [listed]


def test_read_premium_gives_the_middle_of_each_minutes_open_and_close(tmp_path):
    t = 1_766_707_200                                  # 2025-12-26 00:00 UTC
    rows = [f"{t * 1000},0.0002,0.0009,-0.0001,0.0004,0,{t * 1000 + 59999},0,12,0,0,0",
            f"{(t + 60) * 1000},-0.0003,0,-0.0005,0,0,{t * 1000 + 119999},0,12,0,0,0"]
    path = write_zip(tmp_path / "WIFUSDT-1m-2025-12-26.zip", KLINE_HEADER + "\n" + "\n".join(rows) + "\n")
    got = history.read_premium([path])
    assert [row[0] for row in got] == [t, t + 60]
    assert [row[1] for row in got] == pytest.approx([0.0003, -0.00015])


@pytest.mark.parametrize("opened,closed", [("", "0"), ("0", "nan"), ("inf", "0"), ("0", "1.5"), ("-1", "0")])
def test_read_premium_skips_a_minute_that_makes_no_sense(tmp_path, opened, closed):
    t = 1_766_707_200
    rows = f"{t * 1000},0,0,0,0.0001,0\n{(t + 60) * 1000},{opened},0,0,{closed},0\n{(t + 86400) * 1000},0,0,0,0,0\n"
    got = history.read_premium([write_zip(tmp_path / "WIFUSDT-1m-2025-12-26.zip", rows)])
    assert [row[0] for row in got] == [t]
    assert got.malformed == 2                          # the bad minute, and the one of the next day


def test_iter_klines_equals_read_klines_whenever_the_site_files_agree(tmp_path):
    """A seeded sweep: daily files and a month file that overlap, agree on every minute of their
    own periods and carry malformed rows, rows outside their periods and repeated minutes. Both
    readers then give the same bars, in strictly rising time, whatever order the files come in."""
    rng = random.Random(20250115)
    days = [JAN1 + 86400 * d for d in range(31)]
    for trial in range(25):
        folder = tmp_path / f"trial{trial}"
        truth: dict[int, str] = {}                           # the real bars: a few minutes of a few days
        for day in rng.sample(days, 4):
            for minute in rng.sample(range(1440), 5):
                t = day + 60 * minute
                truth[t] = kline(t, c=round(rng.uniform(99, 101), 2))       # inside the row's low and high

        def file_rows(first: int, end: int) -> list[str]:
            """Every real bar of [first, end) once, shuffled among noise, with an earlier wrong copy
            of some minutes placed before the real row (in a file, the last copy of a minute wins)."""
            real = [truth[t] for t in sorted(truth) if first <= t < end]
            rows = real[:]
            for _ in range(rng.randrange(4)):
                pick = rng.randrange(3)
                if pick == 0:
                    rows.append("garbage,row")
                elif pick == 1:
                    rows.append(kline(end + 60 * rng.randrange(10**5)))          # at or after the period's end
                else:
                    rows.append(kline(first - 60 * rng.randrange(1, 10**5)))     # before the period
            rng.shuffle(rows)
            for row in real:
                if rng.random() < 0.3:                                       # a valid row, but not the last copy
                    early = kline(int(row.split(",")[0]) // 1000, o=50.0, h=51.0, l=49.0, c=50.0)
                    rows.insert(rows.index(row), early)
            return rows

        paths, spans = [], []
        if rng.random() < 0.6:
            paths.append(write_zip(folder / "BTCUSDT-1m-2025-01.zip", "\n".join(file_rows(JAN1, FEB1))))
            spans.append((JAN1, FEB1))
        for day in rng.sample(days, rng.randrange(1, 12)):
            name = f"BTCUSDT-1m-{datetime.fromtimestamp(day, timezone.utc):%Y-%m-%d}.zip"
            paths.append(write_zip(folder / name, "\n".join(file_rows(day, day + 86400))))
            spans.append((day, day + 86400))
        rng.shuffle(paths)
        streamed = list(history.iter_klines(paths))
        assert streamed == list(history.read_klines(paths)), trial
        covered = sorted(t for t in truth if any(first <= t < end for first, end in spans))
        assert [b.t for b in streamed] == covered, trial                    # strictly rising, nothing invented
        assert [b.c for b in streamed] == [float(truth[t].split(",")[4]) for t in covered]


def test_iter_klines_reads_one_file_at_a_time_and_only_when_asked(tmp_path, monkeypatch):
    paths = [write_zip(tmp_path / f"BTCUSDT-1m-2025-01-{15 + i}.zip",
                       "\n".join([kline(T0 + 86400 * i), kline(T0 + 86400 * i + 60)])) for i in range(3)]
    real = history._kline_rows
    opened: list[str] = []
    held: list[weakref.ref] = []

    class Rows(list):
        """A row list that a weak reference can watch."""

    def spy(path):
        # by the time a file is opened, every earlier file's rows must be gone
        assert all(ref() is None for ref in held), "an earlier file's rows are still held"
        opened.append(Path(path).name)
        rows, malformed = real(path)
        rows = Rows(rows)
        held.append(weakref.ref(rows))
        return rows, malformed

    monkeypatch.setattr(history, "_kline_rows", spy)
    stream = history.iter_klines(list(reversed(paths)))
    assert opened == []                                    # nothing is read until a bar is asked for
    got = [next(stream)]
    assert opened == [paths[0].name]
    got.append(next(stream))                               # the first file's last bar ...
    assert opened == [paths[0].name]                       # ... and the second file is still unopened
    got.append(next(stream))
    assert opened == [paths[0].name, paths[1].name]
    got.extend(stream)
    assert opened == [p.name for p in paths]
    assert [b.t for b in got] == [T0, T0 + 60, T0 + 86400, T0 + 86460, T0 + 172800, T0 + 172860]


def test_iter_klines_checks_rows_like_read_klines_and_logs_what_it_skipped(tmp_path, caplog):
    rows = [
        kline(T0),
        "garbage,row",                                        # too few columns
        "not-a-time,1,2,3,4,5,6,7,8,9,10,11",
        kline(T0 + 60, h=98.0),                               # high below open and close
        kline(T0 + 120, o=float("nan")),
        kline(T0 + 180, v=-1.0),
        kline(T0 + 240, o=0.0, l=0.0),
        kline(60),                                            # 1970: not a real open time
        "9" * 10_000,                                         # an absurdly long line
        "",
        kline(T0 + 300),
        kline(T0 + 360, v=5.0, buy=6.0),                      # taker buys above the volume: flow unknown
        kline(T0 + 420, n="many"),
    ]
    path = write_zip(tmp_path / "BTCUSDT-1m-2025-01-15.zip", "\n".join(rows))
    broken = tmp_path / "BTCUSDT-1m-2025-01-16.zip"
    broken.write_bytes(b"this is not a zip file")
    empty = tmp_path / "BTCUSDT-1m-2025-01-17.zip"
    with zipfile.ZipFile(empty, "w"):
        pass                                                  # a zip with no CSV inside
    absent = tmp_path / "BTCUSDT-1m-2025-01-18.zip"
    with caplog.at_level(logging.WARNING, logger="ctmc.perps.history"):
        bars = list(history.iter_klines([path, broken, empty, absent]))
    assert bars == list(history.read_klines([path]))
    assert [b.t for b in bars] == [T0, T0 + 300, T0 + 360, T0 + 420]
    assert bars[2].buy_v is None and bars[3].n is None        # unknown stays unknown, never 0
    assert "malformed" in caplog.text and path.name in caplog.text
    assert broken.name in caplog.text and empty.name in caplog.text and absent.name in caplog.text


def test_iter_klines_edge_cases(tmp_path, monkeypatch):
    assert list(history.iter_klines([])) == []
    day = write_zip(tmp_path / "BTCUSDT-1m-2025-01-15.zip", "\n".join([kline(T0), kline(T0 + 60)]))
    # the same file named twice is read once
    real, opened = history._kline_rows, []

    def spy(path):
        opened.append(Path(path).name)
        return real(path)

    monkeypatch.setattr(history, "_kline_rows", spy)
    assert [b.t for b in history.iter_klines([day, str(day), day])] == [T0, T0 + 60]
    assert opened == [day.name]
    monkeypatch.undo()
    # a name without a period sorts after every dated file (by name), so a stray file can never push a
    # dated file's bars out of the stream; only its own bars from before the last one yielded are lost
    stray_b = write_zip(tmp_path / "b-stray.zip", "\n".join([kline(T0 - 86400), kline(T0 + 86400)]))
    stray_a = write_zip(tmp_path / "a-stray.zip", kline(T0 + 120))
    assert [b.t for b in history.iter_klines([stray_b, stray_a, day])] == [T0, T0 + 60, T0 + 120, T0 + 86400]
    # a period that is not a real day counts as no period
    odd = write_zip(tmp_path / "BTCUSDT-1m-2025-02-30.zip", kline(T0 - 60))
    assert [b.t for b in history.iter_klines([odd, day])] == [T0, T0 + 60]
    # the same files give the same bars, whatever order they are named in
    assert list(history.iter_klines([day, stray_b, odd])) == list(history.iter_klines([odd, stray_b, day]))


def test_iter_klines_refuses_to_mix_symbols_or_timeframes(tmp_path):
    """One stream is one symbol and one timeframe: BTC and ETH bars, or 1m and 5m bars, merged by
    time and de-duplicated would be silently wrong. Refused from the names alone, before any file
    is opened (none of these files exists)."""
    day = "daily/klines/{p}/{tf}/{p}-{tf}-2025-01-15.zip"
    btc_1m = tmp_path / day.format(p="BTCUSDT", tf="1m")
    with pytest.raises(ValueError, match="one symbol and timeframe.*BTCUSDT 1m and BTCUSDT 5m"):
        history.iter_klines([btc_1m, tmp_path / day.format(p="BTCUSDT", tf="5m")])
    with pytest.raises(ValueError, match="one symbol and timeframe.*BTCUSDT 1m and ETHUSDT 1m"):
        history.iter_klines([btc_1m, tmp_path / day.format(p="ETHUSDT", tf="1m")])
    with pytest.raises(ValueError, match="one symbol and timeframe"):          # a minute is not a month
        history.iter_klines([btc_1m, tmp_path / "BTCUSDT-1mo-2024-12.zip"])
    # the same symbol in lower case is the same series; "1M" is not a site interval, so not judged
    assert list(history.iter_klines([btc_1m, tmp_path / "btcusdt-1m-2025-01-14.zip",
                                     tmp_path / "BTCUSDT-1M-2024-12.zip"])) == []
    # one symbol and timeframe across monthly, daily and plain files is fine, and names without a
    # period are not checked
    ok = [btc_1m, tmp_path / "monthly/klines/BTCUSDT/1m/BTCUSDT-1m-2024-12.zip",
          tmp_path / "BTCUSDT-1m-2025-01-16.csv", tmp_path / "stray.zip"]
    assert list(history.iter_klines(ok)) == []                 # absent files are skipped, not fatal
