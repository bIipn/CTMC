"""flow.py: the rules of the "follow the buyers" book, a paper account of its own beside the desk's books.

The idea: a trade has an aggressive side, the one that pays the other's price to get in now. Over a week and a
month the coins whose buyers are the aggressive side keep doing better than the coins whose sellers are, and so do
the coins whose shorts pay the longs (funding). Of 55 ideas tested on every perp Binance ever listed, the dead ones
included, these two held up in every period. So once a day:

  1. rank the 100 most traded coins by four numbers that count alike: the share of the dollars traded that
     aggressive buyers spent, over 7 and over 30 days, and the funding of the last 3 and 7 days (lower is better);
  2. hold the ten best long and the ten worst short; a trade is opened in the top or bottom tenth and kept until
     its coin leaves the top or bottom quarter;
  3. size every trade so that a calm coin gets more and a wild one less, about twice the account in all;
  4. cut a trade that has grown past twice its share back to it, a short at once, because a squeezed short is the
     one thing that can sink the account;
  5. close a short as soon as its coin has fallen by a quarter, and leave that coin alone for five days: a short
     can win little more from there, and in the tests taking the profit made more than holding on.

No stops, and no target on longs: every stop tested did worse, on longs and on shorts, and so did targets that end
the few longs that run far. How it was tested, with its bad years and the falls to expect, is in setups/README.md.
This module holds the rules only, no network and no store; flow_desk.py fetches the numbers and keeps the account.
"""
from __future__ import annotations

import math
import re
import statistics
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import NamedTuple

BOOK = "flow"                 # the account's name in the store, where the other books' names are
DAY_S = 86400
MIN_COINS = 30                # fewer coins than this to rank means the numbers are broken, not the market small
VOLUME_DAYS = 30              # a coin's size is the middle one of its last 30 days of dollars traded
VOL_DAYS, VOL_KNOWN = 30, 20  # volatility over 30 days, at least 20 of them known
BUYER_DAYS = (7, 30)
FUNDING_DAYS = (3, 7)
FUNDED_S = 8 * 3600           # Binance's funding is a rate for eight hours
USUAL_RATE, DRAWN = 0.0001, 0.0005            # its usual rate, and how far at most a premium is drawn towards it

# Nine in ten accounts stood between these two so many days after their start, whatever day of the replay on
# Hyperliquid's coins they started on (August 2023 to December 2026, at the settings of PERPS_DEFAULTS): the share
# of the money they started with that was lost or made.
NORMAL = ((1, -0.03, 0.04), (3, -0.05, 0.07), (7, -0.07, 0.11), (14, -0.08, 0.18), (30, -0.09, 0.32), (60, -0.09, 0.58),
          (91, -0.08, 0.89), (120, -0.05, 1.26), (182, -0.03, 1.92), (270, 0.08, 3.17), (365, 0.37, 5.12))

_NAME = re.compile(r"[A-Za-z0-9]{1,20}")
_THOUSANDS = re.compile(r"k[A-Z0-9]+")
# Hyperliquid's "k" coins are a thousand of the coin, and so are Binance's 1000 contracts, except these: Binance
# lists the single coin.
_SINGLE = {"kNEIRO": "NEIRO", "kDOGS": "DOGS"}
_GOLD = {"PAXG", "XAUT"}      # tokens that follow the metal: only crypto was tested, only crypto takes part


class Day(NamedTuple):
    """What one finished UTC day of a coin's trading on Binance leaves behind."""
    day: int                  # days since 1970-01-01
    usd: float                # dollars traded
    bought: float             # of them, the dollars aggressive buyers spent
    vol: float | None         # realised volatility: root of the summed squared hourly moves; None = not known
    close: float              # the last price


@dataclass(frozen=True)
class Ranking:
    day: int                  # the finished day it was made from
    score: dict[str, float]   # every coin that takes part, 0 (sold hardest) to 1 (bought hardest)
    vol: dict[str, float]     # their volatility a day over the last month
    median_vol: float


@dataclass(frozen=True)
class Held:
    side: str
    usd: float                # what the position is worth now
    share: float              # its share of the account, set when it was opened
    moved: float = 0.0        # the coin's price against the entry: 0.5 = half as much again, -0.25 = a quarter less


@dataclass(frozen=True)
class Order:
    coin: str
    action: str               # close | cut | open
    side: str                 # of the position: long | short
    usd: float                # dollars to trade; for a close, all of it
    share: float
    reason: str               # an exit code of models.EXIT_REASONS, or "ranked" for an open


