"""flow_desk.py: runs the "follow the buyers" account, as one task of the engine beside the books.

Two rounds go side by side:
  watch(), every minute: Hyperliquid's price of every perp, a squeezed short cut back at once, the day's trades when
    they are due, the hourly funding, what the account is worth;
  study(), every twenty minutes until the finished day is ranked: its files from Binance, the funding of the coins
    that take part, the ranking.

The ranking is written to the store before anything trades on it, and a day counts as traded only once every order
of it went through, so a restart at any moment carries on where the account stands. Trades fill against
Hyperliquid's live order book and pay its taker fee. Paper only: nothing here can send an order.
"""
from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
import statistics
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx

from ctmc import alerts
from ctmc.perps import flow
from ctmc.perps.feeds.base import Blocked, FeedError
from ctmc.perps.feeds.hyperliquid import PerpMarket
from ctmc.perps.flow import BOOK, DAY_S, Order, Ranking
from ctmc.perps.flow_book import FlowBook
from ctmc.perps.flow_data import DayArchive
from ctmc.perps.history import HistoryError
from ctmc.perps.models import ClosedTrade, Position
from ctmc.perps.store import PerpsStore

log = logging.getLogger(__name__)

HOUR_S = 3600
WATCH_S = 60.0
STUDY_S = 1200.0
EQUITY_S = 300.0
FILES_S = 8 * HOUR_S          # Binance has a day's files out from about ten past eight (UTC) the morning after
FUNDING_OUT_S = 30.0          # an hour's funding can be read this long after the hour
OVERDUE_S = 900.0             # the hourly report calls the day's trades late from here on
LATE_S = 3 * HOUR_S           # trades overdue by this much are worth a message
LATE_SHARE = 0.10             # with no more than this share of the files (or fundings) missing, a due day is ranked
STARTUP_S = 2 * HOUR_S        # after a start the data gets this long before old trades count as abandoned, or the
                              # first trades ever as late
UNKNOWN_DAYS = 3              # a held coin without the day's file keeps its place if it had one this recently
VOLUME_DAYS = 7
SAME_PRICE = 0.10             # two venues' prices further apart than this belong to two different coins
WEIGHT_A_MINUTE = 500         # Hyperliquid allows an address 1,200; the rest of the desk uses 300 to 400
RETRY_S = 10.0


class Refused(Exception):
    """A coin that cannot be opened today; the next one on the list takes its place."""


