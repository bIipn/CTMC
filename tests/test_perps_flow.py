"""The rules of the "follow the buyers" book (ctmc/perps/flow.py): what a finished day says about a coin, how the
coins are ranked, and what the book does about it once a day. Pure rules: no network, no store."""
from __future__ import annotations

import math
import random
import statistics

import pytest

from ctmc.perps import flow
from ctmc.perps.config import PERPS_DEFAULTS

CFG = dict(PERPS_DEFAULTS["flow"])
H, D = 3600, 86400
DAY = 20_800            # a finished UTC day, counted from 1970


def hours(day, closes, usd=100.0, bought=50.0):
    """Hourly rows (open time, close, dollars traded, dollars bought by takers) of one day, from its first hour."""
    return [(day * D + i * H, c, usd, bought) for i, c in enumerate(closes)]


def coin(usd=1e6, share=0.5, vol=0.05, days=90, last=DAY, close=1.0):
    """A coin whose every day looks the same."""
    return [flow.Day(last - i, usd, usd * share, vol, close) for i in range(days - 1, -1, -1)]


def many(n=40, **over):
    """n coins that differ in nothing but how hard their buyers push: c00 the least, the last one the most."""
    return {f"c{i:02d}": coin(share=0.40 + 0.2 * i / n, **over) for i in range(n)}


def no_funding(coins):
    return {name: {DAY - i: 0.0 for i in range(7)} for name in coins}


def ranked(coins, funding=None, allowed=None, day=DAY, **cfg):
    return flow.rank(coins, no_funding(coins) if funding is None else funding, day,
                     set(coins) if allowed is None else allowed, {**CFG, **cfg})


# --- a day of hourly candles -------------------------------------------------------------------------

def test_a_day_adds_up_its_dollars_and_keeps_the_last_price():
    [row] = flow.day_rows(hours(DAY, [10.0, 11.0, 12.0], usd=200.0, bought=80.0), before=10.0)
    assert (row.day, row.usd, row.bought, row.close) == (DAY, 600.0, 240.0, 12.0)


def test_a_days_volatility_counts_the_step_from_the_day_before():
    [row] = flow.day_rows(hours(DAY, [11.0, 11.0, 12.1]), before=10.0)
    assert row.vol == pytest.approx(math.sqrt(2) * math.log(1.1))


def test_the_first_day_ever_has_the_volatility_of_its_own_hours_only():
    [row] = flow.day_rows(hours(DAY, [11.0, 12.1]), before=None)
    assert row.vol == pytest.approx(math.log(1.1))


def test_each_day_starts_from_the_close_of_the_one_before_it():
    first, second = flow.day_rows(hours(DAY, [10.0] * 24) + hours(DAY + 1, [11.0]), before=None)
    assert first.vol == 0.0
    assert second.vol == pytest.approx(math.log(1.1))


def test_hours_out_of_order_are_put_in_order():
    rows = hours(DAY, [10.0, 11.0, 12.1])
    assert flow.day_rows(rows[::-1], before=None) == flow.day_rows(rows, before=None)


# --- the ranking -------------------------------------------------------------------------------------

# --- a day's funding out of the premium index ----------------------------------------------------------

def minutes(day, *parts):
    """The premium of every minute of a day (open time, premium), its three times eight hours each given as a number
    or as a list of 480."""
    whole = [x for part in parts for x in (part if isinstance(part, list) else [part] * 480)]
    return [(day * D + i * 60, x) for i, x in enumerate(whole)]


@pytest.mark.parametrize("premium,rate", [(0.0, 0.0001), (0.0006, 0.0001), (-0.0004, 0.0001),
                                          (0.002, 0.0015), (-0.002, -0.0015), (0.0007, 0.0002)])
def test_a_days_funding_is_its_premium_drawn_towards_a_hundredth_of_a_percent(premium, rate):
    assert flow.day_funding(minutes(DAY, premium, premium, premium)) == {DAY: pytest.approx(rate, abs=1e-9)}


def test_later_minutes_of_eight_hours_weigh_more():
    late = [0.0] * 240 + [0.004] * 240                            # three quarters of the weight: a mean of 0.003
    assert flow.day_funding(minutes(DAY, 0.0, late, 0.0)) == {DAY: pytest.approx((0.0001 + 0.0025 + 0.0001) / 3, abs=1e-9)}


