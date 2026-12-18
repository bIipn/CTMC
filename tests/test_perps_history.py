"""history.py: data.binance.vision file lists, the checksum-verified downloader and the readers.

No network: the site is an httpx.MockTransport serving zips built under tmp_path. Rows are
recorded-shape samples written inline (the real column layout, made-up prices).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import zipfile
from datetime import date
from pathlib import Path

import httpx
import pytest

from ctmc.perps import history
from ctmc.perps.history import BASE
from ctmc.perps.models import Bar

T0 = 1736899200                                   # 2025-01-15 00:00:00 UTC
KLINE_HEADER = ("open_time,open,high,low,close,volume,close_time,quote_volume,count,"
                "taker_buy_volume,taker_buy_quote_volume,ignore")
METRICS_HEADER = ("create_time,symbol,sum_open_interest,sum_open_interest_value,count_toptrader_long_short_ratio,"
                  "sum_toptrader_long_short_ratio,count_long_short_ratio,sum_taker_long_short_vol_ratio")
FUNDING_HEADER = "calc_time,funding_interval_hours,last_funding_rate"


def run(coro):
    return asyncio.run(coro)


def rels(files: list[tuple[str, str]]) -> list[str]:
    return [rel for _, rel in files]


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


# --- readers ----------------------------------------------------------------------------------

def test_read_klines_without_header(tmp_path):
    path = write_zip(tmp_path / "BTCUSDT-1m-2025-01-15.zip", "\n".join([
        kline(T0),
        kline(T0 + 60, o=100.5, h=102.0, l=100.0, c=101.5, v=12.5, n=50, buy=7.25),
    ]) + "\n")
    bars = history.read_klines([path])
    assert bars == [Bar(T0, 100.0, 101.0, 99.0, 100.5, 10.0, 4.0, 42, True),
                    Bar(T0 + 60, 100.5, 102.0, 100.0, 101.5, 12.5, 7.25, 50, True)]
    assert all(type(b.t) is int for b in bars)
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
    assert bars == [Bar(T0, 100.0, 101.0, 99.0, 100.5, 10.0, 4.0, 42, True)]
    assert bars.bad_files == 3 and bars.files == 1
    assert "broken.zip" in caplog.text


def test_read_klines_reads_plain_csv_and_nothing(tmp_path):
    plain = tmp_path / "BTCUSDT-1m-2025-01-15.csv"
    plain.write_text(KLINE_HEADER + "\n" + kline(T0) + "\n", encoding="utf-8")
    assert [b.t for b in history.read_klines([plain])] == [T0]
    nothing = history.read_klines([])
    assert nothing == [] and nothing.files == 0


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
    assert rows == [(T0 + 300.0, 80000.25), (T0 + 600.0, 80020.75)]
    assert all(isinstance(ts, float) and isinstance(oi, float) for ts, oi in rows)
    assert rows.malformed == 5 and rows.duplicates == 1


def test_read_metrics_follows_the_header_columns(tmp_path):
    text = "symbol,sum_open_interest,create_time\nBTCUSDT,81000.5,2025-01-15 00:05:00\n"
    rows = history.read_metrics([write_zip(tmp_path / "m.zip", text)])
    assert rows == [(T0 + 300.0, 81000.5)]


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
    assert [(ts, rate, hours) for ts, rate, hours in rows if abs(ts - (T0 + 57600.005)) > 1e-3] == [
        (float(T0), 0.0001, 8.0), (T0 + 28800.0, -0.000025, 8.0), (T0 + 86400.0, 0.0001, 8.0)]
    late = rows[2]
    assert late[0] == pytest.approx(T0 + 57600.005, abs=1e-6) and late[1:] == (0.0, 4.0)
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
    assert rows == [(T0 + 300.0, 80000.25)] and rows.malformed == 3 and rows.bad_files == 0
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