def day_rows(hours: Iterable[tuple[float, float, float, float]], before: float | None) -> list[Day]:
    """Days from hourly rows (open time, close, dollars traded, dollars aggressive buyers spent). `before` is the
    last price before the first row, None when there is none. An hour without a candle is an hour without a move."""
    out: list[Day] = []
    day, usd, bought, moves, last = None, [], [], [], before
    for t, close, dollars, buys in sorted(hours):
        if int(t // DAY_S) != day:
            if day is not None:
                out.append(_day(day, usd, bought, moves, last))
            day, usd, bought, moves = int(t // DAY_S), [], [], []
        if last is not None:
            moves.append(math.log(close / last))
        usd.append(dollars)
        bought.append(buys)
        last = close
    if day is not None:
        out.append(_day(day, usd, bought, moves, last))
    return out


def _day(day: int, usd: list, bought: list, moves: list, close: float) -> Day:
    return Day(day, math.fsum(usd), math.fsum(bought), math.sqrt(math.fsum(m * m for m in moves)) if moves else None,
               close)


def day_funding(premium: Iterable[tuple[float, float]]) -> dict[int, float]:
    """Binance's funding by day, a rate for eight hours, worked out from its premium index by the minute (open time,
    premium). It is done as Binance does it: over eight hours the mean premium, the later minutes weighing more, drawn
    towards the usual rate; a day has three of these and counts with their mean. Eight hours of which less than half is
    known are left out, and so is a day without any."""
    sums: dict[int, list[float]] = {}
    for t, value in premium:
        span, second = divmod(int(t), FUNDED_S)
        weight = 2 * (second // 60) + 1
        total = sums.setdefault(span, [0.0, 0, 0])
        total[0] += weight * value
        total[1] += weight
        total[2] += 1
    rates: dict[int, list[float]] = {}
    for span, (total, weight, known) in sums.items():
        if known >= FUNDED_S // 60 / 2:
            mean = total / weight
            # Binance rounds to eight places; it makes the coins at the usual rate exactly equal, so they share a rank
            rate = round(mean + min(max(USUAL_RATE - mean, -DRAWN), DRAWN), 8)
            rates.setdefault(span * FUNDED_S // DAY_S, []).append(rate)
    return {day: statistics.fmean(found) for day, found in rates.items()}


def rank(coins: Mapping[str, Sequence[Day]], funding: Mapping[str, Mapping[int, float]], day: int,
         allowed: Collection[str], cfg: Mapping) -> Ranking | None:
    """The ranking of a finished day, from nothing later than that day. `funding` holds each coin's funding by day; a
    coin without any is neutral on it. None when fewer than MIN_COINS coins take part."""
    seen = {coin: rows for coin in allowed if (rows := {row.day: row for row in coins.get(coin, ()) if row.day <= day})}
    takes_part = eligible(seen, day, cfg)
    if len(takes_part) < MIN_COINS:
        return None
    parts = [{coin: share for coin in takes_part if (share := _bought(seen[coin], day, n)) is not None}
             for n in BUYER_DAYS]
    parts += [{coin: -paid for coin in takes_part if (paid := _paid(funding.get(coin, {}), day, n)) is not None}
              for n in FUNDING_DAYS]
    placed = [_percentiles(part) for part in parts]
    mean = {coin: round(math.fsum(p[coin] - 0.5 for p in placed if coin in p) / len(placed), 9) for coin in takes_part}
    vol = {coin: _volatility(seen[coin], day) for coin in takes_part}
    return Ranking(day=day, score=_percentiles(mean), vol=vol, median_vol=statistics.median(vol.values()))


def eligible(coins: Mapping[str, Mapping[int, Day]], day: int, cfg: Mapping) -> list[str]:
    """The coins that take part, the most traded first: `top` of those with a row for the day, enough age and a
    known volatility. Volume is compared before age and volatility are asked for, so a young giant takes a place."""
    size = {coin: usd for coin, rows in coins.items() if day in rows and (usd := _size(rows, day)) is not None}
    top = sorted(size, key=lambda c: (-size[c], c))[:cfg["top"]]
    return [coin for coin in top if min(coins[coin]) <= day - cfg["min_age_days"] and _volatility(coins[coin], day)]


def _size(rows: Mapping[int, Day], day: int) -> float | None:
    """The middle day of the last 30 in dollars, a missing day counting as nothing; None before 30 days of age."""
    if min(rows) > day - VOLUME_DAYS + 1:
        return None
    return statistics.median(rows[d].usd if d in rows else 0.0 for d in range(day - VOLUME_DAYS + 1, day + 1))


def _bought(rows: Mapping[int, Day], day: int, n: int) -> float | None:
    """The mean of the last n days' share of dollars that aggressive buyers spent."""
    shares = [row.bought / row.usd for d in range(day - n + 1, day + 1) if (row := rows.get(d)) and row.usd > 0]
    return statistics.fmean(shares) if shares else None


def _paid(rates: Mapping[int, float], day: int, n: int) -> float | None:
    known = [rates[d] for d in range(day - n + 1, day + 1) if d in rates]
    return statistics.fmean(known) if known else None


def _volatility(rows: Mapping[int, Day], day: int) -> float | None:
    known = [row.vol for d in range(day - VOL_DAYS + 1, day + 1) if (row := rows.get(d)) and row.vol is not None]
    return math.sqrt(statistics.fmean(v * v for v in known)) if len(known) >= VOL_KNOWN else None


def _percentiles(values: Mapping[str, float]) -> dict[str, float]:
    """Each value's place among all, 0 to 1, the highest 1; equal values share the middle of their places."""
    ordered = sorted(values, key=lambda k: values[k])
    out: dict[str, float] = {}
    i = 0
    while i < len(ordered):
        j = i
        while j + 1 < len(ordered) and values[ordered[j + 1]] == values[ordered[i]]:
            j += 1
        for k in ordered[i:j + 1]:
            out[k] = (i + j + 2) / 2 / len(ordered)
        i = j + 1
    return out


def plan(ranking: Ranking, held: Mapping[str, Held], equity: float, priced: Collection[str], cfg: Mapping,
         keep: Collection[str] = frozenset()) -> list[Order]:
    """The day's orders, exits first. `held` is what the account holds now, `priced` the coins that may be opened,
    `keep` the held coins whose day is not known: they are left alone and keep their place."""
    out: list[Order] = []
    staying: dict[str, str] = {}
    for coin, pos in sorted(held.items()):
        if coin not in keep and _leaves(ranking.score.get(coin), pos.side, cfg["leave"]):
            out.append(Order(coin, "close", pos.side, pos.usd, pos.share, "rank_left"))
        else:
            staying[coin] = pos.side
    out += [order for coin in staying if (order := cut(coin, held[coin], equity, cfg))]
    for side, places in (("long", cfg["longs"]), ("short", cfg["shorts"])):
        free = places - sum(s == side for s in staying.values())
        for coin in _best(ranking.score, side, cfg["enter"]):
            if free <= 0:
                break
            if coin in staying or coin not in priced:
                continue
            share = max(_share(ranking.vol[coin], ranking.median_vol, cfg), cfg["min_trade_usd"] / equity)
            out.append(Order(coin, "open", side, share * equity, share, "ranked"))
            free -= 1
    return out


def cut(coin: str, pos: Held, equity: float, cfg: Mapping) -> Order | None:
    """The order that brings a position grown past `cut_back` times its share back to that share."""
    fair = pos.share * equity
    if pos.usd <= cfg["cut_back"] * fair:
        return None
    return Order(coin, "cut", pos.side, pos.usd - fair, pos.share, "cut_back")


def take(coin: str, pos: Held, cfg: Mapping) -> Order | None:
    """The order that closes a short whose coin has fallen by `short_profit` since the entry (0 = never)."""
    if pos.side != "short" or not cfg["short_profit"] or pos.moved > -cfg["short_profit"]:
        return None
    return Order(coin, "close", pos.side, pos.usd, pos.share, "take_profit")


def _leaves(score: float | None, side: str, leave: float) -> bool:
    return score is None or (score < 1 - leave if side == "long" else score > leave)


def _best(score: Mapping[str, float], side: str, enter: float) -> list[str]:
    """The coins that may be opened on a side, the strongest first."""
    if side == "long":
        return sorted((c for c, s in score.items() if s >= 1 - enter), key=lambda c: (-score[c], c))
    return sorted((c for c, s in score.items() if s <= enter), key=lambda c: (score[c], c))


def _share(vol: float, median_vol: float, cfg: Mapping) -> float:
    """A trade's share of the account: the plain share, more for a calm coin and less for a wild one."""
    most = cfg["size_range"]
    return cfg["gross"] / (cfg["longs"] + cfg["shorts"]) * min(max(median_vol / vol, 1 / most), most)


def due_day(now: float, hour_utc: int) -> int:
    """The newest day whose ranking may be traded: a day's is due at hour_utc of the day after it."""
    return math.floor((now - hour_utc * 3600) / DAY_S) - 1


def walk(levels: Sequence[tuple[float, float]], usd: float) -> float | None:
    """The average price of a market order for `usd` through (price, size) levels, best first. What the levels do
    not hold is taken at the last one's price. None without a level."""
    left, qty, px = usd, 0.0, None
    for px, size in levels:
        take = min(left, px * size)
        qty += take / px
        left -= take
        if left <= 0:
            break
    if px is None:
        return None
    return usd / (qty + max(left, 0.0) / px)


def contract(coin: str) -> tuple[str, float] | None:
    """(Binance contract, how many of its units one Hyperliquid unit is) of a coin; None for one that is not crypto
    and for a name that is not plain letters and digits. The name says what to ask for, not that Binance has it."""
    if not isinstance(coin, str) or not _NAME.fullmatch(coin) or coin in _GOLD:
        return None
    if coin in _SINGLE:
        return _SINGLE[coin] + "USDT", 1000.0
    return ("1000" + coin[1:] if _THOUSANDS.fullmatch(coin) else coin.upper()) + "USDT", 1.0


def normal(days: float) -> tuple[float, float] | None:
    """What an account as old as this would normally have lost or made, as shares of its starting money (NORMAL, with
    straight lines between its days); None on the first day and after the last one."""
    if days < NORMAL[0][0]:
        return None
    for (a, low, high), (b, low_b, high_b) in zip(NORMAL, NORMAL[1:]):
        if days <= b:
            part = (days - a) / (b - a)
            return low + (low_b - low) * part, high + (high_b - high) * part
    return None
