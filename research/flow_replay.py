"""The "follow the buyers" account over the past, traded by the bot's own code.

ctmc/perps/flow_desk.py runs here as it runs on the VM: the same ranking, sizes, orders, cut-backs and paper
account. Only the world around it is replaced. The venue answers with the prices, volumes and funding of a moment
of the past, the daily files end where they ended that morning, and the clock jumps from hour to hour.

    python research/flow_replay.py --data ~/flow-history --out out [--hyperliquid DIR] [--older] [--gross 1 2 3]

replays up to three worlds:
  - every perp Binance ever listed, the dead ones included, since 2021;
  - with DIR (the files of research/hl_history.py) what the bot trades: Hyperliquid's own list as it stood each day
    since August 2023, with its own volumes, leverage and funding;
  - with --older the years before there were perps enough to rank: Binance's spot coins from 2018 to 2020. They pay no
    funding, so the ranking goes by their buyers alone, and nobody could have sold most of them short. The ideas
    behind the rules were tested from July 2020 on; the months before say whether they hold where nobody had looked.

The data is Binance's public archive, read once and kept under --data: hourly candles with the dollars aggressive
buyers spent, the funding charged, and the premium index by the minute, from which the bot works out the funding it
ranks by. How it differs from the live account:
  - trades fill at the price of the hour. A side costs 0.08% for the 20 most traded coins, 0.10% up to the 50th,
    0.15% up to the 100th and 0.25% beyond, the desk's fee included; on Hyperliquid a $300 order costs less than
    that today;
  - between two hours the bot looks at its shorts only where it has to act: where one passes twice its share it is
    cut, and where its coin has fallen by a quarter it is closed, each at a price 0.3% worse than at that point;
  - Hyperliquid's coins move at Binance's prices, whose hourly history is complete;
  - where trades are charged Binance's funding and it is not published yet (the running month), it is worked out from
    the premium index by the hour.
"""
from __future__ import annotations

import argparse
import asyncio
import bisect
import copy
import csv
import gzip
import io
import json
import math
import multiprocessing
import re
import statistics
import sys
import tempfile
import time
import urllib.parse
import zipfile
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ctmc.perps import flow, history  # noqa: E402
from ctmc.perps.config import PERPS_DEFAULTS  # noqa: E402
from ctmc.perps.feeds.hyperliquid import PerpMarket  # noqa: E402
from ctmc.perps.flow_data import KEEP_DAYS  # noqa: E402
from ctmc.perps.flow_desk import FlowDesk  # noqa: E402
from ctmc.perps.models import Bar, BookSnapshot, ClosedTrade, Position  # noqa: E402
from ctmc.perps.store import PerpsStore  # noqa: E402

EPOCH = date(1970, 1, 1)
LOOK_S = 31                   # the hourly look comes this long after the hour, when its funding can be read
STUDY_HOUR = 14               # the day's files are out by then
WEEK = 7 * 24
BEYOND = 0.003                # a short is cut, or its profit taken, at a price this much worse than where it was due
SIDE_COST = ((20, 0.0008), (50, 0.0010), (100, 0.0015), (math.inf, 0.0025))      # fee and slippage by place in volume
LEVERAGE = 3.0                # Hyperliquid's least; used where its own number for a coin is not known
BEST = 50                     # the report says what is left without this many of the best trades
AGES = {"1 week": 7, "1 month": 30, "3 months": 91, "6 months": 182, "12 months": 365}     # in days
SEEN = date(2020, 7, 1)       # the ideas behind the rules were tested from this day on: before it nobody had looked


def iso(day: int) -> str:
    return (EPOCH + timedelta(days=day)).isoformat()


def day_of(text: str) -> int:
    return (date.fromisoformat(text) - EPOCH).days


# --- a coin's past ---------------------------------------------------------------------------------------------------


@dataclass
class Coin:
    """One contract hour by hour, `start` being the hour (since 1970) of its first candle. An hour without a trade
    is flat at the last price; after a week without one the contract is not listed, until it trades again."""
    start: int
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    last: np.ndarray          # the last price known at the end of the hour
    there: np.ndarray         # listed in this hour
    days: list[flow.Day]
    funding: dict[int, float] = field(default_factory=dict)      # hour -> the rate charged at its start
    day_funding: dict[int, float] = field(default_factory=dict)  # day -> what the bot makes of its premium that day

    def __post_init__(self) -> None:
        self.day_numbers = [row.day for row in self.days]

    def listed(self, hour: int) -> bool:
        i = hour - self.start
        return 0 <= i < len(self.there) and bool(self.there[i])

    def close(self, hour: int) -> float:
        """The price at the end of the hour: its last trade, or the one before it."""
        return float(self.last[min(hour - self.start, len(self.last) - 1)])

    def within(self, hour: int) -> tuple[float, float, float]:
        """(open, high, low) of the hour; the last price where nothing was traded."""
        if not self.listed(hour):
            return (self.close(hour),) * 3
        i = hour - self.start
        return float(self.open[i]), float(self.high[i]), float(self.low[i])

    def known(self, first: int, last: int) -> list[flow.Day]:
        """Its finished days from `first` to `last`."""
        return self.days[bisect.bisect_left(self.day_numbers, first):bisect.bisect_right(self.day_numbers, last)]


def coin(rows: Sequence[Sequence[float]], funding: Mapping[int, float] | None = None,
         day_funding: Mapping[int, float] | None = None) -> Coin:
    """From candles (hour, open, high, low, close, dollars traded, dollars aggressive buyers spent)."""
    a = np.asarray(sorted(rows), dtype=float)
    a = a[np.unique(a[:, 0], return_index=True)[1]]
    hour, traded = a[:, 0].astype(int), a[:, 5] > 0
    start, n = int(hour[0]), int(hour[-1] - hour[0]) + 1
    at = hour - start
    last = np.full(n, np.nan)
    last[at] = a[:, 4]
    filled = np.maximum.accumulate(np.where(np.isnan(last), 0, np.arange(n)))
    last = last[filled]
    there = np.zeros(n, bool)
    busy = at[traded]
    if len(busy):
        for part in np.split(busy, np.nonzero(np.diff(busy) > WEEK)[0] + 1):
            there[part[0]:part[-1] + 1] = True
    sides = []
    for column in (1, 2, 3):
        side = last.copy()
        side[at] = a[:, column]
        sides.append(side)
    days = flow.day_rows(((h * 3600, c, usd, bought) for h, _, _, _, c, usd, bought in a.tolist()), None)
    return Coin(start, *sides, last, there, days, dict(funding or {}), dict(day_funding or {}))