def test_every_day_of_the_rows_gets_its_own_funding():
    rows = minutes(DAY, 0.002, 0.002, 0.002) + minutes(DAY + 1, -0.002, -0.002, -0.002)
    assert flow.day_funding(rows) == {DAY: pytest.approx(0.0015), DAY + 1: pytest.approx(-0.0015)}


def test_eight_hours_less_than_half_known_do_not_count():
    known = minutes(DAY, 0.002, 0.002, 0.002)
    assert flow.day_funding(known[:480 + 239]) == {DAY: pytest.approx(0.0015)}
    assert flow.day_funding(known[:239]) == {}
    assert flow.day_funding([]) == {}


def test_coins_at_the_usual_rate_all_day_are_exactly_equal():
    rng = random.Random(5)
    found = {flow.day_funding(minutes(DAY, *([rng.uniform(-0.0003, 0.0005) for _ in range(480)] for _ in range(n))))[DAY]
             for n in (3, 3, 3, 2, 1) for _ in range(5)}
    assert len(found) == 1                                        # equal coins share a rank, near misses would not


def test_the_coins_whose_buyers_push_hardest_rank_highest():
    r = ranked(many())
    assert sorted(r.score, key=r.score.get) == [f"c{i:02d}" for i in range(40)]
    assert r.score["c39"] == 1.0
    assert r.score["c00"] == pytest.approx(1 / 40)
    assert r.day == DAY


def test_the_last_week_and_the_last_month_of_buying_count_alike():
    """One coin was bought all month but not this week, the other this week but not before it."""
    flat = {name: coin(share=0.5) for name in many()}
    flat["month"] = [d._replace(bought=d.usd * (0.5 if d.day > DAY - 7 else 0.6)) for d in coin()]
    flat["week"] = [d._replace(bought=d.usd * (0.9 if d.day > DAY - 7 else 0.41)) for d in coin()]
    r = ranked(flat)
    # the best week and the second-best month beat the best month and an ordinary week
    assert r.score["week"] == 1.0
    assert r.score["month"] == pytest.approx(41 / 42)


def test_a_coin_that_pays_its_longs_ranks_above_one_that_charges_them():
    coins = {name: coin() for name in many()}
    funding = no_funding(coins)
    funding["c07"] = {DAY - i: -0.001 for i in range(7)}       # shorts pay longs
    funding["c21"] = {DAY - i: 0.001 for i in range(7)}        # longs pay shorts
    r = ranked(coins, funding)
    assert max(r.score, key=r.score.get) == "c07"
    assert min(r.score, key=r.score.get) == "c21"


def test_funding_of_the_last_three_days_counts_on_its_own_beside_the_week():
    coins = {name: coin() for name in many()}
    funding = no_funding(coins)
    funding["c07"][DAY - 5] = -0.001                           # only the week sees it
    funding["c21"][DAY - 1] = -0.001                           # the week and the three days see it
    r = ranked(coins, funding)
    assert r.score["c21"] > r.score["c07"] > r.score["c00"]


def test_a_coin_without_funding_known_is_neutral_on_it_not_last():
    coins = {name: coin() for name in many()}
    funding = {name: {DAY - i: 0.0001 * (k - 20) for i in range(7)} for k, name in enumerate(coins)}
    del funding["c05"]
    r = ranked(coins, funding)
    order = sorted(r.score, key=r.score.get)
    assert 15 <= order.index("c05") <= 24


def test_equal_coins_share_the_middle_rank():
    r = ranked({name: coin() for name in many()})
    assert set(r.score.values()) == {20.5 / 40}


@pytest.mark.parametrize("seed", range(5))
def test_the_ranking_is_the_plain_definition_on_random_coins(seed):
    """Against the definition written out by counting: average the four percentile ranks, then rank that."""
    rng = random.Random(seed)
    coins, funding = {}, {}
    for i in range(60):
        name = f"r{i:02d}"
        coins[name] = [flow.Day(DAY - k, u := rng.uniform(1e5, 1e7), u * rng.uniform(.3, .7), rng.uniform(.01, .2),
                                1.0) for k in range(89, -1, -1)]
        funding[name] = {DAY - k: rng.uniform(-.002, .002) for k in range(7)}
    r = ranked(coins, funding)

    def pct(values, name):
        mine = values[name]
        below = sum(v < mine for v in values.values())
        same = sum(v == mine for v in values.values())
        return (below + (same + 1) / 2) / len(values)

    def share(name, n):
        return statistics.fmean(d.bought / d.usd for d in coins[name][-n:])

    def paid(name, n):
        return -statistics.fmean(funding[name][DAY - k] for k in range(n))

    parts = [{name: f(name, n) for name in coins} for f, n in ((share, 7), (share, 30), (paid, 3), (paid, 7))]
    mean = {name: round(statistics.fmean(pct(p, name) for p in parts), 9) for name in coins}
    for name in coins:
        assert r.score[name] == pytest.approx(pct(mean, name))


