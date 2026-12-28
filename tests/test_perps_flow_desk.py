"""The "follow the buyers" desk (ctmc/perps/flow_desk.py): when it reads its data, when it trades, at what price,
and what it does when a coin, a file or the venue lets it down. Hyperliquid and the daily files are stand-ins with
the real calls' shapes; the clock only moves when a test or a sleep moves it."""
from __future__ import annotations

import asyncio
import copy
import dataclasses

import pytest

from ctmc import alerts
from ctmc.perps.config import PERPS_DEFAULTS
from ctmc.perps.feeds.base import Blocked, FeedError, RateLimited
from ctmc.perps.feeds.hyperliquid import PerpMarket
from ctmc.perps.flow import Day
from ctmc.perps.flow_desk import WEIGHT_A_MINUTE, FlowDesk
from ctmc.perps.history import HistoryError
from ctmc.perps.models import Bar, BookSnapshot
from ctmc.perps.store import PerpsStore

D = 20_800                                   # the finished day that is ranked, days since 1970
DAY, HOUR = 86400, 3600
OPEN = (D + 1) * DAY + 15 * HOUR             # 15:00 UTC the day after: the day's trades are due
MORNING = (D + 1) * DAY + 9 * HOUR           # its files are coming out
COINS = [f"c{i:02}" for i in range(40)]      # c39 is bought hardest, c00 sold hardest
LONGS, SHORTS = ["c37", "c38", "c39"], ["c00", "c01", "c02"]
PX = 10.0


class Clock:
    def __init__(self, now: float):
        self.now = float(now)
        self.slept = 0.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.slept += seconds
        await asyncio.sleep(0)


