"""Every coin's finished days (ctmc/perps/flow_data.py): read from Binance's public candle files, kept in the store,
and never asked for twice. The site is a dict of files, no network."""
from __future__ import annotations

import asyncio
from datetime import date, timedelta

import httpx
import pytest

import test_perps_history as H
from ctmc.perps import history
from ctmc.perps.flow_data import DayArchive, day_number
from ctmc.perps.store import PerpsStore

DEC_27 = date(2026, 12, 27)


def hour_rows(day: date, close=2.0, usd=100.0, bought=60.0, n=24) -> list[str]:
    t0 = day_number(day) * 86400
    return [f"{(t0 + i * 3600) * 1000},{close},{close},{close},{close},{usd / close},{(t0 + i * 3600 + 3599) * 1000},"
            f"{usd},5,{bought / close},{bought},0" for i in range(n)]


class Files(H.Site):
    """The site with hourly files, daily and monthly, of contracts listed from a day on."""

    def list_coin(self, name: str, first: date, last: date, closes=None, monthly_until: date | None = None):
        d = first
        while d <= last:
            rows = hour_rows(d, (closes or {}).get(d, 2.0))
            [(url, _)] = history.kline_files(name, "1h", d, d)
            self.publish(url, rows)
            d += timedelta(days=1)
        month = first.replace(day=1)
        while (end := (month + timedelta(days=31)).replace(day=1) - timedelta(days=1)) <= (monthly_until or last):
            days = [month + timedelta(days=i) for i in range(end.day)]
            [(url, _)] = history.kline_files(name, "1h", month, end)
            self.publish(url, [r for d in days if d >= first for r in hour_rows(d, (closes or {}).get(d, 2.0))])
            month = end + timedelta(days=1)


@pytest.fixture
def site(tmp_path):
    return Files(tmp_path)


@pytest.fixture
def store(tmp_path):
    s = PerpsStore(tmp_path / "perps.sqlite")
    yield s
    s.close()


def update(site, store, coins, day: date, folder=None, archive=None):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(site)) as http:
            a = archive or DayArchive(store, http, folder=folder)
            a.http = http
            return a, await a.update(coins, day_number(day), min_age_days=60)
    site.calls.clear()
    return asyncio.run(go())


def asked(site) -> list[str]:
    return [url.rsplit("/", 1)[1] for url in site.calls]


def test_a_day_is_counted_from_1970_in_utc():
    assert day_number(date(1970, 1, 1)) == 0
    assert day_number(DEC_27) * 86400 == 1_798_329_600


def test_the_first_update_reads_whole_months_and_the_days_since(site, store):
    site.list_coin("WIFUSDT", date(2026, 1, 1), DEC_27)
    archive, late = update(site, store, ["WIF"], DEC_27)
    rows = archive.days()["WIF"]
    assert [r.day for r in rows] == list(range(day_number(date(2026, 10, 1)), day_number(DEC_27) + 1))
    assert (rows[-1].usd, rows[-1].bought, rows[-1].vol, rows[-1].close) == (2400.0, 1440.0, 0.0, 2.0)
    assert late == set()
    names = asked(site)
    assert "WIFUSDT-1h-2026-10.zip" in names and "WIFUSDT-1h-2026-11.zip" in names
    assert len(names) == 2 + 27                    # two whole months and December's days, each once, no checksums


def test_a_coin_goes_by_its_contracts_name(site, store):
    site.list_coin("1000PEPEUSDT", date(2026, 9, 1), DEC_27)
    archive, _ = update(site, store, ["kPEPE"], DEC_27)
    assert archive.days()["kPEPE"][-1].day == day_number(DEC_27)


def test_the_next_day_asks_for_one_file_a_coin(site, store):
    site.list_coin("WIFUSDT", date(2026, 9, 1), DEC_27 + timedelta(days=1), monthly_until=DEC_27)
    update(site, store, ["WIF"], DEC_27)
    archive, _ = update(site, store, ["WIF"], DEC_27 + timedelta(days=1))
    assert asked(site) == ["WIFUSDT-1h-2026-12-28.zip"]
    assert archive.days()["WIF"][-1].day == day_number(DEC_27) + 1