def estimate(premium: Mapping[int, float], every: int, first: int, last: int) -> dict[int, float]:
    """Binance's funding rate worked out from the premium index: the mean over the hours before it, the later ones
    weighing more, drawn towards 0.01% by at most 0.05%. For the hours first <= h < last at which it is charged."""
    out = {}
    for h in range(first, last):
        if h % every == 0:
            seen = [(i + 1, premium[h - every + i]) for i in range(every) if h - every + i in premium]
            if seen:
                mean = sum(w * p for w, p in seen) / sum(w for w, _ in seen)
                out[h] = (mean + min(max(0.0001 - mean, -0.0005), 0.0005)) * every / 8
    return out


# --- the world around the bot ----------------------------------------------------------------------------------------


@dataclass
class Listing:
    """What Hyperliquid's own files say about one of its coins."""
    max_leverage: float
    close: dict[int, float]                  # by day
    usd: dict[int, float]                    # dollars traded there, by day
    funding: dict[int, float]                # by hour, for the days the files know


def hyperliquid(folder: Path) -> dict[str, Listing]:
    """The files of research/hl_history.py. A day's funding is spread evenly over the hours it was charged in."""
    out = {c["coin"]: Listing(float(c["max_leverage"]), {}, {}, {})
           for c in json.loads((folder / "coins.json").read_text(encoding="utf-8"))}
    for row in _table(folder / "candles.csv.gz"):
        listing, day = out[row["coin"]], day_of(row["day"])
        listing.close[day] = float(row["close"])
        listing.usd[day] = float(row["close"]) * float(row["volume"])
    if (folder / "funding.csv.gz").exists():
        for row in _table(folder / "funding.csv.gz"):
            hours, first = int(row["hours"]), day_of(row["day"]) * 24
            out[row["coin"]].funding.update((first + h, float(row["funding"]) / hours) for h in range(24 - hours, 24))
    return out


def _table(path: Path) -> list[dict]:
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


class PastFiles:
    """The daily archive (flow_data.DayArchive) as it stood once the files of a day were read."""

    def __init__(self, coins: Mapping[str, Coin]) -> None:
        self.coins, self.day = coins, None
        self.funding: dict[str, dict[int, float]] = {}

    async def update(self, coins: Iterable[str], day: int, min_age_days: int) -> set[str]:
        self.day = day if self.day is None else max(day, self.day)
        return {name for name in coins if name in self.coins
                and [row.day for row in self.coins[name].known(day - 1, day)] == [day - 1]}

    def days(self) -> dict[str, list[flow.Day]]:
        if self.day is None:
            return {}
        known = {name: c.known(self.day - KEEP_DAYS + 1, self.day) for name, c in self.coins.items()}
        return {name: rows for name, rows in known.items() if rows}

    async def read_funding(self, coins: Iterable[str], day: int) -> set[str]:
        """What a day of the past does not have never comes, so nothing is late."""
        for name in coins:
            known = self.coins[name].day_funding
            self.funding[name] = {d: known[d] for d in range(day - max(flow.FUNDING_DAYS) + 1, day + 1) if d in known}
        return set()


