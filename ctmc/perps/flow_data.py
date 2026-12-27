"""flow_data.py: every coin's finished days for the "follow the buyers" ranking, read from Binance's public candle
files and kept in the store, so a restart asks for nothing twice.

Binance publishes a day's hourly candles the next morning (between 08:12 and 11:03 UTC in December 2026), one small
file a coin, and a whole month in one file. They say for every coin how many of the dollars traded were spent by
aggressive buyers, without a key and from any region. Only `update()` touches the network.
"""
from __future__ import annotations

import asyncio
import tempfile
from collections.abc import Collection, Iterable, Sequence
from datetime import date, timedelta
from pathlib import Path

import httpx

from ctmc.perps import history
from ctmc.perps.flow import Day, contract, day_rows
from ctmc.perps.store import PerpsStore

KEEP_DAYS = 95                # the month that holds the day 60 days back starts at most 90 days back
SETTLED_DAYS = 3              # a day still without a file this many days later never had one
BATCH = 10                    # coins whose past is fetched, read and stored at a time

_EPOCH = date(1970, 1, 1)


def day_number(d: date) -> int:
    return (d - _EPOCH).days


class DayArchive:
    def __init__(self, store: PerpsStore, http: httpx.AsyncClient, folder: Path | None = None) -> None:
        self.store, self.http, self.folder = store, http, folder
        self._rows: dict[str, dict[int, Day]] = {}
        self._absent: dict[str, set[int]] = {}          # days Binance has no candles for, never asked for again

    def days(self) -> dict[str, list[Day]]:
        return {coin: [rows[d] for d in sorted(rows)] for coin, rows in self._rows.items() if rows}

    async def update(self, coins: Iterable[str], day: int, min_age_days: int) -> set[str]:
        """Read `day` of every coin, and of each coin that has it whatever is missing since the month `min_age_days`
        back. Returns the coins that have the day before but not this one: their file is not out yet. What was read
        before a HistoryError is kept."""
        names = {coin: found[0] for coin in coins if (found := contract(coin))}
        for coin in names:
            if coin not in self._rows:
                self._load(coin)
        with tempfile.TemporaryDirectory(dir=self.folder) as tmp:
            asked = {coin: history.kline_files(name, "1h", _date(day), _date(day))
                     for coin, name in names.items() if day not in self._rows[coin]}
            out = await self._fetch(asked, tmp)
            first = day_number(_date(day - min_age_days).replace(day=1))
            for i in range(0, len(out), BATCH):
                batch = {coin: out[coin] for coin in list(out)[i:i + BATCH]}
                await self._fill(batch, names, first, day, tmp)
        return {coin for coin in names if day not in self._rows[coin] and day - 1 in self._rows[coin]}

    async def _fetch(self, files: dict[str, list[tuple[str, str]]], tmp: str) -> dict[str, list[Path]]:
        """The files that exist, by coin; a coin without any is left out."""
        got = set(await history.download([f for wanted in files.values() for f in wanted], Path(tmp), self.http,
                                         verify=False, may_be_missing=True))
        there = {coin: [path for _, rel in wanted if (path := Path(tmp) / rel) in got]
                 for coin, wanted in files.items()}
        return {coin: paths for coin, paths in there.items() if paths}

    async def _fill(self, batch: dict[str, list[Path]], names: dict[str, str], first: int, day: int, tmp: str) -> None:
        """Add the day in `batch` and every day still missing since `first` to these coins, and store them."""
        gaps = {coin: [d for d in range(first, day) if d not in self._rows[coin] and d not in self._absent[coin]]
                for coin in batch}
        past = await self._fetch({coin: [f for a, b in _runs(gap) for f in _files(names[coin], a, b)]
                                  for coin, gap in gaps.items()}, tmp)
        # A month's own file comes out some days after its end; until then its days are read one by one.
        month_end = _date(day).replace(day=1) - timedelta(days=1)
        last_month = f"-{month_end:%Y-%m}.zip"
        by_day = {coin: [f for a, b in _runs(gap) for url, _ in _files(names[coin], a, b) if url.endswith(last_month)
                         and not any(path.name.endswith(last_month) for path in past.get(coin, ()))
                         for d in range(day_number(month_end.replace(day=1)), day_number(month_end) + 1)
                         for f in _files(names[coin], d, d)] for coin, gap in gaps.items()}
        late = await self._fetch(by_day, tmp)
        paths = {coin: [*batch[coin], *past.get(coin, ()), *late.get(coin, ())] for coin in batch}
        read = await asyncio.to_thread(lambda: {coin: history.read_dollars(files) for coin, files in paths.items()})
        for coin, hours in read.items():
            rows = self._rows[coin]
            if hours:
                start = int(hours[0][0] // 86400)
                before = max((d for d in rows if d < start), default=None)
                rows.update((row.day, row) for row in day_rows(hours, None if before is None else rows[before].close))
            if not hours.bad_files:
                self._absent[coin].update(d for d in gaps[coin] if d not in rows and d <= day - SETTLED_DAYS)
            for d in [d for d in rows if d <= day - KEEP_DAYS]:
                del rows[d]
            self._absent[coin] = {d for d in self._absent[coin] if d > day - KEEP_DAYS}
        self.store.put_many({_key(coin): {"rows": [list(self._rows[coin][d]) for d in sorted(self._rows[coin])],
                                          "absent": sorted(self._absent[coin])} for coin in read})

    def _load(self, coin: str) -> None:
        kept = self.store.get(_key(coin)) or {"rows": [], "absent": []}
        self._rows[coin] = {row[0]: Day(*row) for row in kept["rows"]}
        self._absent[coin] = set(kept["absent"])


def _key(coin: str) -> str:
    return f"flow_days:{coin}"


def _date(day: int) -> date:
    return _EPOCH + timedelta(days=day)


def _files(name: str, first: int, last: int) -> list[tuple[str, str]]:
    return history.kline_files(name, "1h", _date(first), _date(last))


def _runs(days: Sequence[int]) -> list[tuple[int, int]]:
    """The first and last day of every unbroken stretch of sorted days."""
    out: list[tuple[int, int]] = []
    for d in days:
        if out and out[-1][1] == d - 1:
            out[-1] = (out[-1][0], d)
        else:
            out.append((d, d))
    return out
