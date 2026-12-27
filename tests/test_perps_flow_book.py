"""The paper account of the "follow the buyers" book (ctmc/perps/flow_book.py): what it holds, what that is worth,
what it costs, and that a restart finds it as it was."""
from __future__ import annotations

import pytest

from ctmc.perps.config import PERPS_DEFAULTS
from ctmc.perps.flow import Held
from ctmc.perps.flow_book import FlowBook
from ctmc.perps.store import PerpsStore

CFG = dict(PERPS_DEFAULTS["flow"])
FEE = 0.0005
T = 1_798_000_000.0


@pytest.fixture
def store(tmp_path):
    s = PerpsStore(tmp_path / "perps.sqlite")
    yield s
    s.close()


@pytest.fixture
def book(store):
    return FlowBook(store, CFG, FEE)


def opened(book, coin="WIF", side="long", usd=250.0, px=2.0, now=T, share=0.10, max_leverage=5.0):
    return book.open(coin, side, usd, px, now, share=share, max_leverage=max_leverage, score=0.97, day=20_800)


def test_a_new_account_holds_its_paper_money(book):
    assert book.equity({}) == 2500.0
    assert book.positions == {}


def test_a_trade_puts_a_hundred_dollars_down_and_borrows_the_rest(book):
    pos = opened(book)
    assert (pos.qty, pos.margin, pos.leverage) == (125.0, 100.0, 2.5)
    assert pos.fees_paid == pytest.approx(0.125)
    assert (pos.variant, pos.symbol, pos.side, pos.entry, pos.opened_at) == ("flow", "WIF", "long", 2.0, T)


def test_more_is_put_down_where_the_coin_allows_less_leverage(book):
    pos = opened(book, usd=500.0, max_leverage=3.0)
    assert pos.leverage == 3.0
    assert pos.margin == pytest.approx(500 / 3)


def test_the_least_trade_is_put_down_in_full(book):
    pos = opened(book, usd=100.0)
    assert (pos.margin, pos.leverage) == (100.0, 1.0)


def test_a_coin_is_held_once(book):
    opened(book)
    with pytest.raises(ValueError):
        opened(book, side="short")


def test_opening_costs_the_fee_and_nothing_else(book):
    opened(book)
    assert book.equity({"WIF": 2.0}) == pytest.approx(2500 - 0.125)


def test_equity_follows_longs_and_shorts(book):
    opened(book)
    opened(book, "BTC", "short", px=100_000.0)
    fees = 0.25
    assert book.equity({"WIF": 2.2, "BTC": 100_000.0}) == pytest.approx(2500 + 25 - fees)
    assert book.equity({"WIF": 2.0, "BTC": 110_000.0}) == pytest.approx(2500 - 25 - fees)


def test_equity_is_not_known_while_a_held_coin_has_no_price(book):
    opened(book)
    assert book.equity({"BTC": 1.0}) is None


def test_what_is_held_is_told_at_the_marks(book):
    opened(book)
    opened(book, "BTC", "short", px=100_000.0)
    assert book.held({"WIF": 3.0, "BTC": 75_000.0}) == {
        "WIF": Held(side="long", usd=375.0, share=0.10, moved=0.5),
        "BTC": Held(side="short", usd=187.5, share=0.10, moved=-0.25)}


def test_a_cut_does_not_change_how_far_the_price_has_moved_since_the_trade_began(book):
    opened(book, side="short")
    book.cut("WIF", 250.0, 4.0, T + 3600, "cut_back")
    assert book.held({"WIF": 1.5})["WIF"].moved == pytest.approx(-0.25)