class Past:
    """The venue at one moment of the past, with the calls FlowDesk makes (feeds/hyperliquid.py)."""

    name = "the past"

    def __init__(self, coins: Mapping[str, Coin], *, slip: Callable[[str, int], float],
                 hyperliquid: Mapping[str, Listing] | None = None) -> None:
        """`coins` by Binance's name without USDT. With `hyperliquid` the coins are its own, by its names, and so is
        the funding they are charged on the days its files know; on the others Binance's stands in."""
        self.listings, self.slip = hyperliquid, slip
        self.size = dict.fromkeys(coins, 1.0)
        if hyperliquid is not None:
            names = {name: (found[0].removesuffix("USDT"), found[1]) for name in hyperliquid
                     if (found := flow.contract(name))}
            self.size = {name: size for name, (base, size) in names.items() if base in coins}
            coins = {name: coins[names[name][0]] for name in self.size}
        self.coins = coins
        self.rates = {name: c.funding for name, c in coins.items()}
        for name in coins if hyperliquid is not None else ():
            own = hyperliquid[name].funding
            known = {hour // 24 for hour in own}
            self.rates[name] = {h: rate for h, rate in coins[name].funding.items() if h // 24 not in known} | own
        self.files = PastFiles(coins)
        self.held: Iterable[str] = ()
        self.moved: dict[str, float] = {}        # prices inside the hour, where the replay looks there
        self.hour, self.now = 0, 0.0

    def at(self, hour: int, second: float = LOOK_S) -> None:
        self.hour, self.now, self.moved = hour, hour * 3600.0 + second, {}

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        """Waiting for the venue's limits takes no time here."""

    def price(self, name: str) -> float:
        """The price of this moment: the last trade before the hour."""
        return self.moved.get(name) or self.coins[name].close(self.hour - 1) * self.size[name]

    def _there(self, name: str) -> bool | None:
        """Listed now (True), delisted (False) or not listed yet (None)."""
        c, day = self.coins[name], self.hour // 24
        if self.hour <= c.start:
            return None
        if self.listings is None:
            return c.listed(self.hour)
        days = self.listings[name].close
        return None if not days or day < min(days) else day <= max(days)

    def own_funding(self, first: int, last: int) -> float:
        """On what part of the days its coins were traded, `first` to `last`, Hyperliquid's own funding is known."""
        traded = known = 0
        for name in self.coins:
            listing = self.listings[name]
            days = {day for day, usd in listing.usd.items() if usd > 0 and first <= day <= last}
            traded += len(days)
            known += len(days & {hour // 24 for hour in listing.funding})
        return known / traded

    async def markets(self) -> dict[str, PerpMarket]:
        # The desk needs every coin when it notes the day's volume, ranks and trades; in between only what it holds.
        names = self.coins if self.hour % 24 in (0, STUDY_HOUR, STUDY_HOUR + 1) or not self.held else self.held
        out, yesterday = {}, self.hour // 24 - 1
        for name in names:
            there = self._there(name)
            if there is not None:
                listing = self.listings[name] if self.listings is not None else None
                usd = listing.usd.get(yesterday, 0.0) if listing else sum(
                    row.usd for row in self.coins[name].known(yesterday, yesterday))
                out[name] = PerpMarket(self.price(name), usd, listing.max_leverage if listing else LEVERAGE, not there)
        return out

    async def book(self, name: str) -> BookSnapshot:
        px, slip = self.price(name), self.slip(name, self.hour // 24 - 1)
        return BookSnapshot(name, self.now, self.name, [(px * (1 - slip), math.inf)], [(px * (1 + slip), math.inf)])

    async def candles(self, name: str, tf: str, start: float, end: float) -> list[Bar]:
        """The last candle of a finished day: all the desk asks for."""
        day = int(end // 86400) - 1
        if self.listings is not None:
            close = self.listings[name].close.get(day)
        else:
            close = next((row.close for row in self.coins[name].known(day, day)), None)
        return [] if close is None or end > self.now else [Bar(int(end) - 3600, close, close, close, close, 0.0)]

    async def funding_history(self, name: str, start: float, end: float) -> list[tuple[float, float, float]]:
        rates = self.rates[name]
        first, last = math.ceil(start / 3600), math.floor(min(end, self.now) / 3600)
        return [(h * 3600.0, rates[h], 1.0) for h in range(first, last + 1) if h in rates and h * 3600 < end]


def side_costs(coins: Mapping[str, Coin], fee: float) -> Callable[[str, int], float]:
    """Slippage of a trade by the coin's place among all of Binance's by volume (the middle day of the last 30)."""
    names = {name: i for i, name in enumerate(coins)}
    first = min(c.day_numbers[0] for c in coins.values())
    usd = np.zeros((max(c.day_numbers[-1] for c in coins.values()) - first + 1, len(coins)))
    for name, i in names.items():
        for row in coins[name].days:
            usd[row.day - first, i] = row.usd
    places: dict[int, np.ndarray] = {}

    def slip(name: str, day: int) -> float:
        if day not in places:
            size = np.median(usd[max(0, day - first - 29):day - first + 1], axis=0)
            places[day] = np.argsort(np.argsort(-size, kind="stable")) + 1
        return next(cost for place, cost in SIDE_COST if places[day][names[name]] <= place) - fee

    return slip


# --- the replay ------------------------------------------------------------------------------------------------------


@dataclass
class Replayed:
    start: float                             # the paper money it began with
    hours: list[int]
    equity: list[float]                      # at the end of each hour
    worst: list[float]                       # with every trade at its worst price of the hour at once
    trades: list[ClosedTrade]                # closed, piece by piece
    open: list[Position]
    marks: dict[str, float]                  # the last price of what is still open
    refills: list[tuple[float, float]]       # paper money added on the way: (time, dollars)
    rankings: dict[int, dict[str, float]]
    messages: list[str]

    @property
    def held(self) -> int:
        return len(self.open)

    @property
    def added(self) -> dict[int, float]:
        """The paper money added on the way, by hour (the account is looked at once an hour)."""
        return {int(ts // 3600): usd for ts, usd in self.refills}


async def replay(venue: Past, pcfg: Mapping, first_day: int, last_day: int,
                 progress: Callable[[int, float], None] = lambda day, equity: None) -> Replayed:
    """The account from the trades of `first_day` to the end of `last_day`."""
    cfg, ram = pcfg["flow"], Path("/dev/shm")
    hours, equity, worst, rankings, messages = [], [], [], {}, []
    with tempfile.TemporaryDirectory(dir=ram if ram.is_dir() else None) as tmp:
        store = PerpsStore(Path(tmp) / "replay.sqlite")
        begin = first_day * 24 + cfg["hour_utc"]
        venue.at(begin)
        desk = FlowDesk(pcfg, store, venue, None, clock=venue.clock, sleep=venue.sleep, say=messages.append,
                        archive=venue.files)
        book = desk.book
        for hour in range(begin, (last_day + 1) * 24):
            venue.at(hour)
            venue.held = tuple(book.positions)
            await desk.watch(venue.now)
            if hour % 24 == STUDY_HOUR or hour == begin:
                await desk.study(venue.now)
                if desk.ranking is not None:
                    rankings[desk.ranking.day] = desk.ranking.score
                if hour == begin:
                    await desk.watch(venue.now)          # the first ranking of all is traded at once
            for name in [name for name, pos in book.positions.items() if pos.side == "short"]:
                await _squeeze(desk, venue, name, cfg["cut_back"])
                await _fall(desk, venue, name, cfg["short_profit"])
            ends, falls = {}, {}
            for name, pos in book.positions.items():
                _, high, low = venue.coins[name].within(hour)
                ends[name] = venue.coins[name].close(hour) * venue.size[name]
                falls[name] = (low if pos.side == "long" else high) * venue.size[name]
            hours.append(hour)
            equity.append(book.equity(ends))
            worst.append(min(equity[-1], book.equity(falls)))
            if hour % 24 == 23:
                progress(hour // 24, equity[-1])
        out = Replayed(cfg["starting_equity"], hours, equity, worst, store.trades(flow.BOOK),
                       store.positions(flow.BOOK), ends, book.refills, rankings, messages)
        store.close()
    return out


async def _squeeze(desk: FlowDesk, venue: Past, name: str, most: float) -> None:
    """The bot looks at its shorts every minute, the replay knows the hour's top: let it look where a short got too
    large. With the other coins still, that is where its worth passes `most` times its share of an account it is
    draining."""
    opened, top, _ = (px * venue.size[name] for px in venue.coins[name].within(venue.hour))
    while pos := desk.book.positions.get(name):
        account = desk.book.equity(desk.marks) + pos.qty * desk.marks[name]       # what it were at a price of zero
        part = most * pos.meta["share"]
        limit = part * account / (pos.qty * (1 + part))
        if not top > limit:
            return
        venue.at(venue.hour, 1800)
        venue.moved[name] = desk.marks[name] = max(limit, opened) * (1 + BEYOND)
        cuts = len(desk.book.store.trades(flow.BOOK))
        await desk._guard(venue.now)
        if len(desk.book.store.trades(flow.BOOK)) == cuts:
            return


async def _fall(desk: FlowDesk, venue: Past, name: str, least: float) -> None:
    """The same for the hour's low: let the bot look where a short's coin has fallen far enough to take the profit."""
    pos = desk.book.positions.get(name)
    opened, _, low = (px * venue.size[name] for px in venue.coins[name].within(venue.hour))
    if pos is None or not least or low > pos.entry * (1 - least):
        return
    level = min(pos.entry * (1 - least), opened) * (1 - 1e-9)           # a hair lower: rounding must not hide it
    venue.at(venue.hour, 1800)
    desk.marks[name], venue.moved[name] = level, level * (1 + BEYOND)
    await desk._guard(venue.now)


# --- the report ------------------------------------------------------------------------------------------------------


def growth(first_hour: int, equity: Sequence[float], worst: Sequence[float], start: float,
           added: Mapping[int, float]) -> tuple[list[float], list[float]]:
    """What the first dollars alone became: from the hour in which money is added, the account counts for the part
    of it that was there before. An account run into the ground counts for one cent."""
    ends, lows, part, before = [], [], 1.0, start
    for hour, (value, low) in enumerate(zip(equity, worst), first_hour):
        if hour in added:
            before = max(before, 0.01)
            part *= before / (before + added[hour])
        ends.append(value * part)
        lows.append(low * part)
        before = value
    return ends, lows


def numbers(first_hour: int, equity: Sequence[float], worst: Sequence[float], start: float,
            added: Mapping[int, float] | None = None) -> dict:
    """What an account did, from its worth at the end of every hour from `first_hour` on. The money `added` in some
    of those hours is no growth."""
    equity, worst = growth(first_hour, equity, worst, start, added or {})
    by_day: dict[int, float] = {}
    high, fall = start, 0.0
    for i, (value, low) in enumerate(zip(equity, worst)):
        fall = max(fall, 1 - low / high)
        high = max(high, value)
        by_day[(first_hour + i) // 24] = value
    days = sorted(by_day)
    moves = [by_day[d] / before - 1 for d, before in zip(days, [start, *by_day.values()])]
    best, since, under = start, days[0], 0
    for d in days:
        if by_day[d] > best:
            under, best, since = max(under, d - since), by_day[d], d
    end, last = by_day[days[-1]], EPOCH + timedelta(days=days[-1])
    ago = {n: by_day.get((_months_before(last, n) - EPOCH).days) for n in (12, 18, 24)}
    months = _periods(by_day, start, 7)
    spread = statistics.stdev(moves) if len(moves) > 1 else 0.0
    return {"first": iso(days[0]), "last": iso(days[-1]), "times": end / start, "years": _periods(by_day, start, 4),
            "months": {n: end / value for n, value in ago.items() if value},
            "fall": fall, "worst_day": min(moves), "worst_month": min(months.values()) - 1,
            "days_up": sum(m > 0 for m in moves) / len(moves),
            "months_up": sum(m > 1 for m in months.values()) / len(months), "month_list": months,
            "under_high": max(under, days[-1] - since), "starts": starts([by_day[d] for d in days]),
            "sharpe": statistics.fmean(moves) / spread * math.sqrt(365) if spread else None}


def starts(worth: Sequence[float]) -> dict[str, dict]:
    """Had the account started at the end of any other of these days: how often it was up so long after its start,
    where nine in ten of the starts then stood, and the worst of them. (flow.NORMAL says the second for every age, from
    the replay on Hyperliquid's coins at 2x.)"""
    out, worth = {}, np.asarray(worth, dtype=float)
    for age, days in AGES.items():
        if len(worth) > days:
            made = worth[days:] / worth[:-days] - 1
            low, high = np.quantile(made, (0.05, 0.95))
            out[age] = {"up": float((made > 0).mean()), "low": float(low), "high": float(high),
                        "worst": float(made.min())}
    return out


def _months_before(d: date, months: int) -> date:
    """The same date `months` earlier (the month's last day where it has no such date)."""
    y, m = divmod(d.year * 12 + d.month - 1 - months, 12)
    for day in range(d.day, 27, -1):
        try:
            return date(y, m + 1, day)
        except ValueError:
            pass
    return date(y, m + 1, d.day)


def _periods(by_day: Mapping[int, float], start: float, letters: int) -> dict[str, float]:
    """Growth in each year (4 letters of the date) or month (7)."""
    ends = {iso(d)[:letters]: value for d, value in sorted(by_day.items())}
    return {name: value / before for (name, value), before in zip(ends.items(), [start, *ends.values()])}


def about_trades(r: Replayed, best: int = BEST) -> dict:
    """The trades as a person counts them: one from its opening to its last piece. `share` adds up what they made as a
    part of the account each started from, so that a trade of the small account at the start counts like one of the
    large account at the end; `without_best` is that sum without the `best` best of them."""
    whole: dict[str, list[ClosedTrade]] = {}
    for t in r.trades:
        whole.setdefault(t.id, []).append(t)
    running = {pos.id: pos for pos in r.open}
    done = [pieces for key, pieces in whole.items() if key not in running]
    share = {side: dict.fromkeys(("price", "funding", "fees"), 0.0) for side in ("long", "short")}
    made = []
    for key in whole.keys() | running.keys():
        pieces, pos = whole.get(key, []), running.get(key)
        side, entry, part = (pos.side, pos.entry, pos.meta["share"]) if pos else (
            pieces[0].side, pieces[0].entry, pieces[0].meta["share"])
        account = (math.fsum(t.qty for t in pieces) + (pos.qty if pos else 0.0)) * entry / part
        sums = {"price": math.fsum(t.gross for t in pieces) + (pos.unrealized(r.marks[pos.symbol]) if pos else 0.0),
                "funding": -math.fsum(t.funding for t in pieces) - (pos.funding_paid if pos else 0.0),
                "fees": -math.fsum(t.fees for t in pieces) - (pos.fees_paid if pos else 0.0)}
        for name, usd in sums.items():
            share[side][name] += usd / account
        made.append(math.fsum(sums.values()) / account)
    return {"closed": len(done), "open": len(r.open), "cuts": sum(t.partial for t in r.trades),
            "taken": sum(t.reason == "take_profit" for t in r.trades),
            "won": sum(math.fsum(t.net for t in p) > 0 for p in done) / len(done) if done else None,
            "days_held": statistics.median((p[-1].closed_at - p[0].opened_at) / 86400 for p in done) if done else None,
            "share": share, "without_best": math.fsum(sorted(made, reverse=True)[best:]),
            "fees": math.fsum(t.fees for t in r.trades) + math.fsum(p.fees_paid for p in r.open),
            "funding": math.fsum(t.funding for t in r.trades) + math.fsum(p.funding_paid for p in r.open)}


def report(title: str, r: Replayed, note: str = "") -> str:
    n, t = numbers(r.hours[0], r.equity, r.worst, r.start, r.added), about_trades(r)
    pct = lambda x: "n/a" if x is None else f"{x:.0%}"                                   # noqa: E731
    signed = lambda x: f"{round(x, 2) + 0.0:+.0%}"                                       # noqa: E731
    put_in = r.start + math.fsum(usd for _, usd in r.refills)
    side = {name: math.fsum(parts.values()) for name, parts in t["share"].items()}
    kind = {name: math.fsum(parts[name] for parts in t["share"].values()) for name in ("price", "funding", "fees")}
    before, unseen = (SEEN - EPOCH).days * 24 - r.hours[0], []
    if before > 0:
        fresh = numbers(r.hours[0], r.equity[:before], r.worst[:before], r.start, r.added)
        unseen.append(f"| Before {SEEN:%B %Y}, where nobody had looked | x{fresh['times']:,.2f}, largest fall "
                      f"{pct(fresh['fall'])} |")
    lines = [f"# {title}", "",
             f"{n['first']} to {n['last']}, paper money, after fees, slippage and funding. {note}".rstrip(), "",
             "| | |", "|---|---|",
             f"| Account | ${put_in:,.0f} became **${r.equity[-1]:,.0f}** |",
             f"| Growth | **x{n['times']:,.2f}** |",
             *(f"| Last {m} months | x{x:,.2f} |" for m, x in n["months"].items()),
             "| By year | " + " · ".join(f"{y} x{x:.2f}" for y, x in n["years"].items()) + " |",
             *unseen,
             f"| Largest fall | {pct(n['fall'])}, every trade at its worst price of the hour |",
             f"| Worst day, worst month | {signed(n['worst_day'])}, {signed(n['worst_month'])} |",
             f"| Up | {pct(n['days_up'])} of days, {pct(n['months_up'])} of months |",
             f"| Longest wait for a new high | {n['under_high']} days |",
             f"| Sharpe ratio | {n['sharpe']:.2f} |" if n["sharpe"] is not None else "| Sharpe ratio | n/a |",
             f"| Trades | {t['closed']:,} closed, {pct(t['won'])} of them won, held {t['days_held'] or 0:.0f} days in "
             f"the middle; {t['open']} open; {t['cuts']:,} cut back; {t['taken']:,} short"
             f"{' taken at its target' if t['taken'] == 1 else 's taken at their target'} |",
             f"| All trades added up* | {signed(sum(side.values()))}: longs {signed(side['long'])}, shorts "
             f"{signed(side['short'])} |",
             f"| Of that | prices {signed(kind['price'])}, funding {signed(kind['funding'])}, fees "
             f"{signed(kind['fees'])} |",
             f"| Without the best {BEST} trades | {signed(t['without_best'])} |",
             f"| Paper top-ups | {len(r.refills)} |", "",
             "\\* each as a part of the account it started from, without compounding", "",
             "Growth by month:", "", "| | " + " | ".join(f"{m:02}" for m in range(1, 13)) + " |", "|---" * 13 + "|"]
    for y in n["years"]:
        cells = [n["month_list"].get(f"{y}-{m:02}") for m in range(1, 13)]
        lines.append(f"| {y} | " + " | ".join("" if x is None else signed(x - 1) for x in cells) + " |")
    if n["starts"]:
        lines += ["", "Started at the end of any other of these days (the starts overlap):", "",
                  "| Time since the start | Up | Nine in ten stood between | Worst |", "|---|---|---|---|",
                  *(f"| {age} | {pct(x['up'])} | {signed(x['low'])} to {signed(x['high'])} | {signed(x['worst'])} |"
                    for age, x in n["starts"].items())]
    return "\n".join(lines) + "\n"


def picture(title: str, r: Replayed) -> bytes:
    """What the first dollars became by the end of every day, and how far they were below their high at the day's
    worst moment."""
    from matplotlib import dates, ticker
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    ink, muted, grid, line, wash = "#191919", "#666666", "#e8e8e8", "#257de0", "#cce3fd"
    equity, worst = growth(r.hours[0], r.equity, r.worst, r.start, r.added)
    high = np.maximum.accumulate(np.maximum(equity, r.start))
    fall = np.asarray(worst) / np.concatenate([[r.start], high[:-1]]) - 1
    ends = [i for i, hour in enumerate(r.hours) if hour % 24 == 23]
    days = [EPOCH + timedelta(days=r.hours[i] // 24) for i in ends]
    worth = [equity[i] for i in ends]
    low = [100 * min(0.0, *fall[max(0, i - 23):i + 1]) for i in ends]
    fig = Figure(figsize=(10, 7), dpi=200, facecolor="white")
    canvas = FigureCanvasAgg(fig)
    top, under = fig.subplots(2, 1, sharex=True, gridspec_kw={"height_ratios": [3, 1], "hspace": 0.12, "left": 0.085,
                                                              "right": 0.885, "top": 0.86, "bottom": 0.075})
    top.set_yscale("log")
    top.plot(days, worth, color=line, lw=2, solid_joinstyle="round")
    top.plot(days[-1], worth[-1], "o", ms=9, mfc=line, mec="white", clip_on=False)
    top.annotate(f"${worth[-1]:,.0f}", (days[-1], worth[-1]), xytext=(10, 0), textcoords="offset points", va="center",
                 fontsize=13, fontweight="bold", color=ink, annotation_clip=False)
    a, b = min(*worth, r.start) * 0.85, max(*worth, r.start) * 1.2
    steps = (1,) if b / a > 300 else (1, 2, 5)
    ticks = [m * 10 ** e for e in range(0, 12) for m in steps if a <= m * 10 ** e <= b]
    top.set_ylim(a, b)
    top.yaxis.set_major_locator(ticker.FixedLocator(ticks))
    short = lambda x: f"${x / 1e6:g}M" if x >= 1e6 else f"${x / 1e3:g}K" if x >= 1e3 else f"${x:g}"      # noqa: E731
    top.yaxis.set_major_formatter(lambda x, _: short(x))
    top.yaxis.set_minor_locator(ticker.NullLocator())
    under.fill_between(days, low, 0, color=wash, lw=0)
    under.plot(days, low, color=line, lw=1)
    under.set_ylim(min(-10.0, min(low) * 1.08), 0)
    under.yaxis.set_major_locator(ticker.MaxNLocator(3, steps=[1, 2, 5]))
    under.yaxis.set_major_formatter(lambda x, _: f"{x:.0f}%")
    if len(days) > 500:
        under.xaxis.set_major_locator(dates.YearLocator())
        under.xaxis.set_major_formatter(dates.DateFormatter("%Y"))
    under.set_xlim(days[0], days[-1])
    under.set_title("Below its high at the worst moment of the day", loc="left", fontsize=10.5, color=muted)
    for ax in (top, under):
        ax.set_axisbelow(True)
        ax.grid(axis="y", color=grid, lw=1)
        ax.tick_params(length=0, labelsize=10.5, labelcolor=muted, pad=7)
        ax.spines[:].set_visible(False)
    fig.text(0.085, 0.945, title, fontsize=17, fontweight="bold", color=ink, va="center")
    more = " and without the money added later" if r.refills else ""
    fig.text(0.085, 0.9, f"What ${r.start:,.0f} of paper money became, after fees, slippage and funding{more}",
             fontsize=11.5, color=muted, va="center")
    data = io.BytesIO()
    canvas.print_png(data)
    return data.getvalue()


def save(out: Path, title: str, r: Replayed, note: str = "") -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.md").write_text(report(title, r, note), encoding="utf-8")
    (out / "account.png").write_bytes(picture(title, r))
    found = {"account": numbers(r.hours[0], r.equity, r.worst, r.start, r.added), "trades": about_trades(r)}
    (out / "numbers.json").write_text(json.dumps(found, indent=1), encoding="utf-8")
    with (out / "days.csv").open("w", encoding="utf-8", newline="") as f:
        table = csv.writer(f, lineterminator="\n")
        table.writerow(["day", "equity", "worst"])
        for i in range(0, len(r.hours)):
            if r.hours[i] % 24 == 23:
                low = min(r.worst[max(0, i - 23):i + 1])
                table.writerow([iso(r.hours[i] // 24), f"{r.equity[i]:.2f}", f"{low:.2f}"])
    with gzip.open(out / "trades.csv.gz", "wt", encoding="utf-8", newline="") as f:
        table = csv.writer(f, lineterminator="\n")
        table.writerow("coin side opened closed entry exit dollars net fees funding why".split())
        when = lambda ts: datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M")   # noqa: E731
        for t in r.trades:
            table.writerow([t.symbol, t.side, when(t.opened_at), when(t.closed_at), f"{t.entry:.8g}", f"{t.exit:.8g}",
                            f"{t.qty * t.entry:.2f}", f"{t.net:.2f}", f"{t.fees:.2f}", f"{t.funding:.2f}", t.reason])
    day = max(r.rankings)
    (out / "last-ranking.json").write_text(json.dumps({"day": iso(day), "score": r.rankings[day]}, indent=1),
                                           encoding="utf-8")


# --- Binance's public archive ----------------------------------------------------------------------------------------

BUCKET = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"     # its storage, whose contents can be listed
PERPS, SPOT = "data/futures/um", "data/spot"
OLDER = ("2018-01-01", "2020-12-31")
HOUR_MS = 3_600_000
PARTS = 32                    # the coins are shared out in so many parts, so that no core waits long for the last one


def _ask(client: httpx.Client) -> Callable:
    def get(url: str, params: dict | None = None) -> bytes | None:
        """The answer's bytes, None when there is no such file."""
        for i in range(12):
            try:
                r = client.get(url, params=params)
                if r.status_code == 200:
                    return r.content
                if r.status_code == 404:
                    return None
            except httpx.HTTPError:
                pass
            time.sleep(0.4 * (i + 1))
        raise RuntimeError(f"the archive does not answer: {url}")
    return get


class Archive:
    """A market's hourly candles, and the perps' funding and premium, up to and including `last_day`, kept under
    `folder`."""

    def __init__(self, folder: Path, last_day: int, get: Callable, market: str = PERPS) -> None:
        self.folder, self.last_day, self.get, self.market = Path(folder) / iso(last_day), last_day, get, market
        self.folder.mkdir(parents=True, exist_ok=True)

    def names(self, quote: str = "USDT") -> list[str]:
        """The coins with a contract or pair in `quote`."""
        found = self._list(f"{self.market}/monthly/klines/", delimiter="/")
        return [m[1] for name in found
                if (m := re.fullmatch(rf"([0-9A-Z]+){quote}", name.rstrip("/").rsplit("/", 1)[-1]))]

    def candles(self, ticker: str) -> list[tuple]:
        """(hour, open, high, low, close, money traded, money aggressive buyers spent)."""
        end = (self.last_day + 1) * 24
        rows = [(int(r[0]) // HOUR_MS, *(float(r[i]) for i in (1, 2, 3, 4, 7, 10)))
                for r in self._rows(self._both("klines", ticker, "/1h"))]
        return [r for r in rows if r[0] < end]

    def pair(self, ticker: str) -> list[list[float]]:
        """The candles of a spot pair."""
        kept = self.folder / f"{ticker}.npy"
        if not kept.exists():
            np.save(kept, np.array(self.candles(ticker), dtype=float).reshape(-1, 7))
        return np.load(kept, allow_pickle=False).tolist()

    def coin(self, name: str) -> Coin | None:
        kept = self.folder / f"{name}.npz"
        if not kept.exists():
            rows, funding = self._read(f"{name}USDT")
            by_day = self._day_funding(f"{name}USDT") if rows else {}
            pairs = {what: np.array(sorted(known.items()), dtype=float).reshape(-1, 2)
                     for what, known in (("funding", funding), ("day_funding", by_day))}
            np.savez_compressed(kept, rows=np.array(rows, dtype=float).reshape(-1, 7), **pairs)
        with np.load(kept, allow_pickle=False) as z:
            rows, *known = z["rows"], *({int(t): rate for t, rate in z[what].tolist()}
                                        for what in ("funding", "day_funding"))
        return coin(rows.tolist(), *known) if len(rows) else None

    def _day_funding(self, ticker: str) -> dict[int, float]:
        """The funding the bot ranks by, made of the premium by the minute with its own code."""
        rows = self._rows(self._both("premiumIndexKlines", ticker, "/1m"))
        return flow.day_funding(row for r in rows if (row := history._premium(r)))

    def _read(self, ticker: str) -> tuple[list, dict[int, float]]:
        rows, end = self.candles(ticker), (self.last_day + 1) * 24
        # calc_time is stamped a few milliseconds late
        paid = [(round(int(r[0]) / HOUR_MS), float(r[2]))
                for r in self._rows(self._months("fundingRate", ticker, ""))]
        funding = {h: rate for h, rate in paid if h < end}
        if rows and funding:
            charged = sorted(funding)
            gaps = [b - a for a, b in zip(charged[-13:], charged[-12:])]
            every = int(statistics.median(gaps)) if gaps else 8
            first = max(charged[-1] + 1, (self.last_day - 62) * 24)
            if first < end:
                files = self._days("premiumIndexKlines", ticker, "/1h", iso(first // 24 - 1))
                premium = {int(r[0]) // HOUR_MS: (float(r[1]) + float(r[4])) / 2 for r in self._rows(files)}
                funding |= estimate(premium, every, first, min(end, rows[-1][0] + 1))
        return rows, funding

    def _both(self, kind: str, ticker: str, tf: str) -> list[str]:
        """The files of whole months, then of the days after the last of them."""
        names = self._months(kind, ticker, tf)
        month = names[-1][-11:-4] if names else None
        return names + (self._days(kind, ticker, tf, f"{month}-31") if month and month < iso(self.last_day)[:7] else [])

    def _months(self, kind: str, ticker: str, tf: str) -> list[str]:
        return [name for name in self._list(f"{self.market}/monthly/{kind}/{ticker}{tf}/")
                if name[-11:-4] <= iso(self.last_day)[:7]]

    def _days(self, kind: str, ticker: str, tf: str, after: str) -> list[str]:
        """The files of the days after `after`."""
        folder = f"{self.market}/daily/{kind}/{ticker}{tf}/"
        names = self._list(folder, marker=f"{folder}{ticker}{tf.replace('/', '-')}-{after}.zip.CHECKSUM")
        return [name for name in names if name[-14:-4] <= iso(self.last_day)]

    def _list(self, prefix: str, **more: str) -> list[str]:
        tag, out, marker = "Prefix" if "delimiter" in more else "Key", [], more.pop("marker", "")
        while True:
            asked = {"prefix": prefix, "max-keys": "1000", **more} | ({"marker": marker} if marker else {})
            page = self.get(BUCKET, asked)
            text = (page or b"").decode()
            found = [name for name in re.findall(rf"<{tag}>([^<]+)</{tag}>", text) if name != prefix]
            out += found
            if "<IsTruncated>true" not in text or not found:
                return [name for name in out if tag == "Prefix" or name.endswith(".zip")]
            marker = found[-1]

    def _rows(self, names: Iterable[str]) -> Iterator[list[str]]:
        for name in names:
            data = self.get(f"{BUCKET}/{urllib.parse.quote(name)}")
            if data:
                with zipfile.ZipFile(io.BytesIO(data)) as z, z.open(z.namelist()[0]) as f:
                    yield from (row for row in csv.reader(io.TextIOWrapper(f, "utf-8")) if row and row[0][:1].isdigit())


def not_crypto() -> set[str]:
    lines = Path(__file__).with_name("not_crypto.txt").read_text(encoding="utf-8").splitlines()
    return {name for line in lines if not line.startswith("#") for name in line.split()}


def fetch(folder: Path, last_day: int, only: Collection[str] | None = None) -> dict[str, Coin]:
    """Every perp of the archive that is crypto (not_crypto.txt names the others), or `only` some. One process a core
    reads them: the premium by the minute has some 700 million lines."""
    skip = not_crypto()
    with _online() as (get, _):
        names = [name for name in Archive(folder, last_day, get).names()
                 if name not in skip and (only is None or name in only)]
    with multiprocessing.get_context("fork").Pool() as pool:
        parts = pool.starmap(_coins, [(folder, last_day, names[i::PARTS]) for i in range(PARTS)], chunksize=1)
    return {name: part[name] for name in names for part in parts if name in part}


def _coins(folder: Path, last_day: int, names: Sequence[str]) -> dict[str, Coin]:
    with _online() as (get, each):
        found = zip(names, each(Archive(folder, last_day, get).coin, names))
        return {name: c for name, c in found if c is not None and c.days}


def older(folder: Path, get: Callable, each: Callable = map) -> dict[str, Coin]:
    """The coins of the years in OLDER, each from its spot pairs with USDT and with bitcoin."""
    archive, skip = Archive(Path(folder) / "spot", day_of(OLDER[1]), get, SPOT), not_crypto()
    listed = [set(archive.names(quote)) for quote in ("USDT", "BTC")]
    names = sorted(name for name in listed[0] | listed[1]
                   if name not in skip and not re.search("(UP|DOWN|BULL|BEAR)$", name))       # leveraged tokens
    bitcoin = archive.pair("BTCUSDT")

    def one(name: str) -> Coin | None:
        usdt, btc = (archive.pair(name + quote) if name in known else []
                     for quote, known in zip(("USDT", "BTC"), listed))
        rows = in_dollars(usdt, btc, bitcoin)
        return coin(rows) if rows else None

    return {name: c for name, c in zip(names, each(one, names)) if c is not None and c.days}


def in_dollars(usdt: Iterable[Sequence], btc: Iterable[Sequence], bitcoin: Iterable[Sequence]) -> list[tuple]:
    """A coin's candles in dollars from those of its pairs with USDT and with bitcoin. The price is that of the pair
    with the longer past, the other's where that one has none; the dollars are those of both."""
    worth = {row[0]: (row[1], row[4]) for row in bitcoin}
    ours, theirs = {row[0]: tuple(row[1:]) for row in usdt}, {}
    for hour, opened, high, low, close, traded, bought in btc:
        if hour in worth:
            a, b = worth[hour]
            theirs[hour] = (opened * a, high * max(a, b), low * min(a, b), close * b, traded * b, bought * b)
    first, second = (theirs, ours) if len(theirs) >= len(ours) else (ours, theirs)
    out = []
    for hour in sorted(first.keys() | second.keys()):
        known = [pair[hour] for pair in (first, second) if hour in pair]
        out.append((hour, *known[0][:4], *(sum(row[i] for row in known) for i in (4, 5))))
    return out


@contextmanager
def _online() -> Iterator[tuple[Callable, Callable]]:
    """(what asks the archive, what does so for many coins at once)."""
    with (httpx.Client(timeout=40, limits=httpx.Limits(max_connections=32, max_keepalive_connections=32)) as client,
          ThreadPoolExecutor(32) as pool):
        yield _ask(client), pool.map


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data", type=Path, required=True, help="where Binance's files are kept")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--last", default=(datetime.now(timezone.utc) - timedelta(days=2)).date().isoformat())
    ap.add_argument("--hyperliquid", type=Path, help="a folder of research/hl_history.py: replay its coins too")
    ap.add_argument("--older", action="store_true", help="replay Binance's spot coins from 2018 to 2020 too")
    ap.add_argument("--gross", type=float, nargs="+", default=[PERPS_DEFAULTS["flow"]["gross"]],
                    help="dollars held per dollar of the account, one replay for each (default: what the bot holds)")
    ap.add_argument("--first", help="first day of trading (default 2021-01-01, on Hyperliquid's coins 2023-08-01)")
    ap.add_argument("--coins", help="only these coins of Binance's, by name without USDT, for a quick try")
    a = ap.parse_args()
    begun, last = time.monotonic(), day_of(a.last)
    say = lambda text: print(f"{time.monotonic() - begun:6.0f} s  {text}", file=sys.stderr, flush=True)     # noqa: E731
    coins = fetch(a.data, last, a.coins and set(a.coins.split(",")))
    with _online() as (get, each):
        before = older(a.data, get, each) if a.older else {}
    say(f"{len(coins)} coins read" + (f", and {len(before)} of the years before" if a.older else ""))
    fee = PERPS_DEFAULTS["costs"]["taker_fee"]
    slip = side_costs(coins, fee)

    def world(which: str) -> tuple[Past, int, int, str, str]:
        """(the venue, the first and the last day, whose coins, a note for the report)."""
        if which == "older":
            note = ("Spot prices and volumes: no funding, a ranking by the buyers alone, and shorts that nobody could "
                    "have opened then.")
            return Past(before, slip=side_costs(before, fee)), *map(day_of, OLDER), "Binance's older coins", note
        if which == "binance":
            note = "Every perp it ever listed, the dead ones included."
            return Past(coins, slip=slip), day_of(a.first or "2021-01-01"), last, "Binance's coins", note
        listings = hyperliquid(a.hyperliquid)
        names = {name: found[0].removesuffix("USDT") for name in listings if (found := flow.contract(name))}
        past = Past(coins, slip=lambda name, day: slip(names[name], day), hyperliquid=listings)
        since = day_of(a.first or "2023-08-01")
        note = (f"Its list as it stood each day. Funding: its own on {past.own_funding(since, last):.0%} of the days "
                f"its coins were traded, Binance's on the rest.")
        return past, since, last, "Hyperliquid's coins", note

    def one(which: str, gross: float) -> None:
        venue, first_day, last_day, whose, note = world(which)
        pcfg = copy.deepcopy(PERPS_DEFAULTS)
        pcfg["flow"] |= {"enabled": True, "gross": gross}
        title = f"Follow the buyers on {whose}, {gross:g}x"
        r = asyncio.run(replay(venue, pcfg, first_day, last_day,
                               lambda day, worth: day % 180 or say(f"{title}: {iso(day)} ${worth:,.0f}")))
        save(a.out / f"{which}-{gross:g}x", title, r, note)
        print(report(title, r, note), flush=True)

    fork = multiprocessing.get_context("fork")                       # the coins are shared, not copied
    worlds = ["hyperliquid"] * bool(a.hyperliquid) + ["binance"] + ["older"] * a.older
    runs = [fork.Process(target=one, args=(which, gross)) for which in worlds for gross in a.gross]
    for run in runs:
        run.start()
    for run in runs:
        run.join()
    sys.exit(any(run.exitcode for run in runs))


if __name__ == "__main__":
    main()