class Venue:
    """Hyperliquid's calls. `broken` holds what fails: a call's name or (name, coin)."""

    name = "hyperliquid"

    def __init__(self, clock: Clock):
        self.clock = clock
        self.market = {coin: PerpMarket(mark=PX, day_usd=1e6, max_leverage=5.0, delisted=False) for coin in COINS}
        self.closes = dict.fromkeys(COINS, PX)          # the finished day's last price
        self.rate = dict.fromkeys(COINS, 0.0)           # an hour
        self.broken: dict = {}
        self.calls: list[tuple] = []

    def _call(self, name: str, coin: str = "") -> None:
        self.calls.append((name, coin))
        exc = self.broken.get((name, coin)) or self.broken.get(name)
        if exc is not None:
            raise exc

    def set(self, coin: str, **fields) -> None:
        self.market[coin] = PerpMarket(**{**{f: getattr(self.market[coin], f) for f in
                                            ("mark", "day_usd", "max_leverage", "delisted")}, **fields})

    async def markets(self):
        self._call("markets")
        return dict(self.market)

    async def book(self, coin):
        self._call("book", coin)
        px = self.market[coin].mark
        return BookSnapshot(coin, self.clock(), self.name, bids=[(px * 0.999, 1e6)], asks=[(px * 1.001, 1e6)])

    async def candles(self, coin, tf, start, end):
        self._call("candles", coin)
        assert tf == "1h"
        return [Bar(t=int(end) - HOUR, o=PX, h=PX, l=PX, c=self.closes[coin], v=1.0)]

    async def funding_history(self, coin, start, end):
        self._call("funding", coin)
        first = int(-(-start // HOUR)) * HOUR
        return [(t + 0.012, self.rate[coin], 1.0) for t in range(first, int(end) + 1, HOUR) if start <= t + 0.012 < end]


class Files:
    """The daily archive: 95 days of every coin up to `last`, the coins ranked by their name, and Binance's funding."""

    def __init__(self, last: int = D):
        self.last = last
        self.late: set[str] = set()
        self.asked: list[tuple[int, int]] = []
        self.error: Exception | None = None
        self.read = False
        self.rate = dict.fromkeys(COINS, 0.0001)        # Binance's funding, for eight hours
        self.unfunded: set[str] = set()                 # coins whose funding of the last day is not out yet
        self.funding: dict[str, dict[int, float]] = {}
        self.funding_asked: list[tuple[int, int]] = []

    def rows(self, coin: str, last: int) -> list[Day]:
        i = COINS.index(coin)
        return [Day(d, 1e8, 1e8 * (0.40 + i / 200), 0.05, PX) for d in range(last - 94, last + 1)]

    def days(self):
        if not self.read:
            return {}
        return {coin: self.rows(coin, self.last - (coin in self.late)) for coin in COINS}

    async def update(self, coins, day, min_age_days):
        self.asked.append((day, len(list(coins))))
        assert min_age_days == 60
        if self.error is not None:
            raise self.error
        self.read = True
        return set(self.late) if day >= self.last else set()

    async def read_funding(self, coins, day):
        self.funding_asked.append((day, len(coins)))
        late = {coin for coin in coins if coin in self.unfunded and day >= self.last}
        self.funding |= {coin: {day - i: self.rate[coin] for i in range(coin in late, 7)} for coin in coins}
        return late


def settings(**flow):
    pcfg = copy.deepcopy(PERPS_DEFAULTS)
    pcfg["flow"] |= {"enabled": True, "longs": 3, "shorts": 3, "gross": 0.6} | flow      # $250 a trade
    return pcfg


@pytest.fixture
def store(tmp_path):
    s = PerpsStore(tmp_path / "perps.sqlite")
    yield s
    s.close()


@pytest.fixture
def clock():
    return Clock(OPEN)


@pytest.fixture
def venue(clock):
    return Venue(clock)


@pytest.fixture
def files():
    return Files()


@pytest.fixture
def said():
    return []


@pytest.fixture
def desk(store, venue, files, clock, said):
    return make(store, venue, files, clock, said)


def make(store, venue, files, clock, said=None, **flow):
    return FlowDesk(settings(**flow), store, venue, None, clock=clock, sleep=clock.sleep, archive=files,
                    say=(said if said is not None else []).append)


def run(coro):
    return asyncio.run(coro)


def held(desk) -> dict[str, str]:
    return {coin: pos.side for coin, pos in sorted(desk.book.positions.items())}


ALL_SIX = dict.fromkeys(SHORTS, "short") | dict.fromkeys(LONGS, "long")


async def ready(desk, clock, at=MORNING):
    """The desk with the day's ranking made in the morning, as on any day but the first."""
    clock.now = at
    desk.state["traded"] = D - 1
    await desk.watch(clock())
    await desk.study(clock())
    assert desk.ranking.day == D


# --- when it trades ---------------------------------------------------------------------------------

def test_the_day_is_traded_at_its_hour_and_not_before(desk, clock):
    async def go():
        await ready(desk, clock)
        clock.now = OPEN - 1
        await desk.watch(clock())
        assert held(desk) == {}
        clock.now = OPEN
        await desk.watch(clock())
        assert held(desk) == ALL_SIX
    run(go())


def test_a_first_start_trades_as_soon_as_the_ranking_is_ready(desk, clock):
    async def go():
        clock.now = MORNING
        await desk.watch(clock())
        await desk.study(clock())
        await desk.watch(clock())
        assert held(desk) == ALL_SIX and clock.now < OPEN
    run(go())


def test_a_day_is_traded_once_even_across_a_restart(desk, store, venue, files, clock):
    async def go():
        await ready(desk, clock)
        clock.now = OPEN
        await desk.watch(clock())
        venue.calls.clear()
        again = make(store, venue, files, clock)
        await again.watch(clock())
        assert held(again) == ALL_SIX and ("book", "c39") not in venue.calls
    run(go())


def test_a_restart_after_the_hour_trades_the_ranking_it_had_made(desk, store, venue, files, clock):
    async def go():
        await ready(desk, clock)
        clock.now = OPEN + 5 * HOUR
        files.read = False
        again = make(store, venue, files, clock)
        await again.watch(clock())
        assert held(again) == ALL_SIX
    run(go())


def test_the_next_day_moves_only_what_the_ranking_moves(desk, files, venue, clock):
    async def go():
        await ready(desk, clock)
        clock.now = OPEN
        await desk.watch(clock())
        # c39 falls to the middle of the ranking, c36 takes its place
        files.last = D + 1
        plain = files.rows
        files.rows = lambda coin, last: ([r._replace(bought=r.usd * 0.5) for r in plain(coin, last)]
                                         if coin == "c39" else plain(coin, last))
        clock.now = MORNING + DAY
        await desk.study(clock())
        clock.now = OPEN + DAY
        await desk.watch(clock())
        assert held(desk) == dict.fromkeys(SHORTS, "short") | dict.fromkeys(["c36", "c37", "c38"], "long")
        [closed] = desk.store.trades("flow")
        assert (closed.symbol, closed.reason) == ("c39", "rank_left")
    run(go())


# --- at what price ----------------------------------------------------------------------------------

def test_orders_fill_in_the_order_book_buyers_pay_the_ask_and_sellers_get_the_bid(desk, venue, clock):
    async def go():
        await ready(desk, clock)
        clock.now = OPEN
        await desk.watch(clock())
        long, short = desk.book.positions["c39"], desk.book.positions["c00"]
        assert long.entry == pytest.approx(PX * 1.001) and short.entry == pytest.approx(PX * 0.999)
        assert long.entry * long.qty == pytest.approx(250) and long.margin == pytest.approx(100)
        await desk.close_all("risk_off")
        by_coin = {t.symbol: t for t in desk.store.trades("flow")}
        assert by_coin["c39"].exit == pytest.approx(PX * 0.999) and by_coin["c00"].exit == pytest.approx(PX * 1.001)
    run(go())


def test_a_coin_whose_price_is_not_the_files_price_is_left_out_and_the_next_takes_its_place(desk, venue, clock):
    async def go():
        await ready(desk, clock)
        venue.closes["c39"] = PX * 1.2                    # another coin, or another scale, under the same name
        clock.now = OPEN
        await desk.watch(clock())
        assert "c39" not in desk.book.positions and desk.book.positions["c36"].side == "long"
        assert len(desk.book.positions) == 6
    run(go())


def test_a_thousandfold_coin_is_compared_on_its_own_scale(store, venue, files, clock):
    async def go():
        desk = make(store, venue, files, clock)
        await ready(desk, clock)
        assert await desk.same_coin("c39", D, PX)
        venue.closes["kNEIRO"] = 0.02                     # Hyperliquid trades a thousand, Binance one
        assert await desk.same_coin("kNEIRO", D, 0.02 / 1000)
        assert not await desk.same_coin("kNEIRO", D, 0.02)
    run(go())


def test_a_coin_without_a_readable_order_book_is_left_out_and_the_next_takes_its_place(desk, venue, clock):
    async def go():
        await ready(desk, clock)
        venue.broken["book", "c00"] = FeedError("empty")
        clock.now = OPEN
        await desk.watch(clock())
        assert held(desk) == dict.fromkeys(["c01", "c02", "c03"], "short") | dict.fromkeys(LONGS, "long")
    run(go())


def test_a_coin_that_needs_more_margin_than_is_free_is_left_out(desk, venue, clock):
    async def go():
        await ready(desk, clock)
        venue.set("c39", max_leverage=0.05)
        clock.now = OPEN
        await desk.watch(clock())
        assert "c39" not in desk.book.positions and len(desk.book.positions) == 6
    run(go())


def test_a_close_that_cannot_be_priced_is_tried_again_until_the_day_is_done(desk, venue, files, clock):
    async def go():
        await ready(desk, clock)
        clock.now = OPEN
        await desk.watch(clock())
        files.last = D + 1
        venue.set("c39", day_usd=10.0)                    # too little is traded there from now on
        clock.now = (D + 2) * DAY + 60
        for _ in range(4):                                # four quiet days: the middle one of seven is small
            await desk.watch(clock())
            clock.now += DAY
            files.last += 1
        files.last -= 1
        clock.now = files.last * DAY + DAY + 9 * HOUR
        await desk.study(clock())
        clock.now = files.last * DAY + DAY + 15 * HOUR
        venue.broken["book", "c39"] = FeedError("no answer")
        await desk.watch(clock())
        assert "c39" in desk.book.positions and desk.state["traded"] < files.last
        del venue.broken["book", "c39"]
        clock.now += 60
        await desk.watch(clock())
        assert "c39" not in desk.book.positions and desk.state["traded"] == files.last
    run(go())


def test_a_trade_that_stopped_halfway_is_finished_without_doubling_anything(desk, store, venue, files, clock):
    async def go():
        await ready(desk, clock)
        clock.now = OPEN
        venue.broken["book", "c38"] = RuntimeError("the machine went away")
        with pytest.raises(RuntimeError):
            await desk.watch(clock())
        assert 0 < len(desk.book.positions) < 6
        venue.broken.clear()
        again = make(store, venue, files, clock)
        clock.now += 300
        await again.watch(clock())
        assert held(again) == ALL_SIX and len(store.positions("flow")) == 6
        assert store.trades("flow") == []
    run(go())


def test_a_ranking_that_arrives_between_two_orders_waits_for_its_own_day(desk, venue, clock):
    async def go():
        await ready(desk, clock)
        plain = venue.book

        async def and_a_new_ranking(coin):
            desk.ranking, desk.closes = dataclasses.replace(desk.ranking, day=D + 1, score={}, vol={}), {}
            return await plain(coin)
        venue.book = and_a_new_ranking
        clock.now = OPEN
        await desk.watch(clock())
        assert held(desk) == ALL_SIX and desk.state["traded"] == D
        assert {pos.meta["day"] for pos in desk.book.positions.values()} == {D}
    run(go())


# --- between the trades -----------------------------------------------------------------------------

async def trading(desk, clock):
    await ready(desk, clock)
    clock.now = OPEN
    await desk.watch(clock())
    assert held(desk) == ALL_SIX


def test_funding_is_paid_once_an_hour(desk, venue, clock):
    async def go():
        await trading(desk, clock)
        venue.rate = dict.fromkeys(COINS, 0.001)
        clock.now = OPEN + HOUR + 60
        await desk.watch(clock())
        await desk.watch(clock() + 60)
        long, short = desk.book.positions["c39"], desk.book.positions["c00"]
        assert long.funding_paid == pytest.approx(long.qty * PX * 0.001)
        assert short.funding_paid == pytest.approx(-short.qty * PX * 0.001)
        assert venue.calls.count(("funding", "c39")) == 1
    run(go())


def test_funding_missed_while_the_bot_was_off_is_caught_up(desk, store, venue, files, clock):
    async def go():
        await trading(desk, clock)
        venue.rate = dict.fromkeys(COINS, 0.001)
        clock.now = OPEN + 7 * HOUR + 120
        again = make(store, venue, files, clock)
        await again.watch(clock())
        long = again.book.positions["c39"]
        assert long.funding_paid == pytest.approx(7 * long.qty * PX * 0.001)
    run(go())


def test_one_coin_whose_funding_cannot_be_read_does_not_stop_the_others(desk, venue, clock):
    async def go():
        await trading(desk, clock)
        venue.rate = dict.fromkeys(COINS, 0.001)
        venue.broken["funding", "c00"] = FeedError("no answer")
        clock.now = OPEN + HOUR + 60
        await desk.watch(clock())
        assert desk.book.positions["c39"].funding_paid > 0 and desk.book.positions["c00"].funding_paid == 0
        venue.broken.clear()
        clock.now += 60
        await desk.watch(clock())
        assert desk.book.positions["c00"].funding_paid < 0
    run(go())


def test_a_squeezed_short_is_cut_at_once_and_a_doubled_long_is_left_to_run(desk, venue, clock, said):
    async def go():
        await trading(desk, clock)
        said.clear()
        venue.set("c00", mark=PX * 2.6)
        venue.set("c39", mark=PX * 2.6)
        clock.now = OPEN + 600
        await desk.watch(clock())
        equity = desk.book.equity(desk.marks)
        short, long = desk.book.positions["c00"], desk.book.positions["c39"]
        assert short.qty * PX * 2.6 == pytest.approx(0.1 * equity, rel=0.02)
        assert long.qty * long.entry == pytest.approx(250)
        [piece] = desk.store.trades("flow")
        assert (piece.symbol, piece.partial, piece.reason) == ("c00", True, "cut_back")
        assert len(said) == 1
        await desk.watch(clock() + 60)
        assert len(desk.store.trades("flow")) == 1
    run(go())


def test_a_short_that_fell_a_quarter_is_taken_at_once_and_a_long_that_fell_as_far_is_not(desk, venue, clock, said):
    async def go():
        await trading(desk, clock)
        said.clear()
        venue.set("c00", mark=PX * 0.74)
        venue.set("c39", mark=PX * 0.74)
        clock.now = OPEN + 600
        await desk.watch(clock())
        [taken] = desk.store.trades("flow")
        assert (taken.symbol, taken.partial, taken.reason) == ("c00", False, "take_profit")
        assert taken.exit == pytest.approx(PX * 0.74 * 1.001)
        assert held(desk) == {coin: side for coin, side in ALL_SIX.items() if coin != "c00"}
        assert len(said) == 1 and "c00 -26%" in said[0]
    run(go())


def test_shorts_taken_in_the_same_minute_make_one_message(desk, venue, clock, said):
    async def go():
        await trading(desk, clock)
        said.clear()
        for coin in SHORTS:
            venue.set(coin, mark=PX * 0.7)
        clock.now += 60
        await desk.watch(clock())
        assert held(desk) == dict.fromkeys(LONGS, "long")
        assert len(said) == 1 and all(f"{coin} -30%" in said[0] for coin in SHORTS)
    run(go())


def test_a_short_that_cannot_be_taken_now_is_taken_a_minute_later(desk, venue, clock, said):
    async def go():
        await trading(desk, clock)
        said.clear()
        venue.set("c00", mark=PX * 0.7)
        venue.broken["book", "c00"] = FeedError("no answer")
        clock.now += 60
        await desk.watch(clock())
        assert held(desk) == ALL_SIX and said == []
        venue.broken.clear()
        clock.now += 60
        await desk.watch(clock())
        assert "c00" not in held(desk) and len(said) == 1
    run(go())


def test_a_coin_whose_short_was_taken_is_opened_again_after_five_days_and_not_before(store, venue, files, clock):
    async def go():
        desk = make(store, venue, files, clock, enter=0.08)              # c00, c01 and c02 are the only ones to short
        await trading(desk, clock)
        venue.set("c00", mark=PX * 0.7)
        clock.now += 60
        await desk.watch(clock())
        venue.set("c00", mark=PX)
        for n in range(1, 6):
            if n == 3:
                desk = make(store, venue, files, clock, enter=0.08)      # a restart in between
            files.last = D + n
            clock.now = MORNING + n * DAY
            await desk.watch(clock())
            await desk.study(clock())
            clock.now = OPEN + n * DAY
            await desk.watch(clock())
            assert desk.state["traded"] == D + n
            assert ("c00" in held(desk)) == (n == 5)
    run(go())


def test_an_account_that_cannot_cover_its_margin_is_closed_like_the_exchange_would(store, venue, files, clock, said):
    async def go():
        desk = make(store, venue, files, clock, said, gross=4.5)         # $1,875 a trade, $375 of it margin
        await trading(desk, clock)
        said.clear()
        for coin in SHORTS:
            venue.set(coin, mark=PX * 1.3)
        clock.now += 60
        await desk.watch(clock())
        assert desk.book.positions == {}
        assert {t.reason for t in store.trades("flow")} == {"liquidation"}
        assert len(said) == 1
    run(go())


def test_an_account_worth_less_than_its_least_gets_paper_money(store, venue, files, clock):
    async def go():
        desk = make(store, venue, files, clock, gross=3.0)               # $1,250 a trade
        await trading(desk, clock)
        for coin in LONGS:
            venue.set(coin, mark=PX * 0.6)
        clock.now += 60
        now = clock()
        await desk.watch(now)
        assert desk.book.refills == [(now, 2500.0)]
        assert desk.status(clock())["made"] == pytest.approx(-1500, abs=20)          # paper money is no profit
        assert desk.status(clock())["equity"] == pytest.approx(3500, abs=20)
        clock.now += 60
        await desk.watch(clock())
        assert len(desk.book.refills) == 1
    run(go())


def test_a_coin_the_venue_drops_is_closed_at_its_last_price(desk, venue, clock):
    async def go():
        await trading(desk, clock)
        venue.set("c38", mark=PX * 1.1, delisted=True, day_usd=0.0)
        clock.now += 60
        await desk.watch(clock())
        [closed] = desk.store.trades("flow")
        assert (closed.symbol, closed.exit, closed.reason) == ("c38", PX * 1.1, "delisted")
        assert ("book", "c38") in venue.calls and venue.calls.count(("book", "c38")) == 1      # only to open it
    run(go())


def test_what_the_account_is_worth_is_noted_every_five_minutes(desk, clock):
    async def go():
        await trading(desk, clock)
        for _ in range(20):
            clock.now += 60
            await desk.watch(clock())
        times = [t for t, _ in desk.store.equity_series("flow", 0)]
        assert len([t for t in times if t > OPEN]) == 4
    run(go())


# --- the ranking ------------------------------------------------------------------------------------

def test_a_days_files_are_not_asked_for_before_they_can_be_out(desk, files, clock):
    async def go():
        files.last = D - 1
        clock.now = D * DAY + 9 * HOUR
        desk.state["traded"] = D - 2
        await desk.watch(clock())
        await desk.study(clock())
        assert desk.ranking.day == D - 1
        files.asked.clear()
        clock.now = (D + 1) * DAY + 7 * HOUR
        await desk.study(clock())
        assert files.asked == []
        files.last = D
        clock.now = MORNING
        await desk.study(clock())
        assert files.asked == [(D, 40)] and desk.ranking.day == D
        await desk.study(clock())
        assert files.asked == [(D, 40)]
    run(go())


def test_a_first_start_before_the_files_are_out_takes_the_day_before(desk, files, clock):
    async def go():
        files.last = D - 1
        clock.now = (D + 1) * DAY + 3 * HOUR
        await desk.watch(clock())
        await desk.study(clock())
        assert desk.ranking.day == D - 1 and [day for day, _ in files.asked] == [D - 1]
    run(go())


def test_a_first_start_reads_the_day_before_too_so_a_late_file_is_noticed(desk, files, clock):
    async def go():
        clock.now = MORNING
        files.late = {"c10"}
        await desk.watch(clock())
        await desk.study(clock())
        assert [day for day, _ in files.asked] == [D - 1, D]
        assert desk.ranking is None or desk.ranking.day == D - 1
    run(go())


def test_after_days_off_the_day_before_is_read_first_so_a_late_file_is_noticed(desk, store, venue, files, clock):
    async def go():
        await ready(desk, clock)
        files.last, files.late = D + 3, {"c10"}
        files.asked.clear()
        again = make(store, venue, files, clock)
        clock.now = MORNING + 3 * DAY
        await again.watch(clock())
        await again.study(clock())
        assert [day for day, _ in files.asked] == [D + 2, D + 3]
        assert again.ranking.day == D + 2                        # the newest day all of whose files are out
        files.late = set()
        clock.now += 1200
        await again.study(clock())
        assert again.ranking.day == D + 3
    run(go())


def test_after_days_off_a_day_with_many_files_missing_is_not_ranked(desk, store, venue, files, clock):
    async def go():
        await ready(desk, clock)
        files.last, files.late = D + 2, set(COINS[10:20])
        again = make(store, venue, files, clock)
        clock.now = (D + 4) * DAY + 3 * HOUR                     # D + 3 is over, its files are not out before eight
        await again.watch(clock())
        await again.study(clock())
        assert again.ranking.day == D
    run(go())


def test_the_ranking_waits_for_late_files_until_the_trades_are_due(desk, files, clock):
    async def go():
        clock.now = MORNING
        desk.state["traded"] = D - 1
        desk.ranking = None
        await desk.watch(clock())
        files.read, files.late = True, {"c10", "c11"}
        await desk.study(clock())
        assert desk.ranking is None or desk.ranking.day < D
        clock.now = OPEN
        await desk.study(clock())
        assert desk.ranking.day == D and "c10" not in desk.ranking.score
        assert desk.unknown == {"c10", "c11"}
    run(go())


def test_too_many_late_files_are_waited_for_however_long_it_takes(desk, files, clock):
    async def go():
        await ready(desk, clock)
        files.last, files.late = D + 1, set(COINS[10:20])
        clock.now = OPEN + DAY
        await desk.study(clock())
        assert desk.ranking.day == D
        files.late = set()
        clock.now += 1200
        await desk.study(clock())
        assert desk.ranking.day == D + 1
    run(go())


def test_a_held_coin_whose_file_is_late_keeps_its_place(desk, files, clock):
    async def go():
        await trading(desk, clock)
        files.last, files.late = D + 1, {"c39"}
        clock.now = OPEN + DAY
        await desk.study(clock())
        await desk.watch(clock())
        assert desk.state["traded"] == D + 1
        assert held(desk) == ALL_SIX and desk.store.trades("flow") == []
    run(go())


def test_only_coins_with_enough_trading_on_hyperliquid_take_part(desk, venue, clock):
    async def go():
        venue.set("c39", day_usd=99_999.0)
        venue.set("c38", day_usd=100_000.0)
        await ready(desk, clock)
        assert "c39" not in desk.ranking.score and "c38" in desk.ranking.score
    run(go())


def test_a_coins_trading_is_the_middle_one_of_seven_days(desk, venue, clock):
    async def go():
        for i, usd in enumerate((5e6, 5e6, 5e6, 5e6, 1.0, 1.0, 1.0)):
            venue.set("c39", day_usd=usd)
            clock.now = (D - 5 + i) * DAY + 30
            await desk.watch(clock())
            await desk.watch(clock() + 60)                # the first look of a day counts
        assert "c39" in desk.allowed()
        venue.set("c39", day_usd=1.0)
        clock.now += DAY
        await desk.watch(clock())
        assert "c39" not in desk.allowed()
    run(go())


def test_the_ranking_goes_by_binances_funding_and_not_by_hyperliquids(desk, venue, files, clock):
    async def go():
        venue.rate["c39"] = 0.01                                 # Hyperliquid's: paid, but not ranked by
        await ready(desk, clock)
        assert desk.ranking.score["c39"] == 1.0
        assert files.funding_asked == [(D, 40)] and ("funding", "c39") not in venue.calls
        files.last, files.rate["c39"] = D + 1, 0.01              # Binance's: two of the four numbers against it
        clock.now = MORNING + DAY
        await desk.study(clock())
        assert desk.ranking.day == D + 1 and desk.ranking.score["c39"] < desk.ranking.score["c38"]
    run(go())


def test_only_the_coins_that_take_part_are_asked_for_their_funding(desk, venue, files, clock):
    async def go():
        for coin in COINS[:5]:
            venue.set(coin, day_usd=1.0)
        await ready(desk, clock)
        assert files.funding_asked == [(D, 35)]
    run(go())


def test_funding_that_is_not_out_yet_is_waited_for_only_until_the_trades_are_due(desk, files, clock):
    async def go():
        clock.now = MORNING
        desk.state["traded"] = D - 1
        files.unfunded = set(COINS)                              # none of the files is out
        await desk.watch(clock())
        await desk.study(clock())
        assert desk.ranking is None or desk.ranking.day < D      # there is time to ask again
        clock.now = OPEN
        await desk.study(clock())
        assert desk.ranking.day == D                             # by the funding of the days before
        await desk.watch(clock())
        assert held(desk) == ALL_SIX
    run(go())


def test_a_first_start_trades_the_day_before_when_the_newest_funding_is_not_out_yet(desk, files, clock):
    async def go():
        clock.now = MORNING
        files.unfunded = {"c20"}
        await desk.watch(clock())
        await desk.study(clock())
        assert desk.ranking.day == D - 1
        await desk.watch(clock())
        assert held(desk) == ALL_SIX and desk.state["traded"] == D - 1
        files.unfunded = set()
        clock.now += 1200
        await desk.study(clock())
        assert desk.ranking.day == D
    run(go())


def test_a_ranking_survives_a_restart(desk, store, venue, files, clock):
    async def go():
        await ready(desk, clock)
        again = make(store, venue, files, clock)
        assert again.ranking == desk.ranking and again.unknown == desk.unknown
    run(go())


def test_too_few_coins_make_no_ranking(desk, venue, clock):
    async def go():
        for coin in COINS[:15]:
            venue.set(coin, day_usd=1.0)
        clock.now = MORNING
        await desk.watch(clock())
        await desk.study(clock())
        assert desk.ranking is None
    run(go())


# --- when the data stays away -----------------------------------------------------------------------

def test_a_day_without_a_ranking_is_said_once_and_the_trades_stay(desk, files, clock, said):
    async def go():
        await trading(desk, clock)
        said.clear()
        files.error = HistoryError("the site does not answer")
        for _ in range(8 * 60):
            clock.now += 60 * 6
            await desk.watch(clock())
        assert held(desk) == ALL_SIX
        assert len(said) == 1
    run(go())


def test_a_first_start_that_cannot_read_its_numbers_says_so_and_why_after_two_hours(store, venue, files, clock, said):
    async def go():
        async def until(when, done=lambda: False):
            while clock.now < when and not done():
                await asyncio.sleep(0)
        clock.now = MORNING
        files.error = HistoryError("data.binance.vision answered HTTP 403")
        desk = make(store, venue, files, clock, said)
        task = asyncio.ensure_future(desk.run())
        await until(MORNING + 1.5 * HOUR)                          # the clock moves up to twenty minutes at a time
        assert said == [] and desk.status(clock())["late"] is False
        await until(MORNING + 2 * DAY)
        assert said == [alerts.flow_unread("data.binance.vision answered HTTP 403")]              # once
        assert desk.status(clock())["late"] is True
        files.last, files.error = D + 2, None
        await until(MORNING + 2 * DAY + 6 * HOUR, lambda: desk.state["traded"] is not None)
        assert held(desk) == ALL_SIX and desk.status(clock())["late"] is False
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    run(go())


def test_four_days_without_a_ranking_close_everything(desk, clock, said):
    async def go():
        await trading(desk, clock)
        clock.now = OPEN + 4 * DAY - 60
        await desk.watch(clock())
        assert held(desk) == ALL_SIX
        said.clear()
        clock.now = OPEN + 4 * DAY
        await desk.watch(clock())
        assert held(desk) == {} and {t.reason for t in desk.store.trades("flow")} == {"risk_off"}
        assert len(said) == 1
    run(go())


# --- the venue's limits -----------------------------------------------------------------------------

def test_a_busy_venue_is_asked_again_after_the_time_it_names(desk, venue, clock):
    async def go():
        tries = []
        plain = venue.markets

        async def busy():
            tries.append(clock.now)
            if len(tries) == 1:
                raise RateLimited("slow down", retry_after=45.0)
            return await plain()
        venue.markets = busy
        await desk.watch(clock())
        assert len(tries) == 2 and tries[1] - tries[0] >= 45
    run(go())


def test_a_venue_that_refuses_this_region_is_not_asked_three_times(desk, venue, clock):
    async def go():
        venue.broken["markets"] = Blocked("not from here")
        with pytest.raises(Blocked):
            await desk.watch(clock())
        assert venue.calls == [("markets", "")]
    run(go())


def test_the_days_trades_leave_the_venue_room_to_breathe(store, venue, files, clock):
    async def go():
        desk = make(store, venue, files, clock, longs=20, shorts=20, enter=0.5, leave=0.5, gross=2.0)
        await ready(desk, clock)
        venue.calls.clear()
        clock.now = start = OPEN
        await desk.watch(clock())
        assert len(held(desk)) == 40
        weight = sum({"markets": 20, "candles": 21, "book": 4}.get(name, 0) for name, _ in venue.calls)
        assert weight == 20 + 40 * 25
        assert (clock.now - start) / 60 >= weight / WEIGHT_A_MINUTE * 0.95
    run(go())


# --- the task ---------------------------------------------------------------------------------------

def test_the_task_keeps_going_after_a_round_that_failed(desk, venue, files, clock):
    async def go():
        clock.now = MORNING
        venue.broken["markets"] = FeedError("no answer")
        task = asyncio.ensure_future(desk.run())
        while clock.now < MORNING + 300:
            await asyncio.sleep(0)
        assert not task.done() and held(desk) == {}
        venue.broken.clear()
        while desk.state["traded"] is None and clock.now < MORNING + 6 * HOUR:
            await asyncio.sleep(0)
        assert held(desk) == ALL_SIX
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    run(go())


# --- what it says of itself -------------------------------------------------------------------------

def test_the_heartbeat_row_says_what_the_account_holds_and_when_it_trades_next(desk, clock):
    async def go():
        assert desk.status(clock())["equity"] == 2500.0
        await trading(desk, clock)
        row = desk.status(clock())
        assert row["equity"] == pytest.approx(desk.book.equity(desk.marks))
        assert (row["open"], row["ranked"], row["traded"]) == (6, D, D)
        assert row["next"] == OPEN + DAY
        assert row["marks"] == {coin: PX for coin in sorted(ALL_SIX)}
    run(go())


def test_the_heartbeat_row_calls_trades_late_a_quarter_of_an_hour_after_they_were_due_the_first_after_two_hours(
        desk, clock):
    async def go():
        assert [desk.status(OPEN + after)["late"] for after in (HOUR, 2 * HOUR)] == [False, True]   # the first trades
        await trading(desk, clock)
        assert [desk.status(OPEN + DAY + after)["late"] for after in (-60, 60, 899, 901, HOUR)] == [
            False, False, False, True, True]
    run(go())