def test_a_day_already_read_is_not_asked_for_again_even_after_a_restart(site, store):
    site.list_coin("WIFUSDT", date(2026, 9, 1), DEC_27)
    first, _ = update(site, store, ["WIF"], DEC_27)
    again, late = update(site, store, ["WIF"], DEC_27)
    assert asked(site) == [] and late == set()
    assert again.days() == first.days()


def test_a_new_days_volatility_counts_the_step_from_the_last_close(site, store):
    next_day = DEC_27 + timedelta(days=1)
    site.list_coin("WIFUSDT", date(2026, 9, 1), next_day, closes={next_day: 4.0}, monthly_until=DEC_27)
    update(site, store, ["WIF"], DEC_27)
    archive, _ = update(site, store, ["WIF"], next_day)
    assert archive.days()["WIF"][-1].vol == pytest.approx(0.6931471805599453)


def test_the_month_that_just_ended_is_read_day_by_day_until_its_file_is_out(site, store):
    site.list_coin("WIFUSDT", date(2026, 9, 1), date(2027, 1, 1), monthly_until=date(2026, 11, 30))
    archive, _ = update(site, store, ["WIF"], date(2027, 1, 1))
    assert len(archive.days()["WIF"]) == 30 + 31 + 1        # November's file, December's days, January 1
    assert asked(site).count("WIFUSDT-1h-2026-12.zip") == 1


def test_a_coin_binance_does_not_have_costs_one_question_a_day(site, store):
    site.list_coin("WIFUSDT", date(2026, 9, 1), DEC_27)
    archive, late = update(site, store, ["PURR", "WIF"], DEC_27)
    assert asked(site).count("PURRUSDT-1h-2026-12-27.zip") == 1
    assert [n for n in asked(site) if n.startswith("PURR")] == ["PURRUSDT-1h-2026-12-27.zip"]
    assert "PURR" not in archive.days() and late == set()


def test_a_name_that_is_not_plain_is_never_part_of_a_url(site, store):
    archive, late = update(site, store, ["../x", "a b"], DEC_27)
    assert asked(site) == [] and archive.days() == {} and late == set()


def test_a_coin_that_had_yesterday_but_not_today_is_late(site, store):
    site.list_coin("WIFUSDT", date(2026, 9, 1), DEC_27)
    site.list_coin("BTCUSDT", date(2026, 9, 1), DEC_27 + timedelta(days=1), monthly_until=DEC_27)
    update(site, store, ["WIF", "BTC"], DEC_27)
    archive, late = update(site, store, ["WIF", "BTC"], DEC_27 + timedelta(days=1))
    assert late == {"WIF"}
    site.list_coin("WIFUSDT", DEC_27 + timedelta(days=1), DEC_27 + timedelta(days=1), monthly_until=DEC_27)
    archive, late = update(site, store, ["WIF", "BTC"], DEC_27 + timedelta(days=1))
    assert late == set() and asked(site) == ["WIFUSDT-1h-2026-12-28.zip"]


def test_a_young_coins_days_before_its_listing_are_asked_for_once(site, store):
    site.list_coin("NEWUSDT", date(2026, 12, 10), DEC_27 + timedelta(days=1), monthly_until=DEC_27)
    archive, _ = update(site, store, ["NEW"], DEC_27)
    assert [r.day for r in archive.days()["NEW"]][0] == day_number(date(2026, 12, 10))
    update(site, store, ["NEW"], DEC_27 + timedelta(days=1))
    assert asked(site) == ["NEWUSDT-1h-2026-12-28.zip"]