def test_only_the_most_traded_coins_take_part():
    coins = many(50)
    for i, name in enumerate(coins):
        coins[name] = [d._replace(usd=1e6 + 1e4 * i, bought=(1e6 + 1e4 * i) * d.bought / d.usd) for d in coins[name]]
    r = ranked(coins, top=35)
    assert set(r.score) == {f"c{i:02d}" for i in range(15, 50)}


def test_volume_is_the_middle_day_of_thirty_so_one_wild_day_does_not_count():
    coins = many(41)
    coins["c00"] = [d._replace(usd=1e3, bought=500.0) for d in coins["c00"]]
    coins["c00"][-1] = coins["c00"][-1]._replace(usd=1e12, bought=5e11)
    assert "c00" not in ranked(coins, top=40).score


def test_a_coin_that_may_not_be_traded_does_not_use_up_a_place():
    coins = many(45)
    r = ranked(coins, allowed=set(coins) - {"c44", "c43"}, top=40)
    assert "c44" not in r.score and "c43" not in r.score
    assert len(r.score) == 40


def test_a_coin_needs_sixty_days_of_age():
    coins = many(42)
    coins["c10"] = coin(days=60)            # its first day is 59 days ago
    coins["c11"] = coin(days=61)
    r = ranked(coins)
    assert "c10" not in r.score and "c11" in r.score


def test_a_coin_without_a_row_for_the_day_takes_no_part_and_no_place():
    coins = many(41)
    coins["c10"] = [d._replace(usd=1e9, bought=5e8) for d in coins["c10"][:-1]]
    r = ranked(coins, top=40)
    assert set(r.score) == set(coins) - {"c10"}


def test_a_day_missing_in_between_counts_as_a_day_without_trades():
    coins = many(41)
    del coins["c10"][-10]
    r = ranked(coins)
    assert "c10" in r.score
    # with sixteen of thirty days gone the middle day has no volume at all
    coins["c10"] = [d for d in coins["c10"] if d.day > DAY - 14 or d.day <= DAY - 31]
    assert "c10" not in ranked(coins, top=40).score


def test_a_day_without_a_single_trade_says_nothing_about_its_buyers():
    coins = many(41)
    coins["c10"][-3] = coins["c10"][-3]._replace(usd=0.0, bought=0.0)
    r, before = ranked(coins), ranked(many(41))
    assert r.score["c10"] == before.score["c10"]


def test_volatility_is_the_months_and_needs_twenty_days_of_it():
    coins = many(41)
    coins["c10"] = [d._replace(vol=0.1 if d.day > DAY - 15 else 0.05) for d in coins["c10"]]
    coins["c11"] = [d._replace(vol=None if d.day > DAY - 11 else 0.05) for d in coins["c11"]]
    r = ranked(coins)
    assert r.vol["c10"] == pytest.approx(math.sqrt((0.1 ** 2 + 0.05 ** 2) / 2))
    assert "c11" not in r.score             # nineteen days known
    assert r.median_vol == pytest.approx(0.05)


def test_days_after_the_ranked_one_are_not_looked_at():
    coins = many()
    later = {name: rows + [flow.Day(DAY + 1, 1e12, 0.0, 9.9, 1.0)] for name, rows in coins.items()}
    assert ranked(later) == ranked(coins)


def test_with_too_few_coins_there_is_no_ranking():
    assert ranked(many(29)) is None
    assert ranked(many(30)) is not None


# --- what to do about it ------------------------------------------------------------------------------

def ranking(scores, vol=0.05, vols=None):
    vols = {**{name: vol for name in scores}, **(vols or {})}
    return flow.Ranking(DAY, dict(scores), vols, 0.05)


def book_of(n=100):
    """n coins ranked 0.01 to 1.00."""
    return ranking({f"c{i:03d}": i / n for i in range(1, n + 1)})


def plan(r, held=None, equity=2500.0, priced=None, keep=(), **cfg):
    return flow.plan(r, held or {}, equity, set(r.score) if priced is None else priced, {**CFG, **cfg}, keep=set(keep))