class FlowDesk:
    def __init__(self, pcfg: Mapping, store: PerpsStore, source: Any, http: httpx.AsyncClient | None, *,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], Awaitable] = asyncio.sleep,
                 say: Callable[[str], Any] = lambda text: None, archive: DayArchive | None = None) -> None:
        self.cfg, self.store, self.source = pcfg["flow"], store, source
        self.clock, self.sleep, self.say = clock, sleep, say
        self.archive = archive or DayArchive(store, http)
        self.book = FlowBook(store, self.cfg, pcfg["costs"]["taker_fee"])
        self.markets: dict[str, PerpMarket] = {}
        self.marks: dict[str, float] = {}                            # the last price known of every coin
        self.funding: dict[str, dict[int, float]] = {}               # rates summed by finished day
        self.state: dict = {"traded": None, "told": None} | (store.get("flow_state") or {})
        self.usd: dict[str, list] = store.get("flow_usd") or {}      # [day, dollars traded on Hyperliquid] a coin
        self.ranking: Ranking | None = None
        self.closes: dict[str, float] = {}                           # Binance's last price of the ranked day
        self.unknown: set[str] = set()                               # coins whose file for that day is late
        self._load_ranking()
        self._started = clock()
        self._equity_at = self._busy_until = -math.inf
        self._funding_read: dict[str, int] = {}                      # the hour up to which a coin's funding was read
        self._left_out: set[str] = set()                             # refused today
        self._done: list = []                                        # the day's trades so far, for the message
        self._trouble: dict[str, str] = {}                           # why a round failed the last time, by its name
        self._told_unread = False

    async def run(self) -> None:
        await asyncio.gather(self._repeat(self.watch, WATCH_S), self._repeat(self.study, STUDY_S))

    async def _repeat(self, step: Callable[[float], Awaitable[float | None]], every: float) -> None:
        while True:
            start = self.clock()
            wait, trouble = every, ""
            try:
                wait = await step(start) or every
            except (FeedError, HistoryError) as exc:
                trouble = str(exc)[:200]
                log.warning("follow the buyers: %s (%s)", trouble, step.__name__)
            except Exception:
                log.exception("follow the buyers: %s failed", step.__name__)
            self._trouble[step.__name__] = trouble
            await self.sleep(max(1.0, start + wait - self.clock()))

    # --- every minute -------------------------------------------------------------------------------

    async def watch(self, now: float) -> None:
        self.markets = await self._ask(20, self.source.markets)
        self.marks.update((coin, market.mark) for coin, market in self.markets.items())
        self._note_volume(now)
        await self._guard(now)
        self.book.refill(self.marks, now)
        await self._trade(now)
        self._note_equity(now)
        await self._pay_funding(now)

    def _note_volume(self, now: float) -> None:
        """Once a day, at the first look after midnight UTC: the last 24 hours are then the finished day."""
        day = int(now // DAY_S) - 1
        if any(rows[-1][0] >= day for rows in self.usd.values()):
            return
        self.usd = {coin: [row for row in self.usd.get(coin, []) if row[0] > day - VOLUME_DAYS] + [[day, market.day_usd]]
                    for coin, market in self.markets.items() if not market.delisted}
        self.store.put("flow_usd", self.usd)

    def allowed(self) -> set[str]:
        """The coins Hyperliquid lists whose middle day of the last seven traded enough there."""
        return {coin for coin, market in self.markets.items() if not market.delisted and self.usd.get(coin)
                and statistics.median(usd for _, usd in self.usd[coin]) >= self.cfg["min_day_usd"]}

    async def _guard(self, now: float) -> None:
        """What cannot wait for the day's trades."""
        if self.book.lost(self.marks):
            trades = [self.book.close(coin, self.marks[coin], now, "liquidation") for coin in list(self.book.positions)]
            self.say(alerts.flow_closed("liquidation", trades, self.book.equity(self.marks)))
            return
        for coin in list(self.book.positions):
            if coin in self.markets and self.markets[coin].delisted:
                trade = self.book.close(coin, self.marks[coin], now, "delisted")
                self.say(alerts.flow_closed("delisted", [trade], self.book.equity(self.marks)))
        equity, taken = self.book.equity(self.marks), []
        for coin, pos in self.book.held(self.marks).items() if equity else ():
            if pos.side == "long":
                continue                                      # a long waits for the day's trades
            order = flow.take(coin, pos, self.cfg) or flow.cut(coin, pos, equity, self.cfg)
            if order is None:
                continue
            try:
                trade = await self._reduce(order)
            except FeedError as exc:
                log.warning("follow the buyers: the %s of %s has to wait (%s)", order.action, coin, exc)
                continue
            if order.action == "cut":
                self.say(alerts.flow_cut(trade, self.book.held(self.marks)[coin].usd))
            else:
                taken.append(trade)
        if taken:
            self.say(alerts.flow_closed("take_profit", taken, self.book.equity(self.marks)))

    async def _pay_funding(self, now: float) -> None:
        hour = int(now // HOUR_S)
        if now - hour * HOUR_S < FUNDING_OUT_S:
            return
        for coin, pos in list(self.book.positions.items()):
            if pos.funding_ts >= hour * HOUR_S or self._funding_read.get(coin) == hour:
                continue
            try:
                rows = await self._ask(21, self.source.funding_history, coin, pos.funding_ts + 0.001, now)
            except FeedError as exc:
                log.warning("follow the buyers: the funding of %s cannot be read yet (%s)", coin, exc)
                continue
            for ts, rate, _ in rows:
                self.book.fund(coin, ts, rate, self.marks[coin])
            self._funding_read[coin] = hour

    def _note_equity(self, now: float) -> None:
        equity = self.book.equity(self.marks)
        if equity is not None and now - self._equity_at >= EQUITY_S:
            self.store.record_equity(now, BOOK, equity, self.book.realized, self._made(equity) - self.book.realized,
                                     len(self.book.positions))
            self._equity_at = now

    def _made(self, equity: float) -> float:
        """What the account has made: its worth without the paper money put in."""
        return equity - self.cfg["starting_equity"] - math.fsum(usd for _, usd in self.book.refills)

    # --- the day's trades ---------------------------------------------------------------------------

    async def _trade(self, now: float) -> None:
        ranking, traded, due = self.ranking, self.state["traded"], flow.due_day(now, self.cfg["hour_utc"])
        if ranking is None:
            if self._late(now) and not self._told_unread:
                self._told_unread = True
                self.say(alerts.flow_unread(self._trouble.get("study", "")))
            return
        if due - ranking.day >= self.cfg["stale_days"]:
            if self.book.positions and now - self._started >= STARTUP_S:
                await self.close_all("risk_off")
            return
        overdue = flow.due_day(now - LATE_S, self.cfg["hour_utc"])
        if traded is not None and traded < overdue and (self.state["told"] or 0) < overdue:
            self._save(told=overdue)
            self.say(alerts.flow_late(overdue))
        if traded is None or (ranking.day == due and due > traded):       # the first ranking ever trades at once
            await self._trade_on(ranking)

    async def _trade_on(self, ranking: Ranking) -> None:
        """Bring the account to what the ranking asks for. The orders are worked out from what it holds now, so
        doing it again after a stop halfway repeats nothing."""
        closes, unknown = self.closes, self.unknown              # a new ranking may arrive between two orders
        waiting = refused = True
        while refused:
            waiting = refused = False
            equity = self.book.equity(self.marks)
            if equity is None or equity <= 0:
                log.warning("follow the buyers: a held coin has no price, no trades yet")
                return
            open_to = {coin for coin, market in self.markets.items() if not market.delisted}
            open_to -= self._left_out | self.book.resting(ranking.day)
            for order in flow.plan(ranking, self.book.held(self.marks), equity, open_to, self.cfg, unknown):
                try:
                    self._done.append(await (self._open(order, ranking, closes[order.coin]) if order.action == "open"
                                             else self._reduce(order)))
                except (Refused, FeedError) as exc:
                    log.warning("follow the buyers: %s %s not done (%s)", order.action, order.coin, exc)
                    if order.action == "open":
                        self._left_out.add(order.coin)
                        refused = True
                    else:
                        waiting = True
        if waiting:
            return                                                # a close is still to be done: next minute
        self._save(traded=ranking.day)
        held = self.book.held(self.marks).values()
        self.say(alerts.flow_trades([t for t in self._done if isinstance(t, Position)],
                                    [t for t in self._done if isinstance(t, ClosedTrade)],
                                    self.book.equity(self.marks), sum(pos.side == "long" for pos in held),
                                    sum(pos.side == "short" for pos in held)))
        self._done, self._left_out = [], set()

    async def _open(self, order: Order, ranking: Ranking, close: float) -> Position:
        coin, market = order.coin, self.markets[order.coin]
        if order.usd / market.max_leverage > self.book.room(self.marks):
            raise Refused("not enough margin free")
        if not await self.same_coin(coin, ranking.day, close):
            raise Refused("its price is not that of Binance's contract")
        px = await self._price(coin, order.usd, buy=order.side == "long")
        return self.book.open(coin, order.side, order.usd, px, self.clock(), share=order.share,
                              max_leverage=market.max_leverage, score=ranking.score[coin], day=ranking.day)

    async def _reduce(self, order: Order) -> ClosedTrade:
        px = await self._price(order.coin, order.usd, buy=order.side == "short")
        if order.action == "cut":
            return self.book.cut(order.coin, order.usd, px, self.clock(), order.reason)
        return self.book.close(order.coin, px, self.clock(), order.reason)

    async def close_all(self, reason: str) -> None:
        trades = []
        for coin, pos in sorted(self.book.held(self.marks).items()):
            try:
                trades.append(await self._reduce(Order(coin, "close", pos.side, pos.usd, pos.share, reason)))
            except FeedError as exc:
                log.warning("follow the buyers: %s cannot be closed yet (%s)", coin, exc)
        if trades:
            self.say(alerts.flow_closed(reason, trades, self.book.equity(self.marks)))

    async def same_coin(self, coin: str, day: int, close: float) -> bool:
        """Whether Hyperliquid's coin is the one Binance's files are about: their last prices of `day` agree."""
        bars = await self._ask(21, self.source.candles, coin, "1h", day * DAY_S, (day + 1) * DAY_S)
        return bool(bars) and abs(bars[-1].c / (close * flow.contract(coin)[1]) - 1) <= SAME_PRICE

    async def _price(self, coin: str, usd: float, *, buy: bool) -> float:
        """The average price of a market order for these dollars in the live order book."""
        book = await self._ask(4, self.source.book, coin)
        px = flow.walk(book.asks if buy else book.bids, usd)
        if px is None:
            raise FeedError(f"nobody {'sells' if buy else 'buys'} {coin}")
        return px

    # --- the ranking --------------------------------------------------------------------------------

    async def study(self, now: float) -> float | None:
        """Rank the newest finished day once its files are out. Returns the seconds until the next look when that
        is not STUDY_S."""
        if not self.markets:
            return WATCH_S
        newest, ranked = int(now // DAY_S) - 1, self.ranking.day if self.ranking else None
        if ranked is not None and ranked >= newest:
            return None
        # At a start and after days off the day before is read first: a file of the newest day that is late is only
        # noticed on a coin whose day before is known, and until the newest is out the day before is the one to trade.
        behind = ranked is None or ranked < newest - 1
        day_before = behind and self._complete(await self._read(newest - 1), newest - 1, now)
        if now >= (newest + 1) * DAY_S + FILES_S and self._complete(await self._read(newest), newest, now):
            await self._rank(newest)
        elif day_before:
            await self._rank(newest - 1)
        return None

    async def _read(self, day: int) -> set[str]:
        return await self.archive.update([coin for coin, market in self.markets.items() if not market.delisted], day,
                                         self.cfg["min_age_days"])

    def _complete(self, late: set[str], day: int, now: float) -> bool:
        if not late:
            return True
        there = sum(rows[-1].day == day for rows in self.archive.days().values())
        return flow.due_day(now, self.cfg["hour_utc"]) >= day and len(late) <= LATE_SHARE * (there + len(late))

    async def _rank(self, day: int) -> None:
        days, allowed = self.archive.days(), self.allowed()
        rows = {coin: {row.day: row for row in days[coin] if row.day <= day} for coin in allowed if coin in days}
        await self._read_fundings(flow.eligible({coin: known for coin, known in rows.items() if known}, day, self.cfg),
                                  day)
        ranking = flow.rank(days, self.funding, day, allowed, self.cfg)
        if ranking is None:
            log.warning("follow the buyers: only %d coins are known, too few to rank", len(rows))
            return
        self.ranking = ranking
        self.closes = {coin: rows[coin][day].close for coin in ranking.score}
        self.unknown = {coin for coin, known in days.items() if day - UNKNOWN_DAYS <= known[-1].day < day}
        self.store.put("flow_plan", {**dataclasses.asdict(ranking), "closes": self.closes,
                                     "unknown": sorted(self.unknown)})
        log.info("follow the buyers: ranked %d coins for day %d", len(ranking.score), day)

    def _load_ranking(self) -> None:
        kept = self.store.get("flow_plan")
        if kept:
            self.closes, self.unknown = kept.pop("closes"), set(kept.pop("unknown"))
            self.ranking = Ranking(**kept)

    async def _read_fundings(self, coins: list[str], day: int) -> None:
        """The funding of every coin that takes part. While there is time one that cannot be read is waited for; once
        the day's trades are due it counts as neutral, as long as no more than LATE_SHARE of the coins are like that."""
        due = flow.due_day(self.clock(), self.cfg["hour_utc"]) >= day
        missing = 0
        for coin in coins:
            try:
                await self._read_funding(coin, day)
            except FeedError as exc:
                missing += 1
                if not due or missing > LATE_SHARE * len(coins):
                    raise
                log.warning("follow the buyers: ranked without the newest funding of %s (%s)", coin, exc)

    async def _read_funding(self, coin: str, day: int) -> None:
        """What the ranking needs of a coin's funding: the rates of the last seven days, summed by day."""
        first = day - max(flow.FUNDING_DAYS) + 1
        known = {d: paid for d, paid in self.funding.get(coin, {}).items() if d >= first}
        missing = [d for d in range(first, day + 1) if d not in known]
        if missing:
            start, end = missing[0] * DAY_S, (missing[-1] + 1) * DAY_S
            by_day: dict[int, list[float]] = {}
            for ts, rate, _ in await self._ask(20 + (end - start) / HOUR_S / 20, self.source.funding_history, coin,
                                               start, end):
                by_day.setdefault(int(ts // DAY_S), []).append(rate)
            known |= {d: math.fsum(rates) for d, rates in by_day.items()}
        self.funding[coin] = known

    # --- helpers ------------------------------------------------------------------------------------

    async def _ask(self, weight: float, call: Callable[..., Awaitable], *args: Any) -> Any:
        """One question to the venue, asked up to three times, never faster than WEIGHT_A_MINUTE allows."""
        for left in (2, 1, 0):
            start = max(self.clock(), self._busy_until)
            self._busy_until = start + weight * 60.0 / WEIGHT_A_MINUTE
            if start > self.clock():
                await self.sleep(start - self.clock())
            try:
                return await call(*args)
            except FeedError as exc:
                if left == 0 or isinstance(exc, Blocked):
                    raise
                await self.sleep(max(RETRY_S, getattr(exc, "retry_after", None) or 0.0))

    def _late(self, now: float) -> bool:
        """Whether the day's trades are overdue: at a first start, STARTUP_S after it."""
        if self.state["traded"] is None:
            return now - self._started >= STARTUP_S
        return self.state["traded"] < flow.due_day(now - OVERDUE_S, self.cfg["hour_utc"])

    def _save(self, **changed: Any) -> None:
        self.state |= changed
        self.store.put("flow_state", self.state)

    def status(self, now: float) -> dict:
        """The account in the engine's heartbeat; the Telegram report reads its trades from the store."""
        equity = self.book.equity(self.marks)
        return {"equity": equity, "made": None if equity is None else self._made(equity),
                "open": len(self.book.positions),
                "marks": {coin: self.marks[coin] for coin in sorted(self.book.positions) if coin in self.marks},
                "ranked": self.ranking.day if self.ranking else None, "traded": self.state["traded"],
                "late": self._late(now),
                "next": (flow.due_day(now, self.cfg["hour_utc"]) + 2) * DAY_S + self.cfg["hour_utc"] * HOUR_S}