def test_a_coin_whose_short_was_taken_is_left_alone_for_five_days(book, store):
    today = int(T // 86400)
    opened(book, side="short")
    book.close("WIF", 1.5, T, "take_profit")
    for account in (book, FlowBook(store, CFG, FEE)):                     # also after a restart
        # the ranking of a day is traded on the day after it
        assert [account.resting(today + n - 1) for n in range(7)] == [{"WIF"}] * 5 + [set()] * 2


def test_the_five_days_begin_again_with_each_profit_taken(book, store):
    today = int(T // 86400)
    for n in (0, 9):
        opened(book, side="short", now=T + n * 86400)
        book.close("WIF", 1.5, T + n * 86400 + 60, "take_profit")
    for account in (book, FlowBook(store, CFG, FEE)):
        assert account.resting(today + 12) == {"WIF"} and account.resting(today + 13) == set()


def test_only_a_taken_profit_lets_a_coin_rest(book):
    opened(book, side="short")
    book.close("WIF", 1.5, T, "rank_left")
    assert book.resting(int(T // 86400)) == set()


def test_a_closed_trade_counts_both_fees(book, store):
    pos = opened(book)
    trade = book.close("WIF", 2.2, T + 86400, "rank_left")
    assert trade.gross == pytest.approx(25.0)
    assert trade.fees == pytest.approx(0.125 + 275 * FEE)
    assert trade.net == pytest.approx(25 - 0.125 - 0.1375)
    assert (trade.id, trade.reason, trade.partial, trade.piece, trade.r_multiple) == (pos.id, "rank_left", False, 1, None)
    assert book.positions == {} and store.positions("flow") == []
    assert store.trades("flow") == [trade]
    assert book.equity({}) == pytest.approx(2500 + trade.net)


def test_cutting_back_takes_its_part_of_the_result_and_leaves_the_rest_running(book, store):
    opened(book, side="short", px=2.0)                      # 125 coins
    marks = {"WIF": 4.0}                                    # it doubled: 125 coins are $500 now
    before = book.equity(marks)
    trade = book.cut("WIF", 250.0, 4.0, T + 3600, "cut_back")
    assert trade.qty == pytest.approx(62.5)
    assert trade.gross == pytest.approx(-125.0)
    assert trade.fees == pytest.approx(0.0625 + 250 * FEE)
    assert (trade.partial, trade.piece) == (True, 1)
    pos = book.positions["WIF"]
    assert (pos.qty, pos.entry) == (pytest.approx(62.5), 2.0)
    assert book.equity(marks) == pytest.approx(before - 250 * FEE)       # only the fee was lost by it
    last = book.close("WIF", 4.0, T + 7200, "rank_left")
    assert (last.piece, last.partial) == (2, False)
    assert [t.piece for t in store.trades("flow")] == [1, 2]


def test_a_cut_of_everything_is_a_close(book):
    opened(book)
    assert book.cut("WIF", 999.0, 2.0, T + 60, "cut_back").partial is False
    assert book.positions == {}


def test_a_long_pays_a_positive_rate_and_a_short_receives_it(book, store):
    opened(book)
    opened(book, "BTC", "short", px=100_000.0)
    assert book.fund("WIF", T + 3600, 0.001, 2.0) == pytest.approx(0.25)
    assert book.fund("BTC", T + 3600, 0.001, 100_000.0) == pytest.approx(-0.25)
    assert book.equity({"WIF": 2.0, "BTC": 100_000.0}) == pytest.approx(2500 - 0.25)      # the two fees of the opens
    assert book.positions["WIF"].funding_paid == pytest.approx(0.25)


def test_an_hours_funding_is_paid_once(book):
    opened(book)
    book.fund("WIF", T + 3600, 0.001, 2.0)
    assert book.fund("WIF", T + 3600, 0.001, 2.0) == 0.0
    assert book.fund("WIF", T - 10, 0.001, 2.0) == 0.0          # from before the trade
    assert book.positions["WIF"].funding_paid == pytest.approx(0.25)


def test_funding_paid_is_part_of_the_trades_result(book):
    opened(book)
    book.fund("WIF", T + 3600, 0.001, 2.0)
    trade = book.close("WIF", 2.0, T + 7200, "rank_left")
    assert trade.funding == pytest.approx(0.25)
    assert trade.net == pytest.approx(-0.25 - 0.25)


def test_a_restart_finds_the_account_as_it_was(book, store):
    opened(book)
    opened(book, "BTC", "short", px=100_000.0)
    book.fund("WIF", T + 3600, 0.001, 2.0)
    book.cut("WIF", 100.0, 2.5, T + 4000, "cut_back")
    marks = {"WIF": 2.4, "BTC": 99_000.0}
    again = FlowBook(store, CFG, FEE)
    assert again.positions == book.positions
    assert again.equity(marks) == book.equity(marks)
    assert again.close("WIF", 2.4, T + 5000, "rank_left").piece == 2


def test_an_account_run_down_gets_new_paper_money_that_is_told_apart(book, store):
    opened(book, usd=2000.0, max_leverage=50.0)
    assert book.refill({"WIF": 2.0}, T) is False
    book.close("WIF", 0.4, T + 60, "rank_left")                 # lost $1,600 and two fees
    assert book.refills == []
    assert book.refill({}, T + 90) is True
    assert book.refills == [(T + 90, 2500.0)]
    assert book.equity({}) == pytest.approx(2500 + 2500 - 1600 - 2000 * FEE - 400 * FEE)
    assert book.refill({}, T + 150) is False
    again = FlowBook(store, CFG, FEE)
    assert again.refills == book.refills and again.equity({}) == book.equity({})


def test_the_worth_of_the_open_trades_decides_about_new_paper_money(book):
    """Its winners run for weeks while its losers are closed: what closed trades lost says little about the account."""
    opened(book, usd=2000.0, max_leverage=50.0)
    opened(book, "BTC", usd=2000.0, px=100_000.0, max_leverage=50.0)
    book.close("WIF", 0.4, T + 60, "rank_left")                 # closed trades have lost $1,600 ...
    assert book.refill({"BTC": 180_000.0}, T + 60) is False     # ... and the open one has made as much
    assert book.refill({}, T + 60) is False                     # a price is missing: not known
    assert book.refill({"BTC": 100_000.0}, T + 120) is True


def test_the_margin_a_trade_ties_up_is_the_least_the_venue_asks(book):
    opened(book, usd=250.0, max_leverage=5.0)
    opened(book, "BTC", "short", px=100_000.0, usd=400.0, max_leverage=40.0)
    marks = {"WIF": 2.0, "BTC": 100_000.0}
    assert book.room(marks) == pytest.approx(book.equity(marks) - 250 / 5 - 400 / 40)


def test_the_account_is_lost_when_it_no_longer_covers_what_the_venue_keeps(book):
    """Hyperliquid closes everything once the account is worth less than half the least margin of what it holds."""
    opened(book, side="short", usd=2500.0, px=1.0, max_leverage=3.0)
    assert not book.lost({"WIF": 1.0})
    assert not book.lost({"WIF": 1.71})          # $724 left, $712 kept by the venue
    assert book.lost({"WIF": 1.72})              # $699 left, $717 kept


def test_no_number_that_is_not_one_gets_into_the_account(book):
    for usd, px in ((float("nan"), 2.0), (250.0, float("inf")), (0.0, 2.0), (250.0, 0.0), (-1.0, 2.0)):
        with pytest.raises(ValueError):
            opened(book, usd=usd, px=px)
    opened(book)
    with pytest.raises(ValueError):
        book.close("WIF", float("nan"), T + 60, "rank_left")
    with pytest.raises(ValueError):
        book.fund("WIF", T + 3600, float("nan"), 2.0)
    assert book.equity({"WIF": 2.0}) == pytest.approx(2500 - 0.125)