def test_a_day_whose_file_came_out_late_is_filled_in_the_next_day(site, store):
    late_day, next_day = DEC_27 + timedelta(days=1), DEC_27 + timedelta(days=2)
    site.list_coin("WIFUSDT", date(2026, 9, 1), next_day, monthly_until=DEC_27)
    [(url, _)] = history.kline_files("WIFUSDT", "1h", late_day, late_day)
    held_back = site.files.pop(url)
    update(site, store, ["WIF"], DEC_27)
    assert update(site, store, ["WIF"], late_day)[1] == {"WIF"}
    archive, _ = update(site, store, ["WIF"], next_day)               # the next day's file is out before it
    assert [r.day for r in archive.days()["WIF"]][-2:] == [day_number(DEC_27), day_number(next_day)]
    site.files[url] = held_back
    archive, _ = update(site, store, ["WIF"], next_day + timedelta(days=0), archive=archive)
    assert asked(site) == []                                          # the day itself is known, so nothing is asked
    site.list_coin("WIFUSDT", next_day + timedelta(days=1), next_day + timedelta(days=1), monthly_until=DEC_27)
    archive, _ = update(site, store, ["WIF"], next_day + timedelta(days=1))
    assert [r.day for r in archive.days()["WIF"]][-4:] == [day_number(DEC_27) + i for i in range(4)]


def test_a_day_missed_while_the_bot_was_off_is_caught_up(site, store):
    last = DEC_27 + timedelta(days=3)
    site.list_coin("WIFUSDT", date(2026, 9, 1), last, monthly_until=DEC_27)
    update(site, store, ["WIF"], DEC_27)
    archive, _ = update(site, store, ["WIF"], last)
    assert sorted(asked(site)) == [f"WIFUSDT-1h-2026-12-{d}.zip" for d in (28, 29, 30)]
    assert [r.day for r in archive.days()["WIF"]][-4:] == list(range(day_number(DEC_27), day_number(last) + 1))


def test_what_was_read_before_the_connection_broke_is_kept(site, store, monkeypatch):
    monkeypatch.setattr("ctmc.perps.flow_data.BATCH", 1)
    for name in ("AAAUSDT", "BBBUSDT"):
        site.list_coin(name, date(2026, 9, 1), DEC_27)
    [(broken, _)] = history.kline_files("BBBUSDT", "1h", date(2026, 11, 1), date(2026, 11, 30))
    site.forced[broken] = 503
    with pytest.raises(history.HistoryError):
        update(site, store, ["AAA", "BBB"], DEC_27)
    del site.forced[broken]
    archive, _ = update(site, store, ["AAA", "BBB"], DEC_27)
    assert not [n for n in asked(site) if n.startswith("AAA")]
    assert len(archive.days()["BBB"]) == len(archive.days()["AAA"]) == 88


def test_a_damaged_file_leaves_its_day_open_so_it_is_read_again(site, store):
    site.list_coin("WIFUSDT", date(2026, 9, 1), DEC_27)
    [(url, _)] = history.kline_files("WIFUSDT", "1h", DEC_27, DEC_27)
    whole = site.files[url]
    site.files[url] = whole[:len(whole) // 2]
    archive, _ = update(site, store, ["WIF"], DEC_27)
    assert "WIF" not in archive.days() or archive.days()["WIF"][-1].day < day_number(DEC_27)
    site.files[url] = whole
    archive, _ = update(site, store, ["WIF"], DEC_27)
    assert archive.days()["WIF"][-1].day == day_number(DEC_27)
    assert len(archive.days()["WIF"]) == 88


def test_days_too_old_to_matter_are_let_go(site, store):
    last = date(2027, 2, 10)
    site.list_coin("WIFUSDT", date(2026, 9, 1), last, monthly_until=date(2027, 1, 31))
    update(site, store, ["WIF"], DEC_27)
    archive, _ = update(site, store, ["WIF"], last)
    assert archive.days()["WIF"][0].day == day_number(last) - 94


def test_no_file_is_left_behind(site, store, tmp_path):
    folder = tmp_path / "scratch"
    folder.mkdir()
    site.list_coin("WIFUSDT", date(2026, 9, 1), DEC_27)
    update(site, store, ["WIF"], DEC_27, folder=folder)
    assert list(folder.iterdir()) == []


def test_files_that_are_not_there_are_not_a_warning_each(site, store, caplog):
    site.list_coin("NEWUSDT", date(2026, 12, 10), DEC_27)
    update(site, store, ["NEW", "PURR"], DEC_27)
    assert [r for r in caplog.records if r.levelname == "WARNING"] == []