def held(side, usd=250.0, share=0.10):
    return flow.Held(side=side, usd=usd, share=share)


def test_an_empty_book_buys_the_ten_best_and_shorts_the_ten_worst():
    orders = plan(book_of())
    assert [o.coin for o in orders if o.side == "long"] == [f"c{i:03d}" for i in range(100, 90, -1)]
    assert [o.coin for o in orders if o.side == "short"] == [f"c{i:03d}" for i in range(1, 11)]
    assert {o.action for o in orders} == {"open"}


def test_each_trade_is_its_share_of_twice_the_account():
    assert {o.usd for o in plan(book_of())} == {250.0}
    assert {o.usd for o in plan(book_of(), equity=10_000.0)} == {1000.0}
    assert {o.usd for o in plan(book_of(), gross=1.5)} == {187.5}


def test_a_calm_coin_gets_more_and_a_wild_one_less_within_twice_and_half():
    r = book_of()
    vols = {**r.vol, "c100": 0.04, "c099": 0.10, "c098": 0.001, "c097": 9.0}
    sizes = {o.coin: o.usd for o in plan(flow.Ranking(DAY, r.score, vols, 0.05))}
    assert sizes["c100"] == pytest.approx(312.5)
    assert sizes["c099"] == pytest.approx(125.0)
    assert sizes["c098"] == pytest.approx(500.0)
    assert sizes["c097"] == pytest.approx(125.0)


def test_no_trade_is_smaller_than_the_least_dollars_and_its_share_says_so():
    r = book_of()
    wild = flow.Ranking(DAY, r.score, {name: 9.0 for name in r.vol}, 0.05)
    [first, *_] = plan(wild, equity=1200.0)
    assert first.usd == 100.0
    assert first.share == pytest.approx(100 / 1200)


def test_only_a_coin_in_the_top_or_bottom_tenth_is_opened():
    r = ranking({"up": 0.90, "nearly": 0.89, "down": 0.10, "almost": 0.11})
    assert {(o.coin, o.side) for o in plan(r)} == {("up", "long"), ("down", "short")}


def test_a_trade_is_kept_until_its_coin_leaves_the_top_or_bottom_quarter():
    r = ranking({"a": 0.75, "b": 0.749, "c": 0.25, "d": 0.251, "e": 0.5})
    orders = plan(r, {"a": held("long"), "b": held("long"), "c": held("short"), "d": held("short")})
    assert {(o.coin, o.action, o.side) for o in orders} == {("b", "close", "long"), ("d", "close", "short")}
    assert {o.reason for o in orders} == {"rank_left"}


def test_a_coin_that_fell_out_of_the_list_is_closed():
    orders = plan(book_of(), {"gone": held("long")})
    assert [(o.coin, o.action) for o in orders if o.action == "close"] == [("gone", "close")]


def test_a_held_coin_whose_day_is_not_known_yet_is_kept_and_keeps_its_place():
    r = book_of()
    orders = plan(r, {"late": held("long")}, keep={"late"})
    assert not [o for o in orders if o.action == "close"]
    assert len([o for o in orders if o.side == "long"]) == 9


def test_full_places_are_not_traded_again():
    r = book_of()
    full = {f"c{i:03d}": held("long") for i in range(80, 90)} | {f"c{i:03d}": held("short") for i in range(11, 21)}
    assert plan(r, full) == []


def test_a_freed_place_goes_to_the_best_coin_not_held_yet():
    full = {f"c{i:03d}": held("long") for i in range(92, 101)} | {"c050": held("long")}
    full |= {f"c{i:03d}": held("short") for i in range(1, 11)}
    assert [(o.action, o.coin) for o in plan(book_of(), full)] == [("close", "c050"), ("open", "c091")]


def test_a_coin_that_turned_around_is_closed_and_opened_the_other_way():
    orders = plan(ranking({"turn": 0.05, "x": 0.5}), {"turn": held("long")})
    assert [(o.action, o.side) for o in orders] == [("close", "long"), ("open", "short")]


def test_a_position_grown_past_twice_its_share_is_cut_back_to_it():
    r = book_of()
    orders = plan(r, {"c100": held("long", usd=501.0), "c099": held("long", usd=499.0)})
    [cut] = [o for o in orders if o.action == "cut"]
    assert (cut.coin, cut.side, cut.reason) == ("c100", "long", "cut_back")
    assert cut.usd == pytest.approx(251.0)       # back to 10% of 2,500


def test_a_coin_without_a_price_is_passed_over_for_the_next_one():
    r = book_of()
    orders = plan(r, priced=set(r.score) - {"c100"})
    assert [o.coin for o in orders if o.side == "long"] == [f"c{i:03d}" for i in range(99, 89, -1)]


def test_equal_ranks_are_taken_in_the_same_order_every_time():
    r = ranking({name: 1.0 for name in "zyxwvutsrqponm"})
    assert [o.coin for o in plan(r)] == sorted("zyxwvutsrqponm")[:10]


def test_exits_come_before_entries_so_the_money_is_there():
    orders = plan(book_of(), {"c050": held("long"), "c100": held("long", usd=900.0)})
    assert [o.action for o in orders][:2] == ["close", "cut"]
    assert {o.action for o in orders[2:]} == {"open"}


# --- a short's profit ----------------------------------------------------------------------------------

def test_a_short_whose_coin_fell_a_quarter_is_closed_whole():
    fell = flow.Held("short", usd=187.5, share=0.10, moved=-0.25)
    assert flow.take("WIF", fell, CFG) == flow.Order("WIF", "close", "short", 187.5, 0.10, "take_profit")


@pytest.mark.parametrize("side, moved", [("short", -0.2499), ("short", 0.8), ("long", 4.0), ("long", -0.6)])
def test_a_short_that_fell_less_and_every_long_run_on(side, moved):
    assert flow.take("WIF", flow.Held(side, usd=200.0, share=0.10, moved=moved), CFG) is None


def test_a_short_profit_of_zero_takes_none():
    assert flow.take("WIF", flow.Held("short", usd=20.0, share=0.10, moved=-0.9), {**CFG, "short_profit": 0}) is None


# --- when --------------------------------------------------------------------------------------------

@pytest.mark.parametrize("clock,day", [("14:59:59", -2), ("15:00:00", -1), ("23:59:59", -1), ("00:00:00", -2)])
def test_a_days_ranking_is_due_at_three_in_the_afternoon_utc_of_the_next_day(clock, day):
    h, m, s = map(int, clock.split(":"))
    now = DAY * D + h * 3600 + m * 60 + s
    assert flow.due_day(now, CFG["hour_utc"]) == DAY + day


# --- prices ------------------------------------------------------------------------------------------

def test_an_order_fills_through_the_book_level_by_level():
    asks = [(10.0, 10.0), (11.0, 10.0), (12.0, 100.0)]       # $100, $110, $1,200
    assert flow.walk(asks, 100.0) == pytest.approx(10.0)
    qty = 10 + 50 / 11
    assert flow.walk(asks, 150.0) == pytest.approx(150 / qty)


def test_an_order_larger_than_the_book_shows_pays_the_last_price_for_the_rest():
    assert flow.walk([(10.0, 1.0), (20.0, 1.0)], 50.0) == pytest.approx(50 / (1 + 1 + 20 / 20))


def test_an_empty_book_has_no_price():
    assert flow.walk([], 100.0) is None


# --- names -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("coin_name,contract,scale", [
    ("BTC", "BTCUSDT", 1.0), ("kPEPE", "1000PEPEUSDT", 1.0), ("kNEIRO", "NEIROUSDT", 1000.0),
    ("kDOGS", "DOGSUSDT", 1000.0), ("ZK", "ZKUSDT", 1.0), ("kas", "KASUSDT", 1.0)])
def test_each_coins_contract_at_binance(coin_name, contract, scale):
    assert flow.contract(coin_name) == (contract, scale)


def test_a_name_that_is_not_plain_has_no_contract():
    assert flow.contract("a/b") is None
    assert flow.contract("") is None


def test_a_token_that_follows_gold_is_not_crypto_and_takes_no_part():
    assert flow.contract("PAXG") is None and flow.contract("XAUT") is None


# --- what is normal ----------------------------------------------------------------------------------

def test_normal_is_where_nine_in_ten_of_the_replays_starts_stood_at_an_age():
    assert flow.normal(7) == pytest.approx((-0.07, 0.11))
    assert flow.normal(10.5) == pytest.approx((-0.075, 0.145))          # half way to the numbers of day 14
    assert flow.normal(30) == pytest.approx((-0.09, 0.32)) and flow.normal(365) == pytest.approx((0.37, 5.12))


def test_nothing_is_normal_yet_in_the_first_day_and_nothing_is_known_after_a_year():
    assert flow.normal(0.9) is None and flow.normal(366) is None
